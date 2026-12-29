"""B59 autonomous rerun watchdog — idle-tick refire of the probe program.

Pure decision+drive tick over injected seams (executor.launch / self_deploy_check
pattern): read program status, and on HALTED+HEAD-advanced+within-bound+not-keep-
human refire the persisted probe program, recording every attempt on the B59
ProbeLedger; on COMPLETION write the P49 proof + notify + stop; hold (notify, never
refire) on mid-execution, exhausted daily bound, or a keep-human failure class. No
git/network/subprocess/model call here — read_status/head_advanced/refire/notify are
seams; production binders (git rev-list, EventLedger, loom.plan.main) are the deferred
resident-process wiring (out_of_scope). Inventory (P43): consumed by that wiring.
"""
from __future__ import annotations

import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict

from loom.battery.scenario import ScenarioResult
from loom.config import load_env
from loom.core.events import event_probe_hold_already_proven
from loom.plan.proof import CompletionProof, write_proof
from loom.probe_ledger import ProbeLedger

# Program-status vocabulary — pinned once, exact-string, never invented free text.
ProgramStatus = Literal["HALTED", "RUNNING", "COMPLETION"]
HALTED: ProgramStatus = "HALTED"
RUNNING: ProgramStatus = "RUNNING"
COMPLETION: ProgramStatus = "COMPLETION"

# Verdict tokens — exact lowercase strings the loop/tests branch on.
REFIRED = "refired"
COMPLETED_STOP = "completed-stop"
PROGRAM_HELD = "program-held"
REFUSED_NO_BATTERY = "proof-refused-no-battery"
HOLD_MID_EXECUTION = "hold-mid-execution"
HOLD_KEEP_HUMAN = "hold-keep-human"
HOLD_BOUND_EXHAUSTED = "hold-bound-exhausted"
HOLD_HEAD_UNCHANGED = "hold-head-unchanged"
HOLD_BATTERY_RED = "hold-battery-red"
HOLD_BATTERY_REGRESSION = "hold-battery-regression"
REFUSED_UNCONFIGURED = "refused-unconfigured"
HOLD_ALREADY_PROVEN = "hold-already-proven"
ALREADY_PROVEN_REASON = "already-proven"

# probe-completion-announce-once (DARK, PROBE_COMPLETION_ANNOUNCE_ONCE): the exact notify kinds
# the tick emits AFTER a status read. The newest such row for a program decides "already
# proven" (newest kind in PROVEN_NOTIFY_KINDS); any later non-completion observation
# (mid-execution, refire, battery hold, ...) re-arms a genuine re-completion.
PROVEN_NOTIFY_KINDS: frozenset[str] = frozenset(
    {"probe_completion", event_probe_hold_already_proven})
STATUS_NOTIFY_KINDS: frozenset[str] = PROVEN_NOTIFY_KINDS | frozenset({
    "proof_refused_no_battery", "probe_halt_battery_regression", "probe_hold_battery_red",
    "probe_hold_mid_execution", "probe_hold_keep_human", "probe_hold_bound_exhausted",
    "probe_refired",
})

# Battery-regression severity — a green->red transition (shipped behavior broke) is
# qualitatively worse than an ordinary red; surfaced as HALT on the existing notify path.
HALT_SEVERITY = "HALT"

# Failure classes a loom-main advance cannot auto-resolve -> keep a human in the
# loop. Exact-tuple membership over loom.core.events.FAILURE_CLASSES; NO new class.
KEEP_HUMAN_CLASSES: tuple[str, ...] = ("resource", "environment")

OPERATOR_TZ = "America/New_York"  # operator timezone (Eastern) — day-boundary anchor


class RefireOutcome(BaseModel):
    """Typed return of the refire seam — carries the sha + failure class the tick
    records (loom.plan.main returns only an int; the seam's binder supplies these)."""

    model_config = ConfigDict(extra="forbid")

    success: bool
    sha: str
    stage: str | None = None
    failure_class: str | None = None
    evidence_ref: str = ""


def _operator_day(ts: float, tz: str) -> str:
    return datetime.fromtimestamp(ts, ZoneInfo(tz)).strftime("%Y-%m-%d")


def _attempts_today(ledger: ProbeLedger, now: Callable[[], float], tz: str) -> int:
    today = _operator_day(now(), tz)
    return sum(1 for row in ledger.read() if _operator_day(row.ts, tz) == today)


def _last_failure_class(ledger: ProbeLedger) -> str | None:
    for row in reversed(ledger.read()):
        if row.outcome == "failure":
            return row.failure_class
    return None


def _no_battery() -> list[ScenarioResult]:
    """Default run_battery seam: no battery configured -> [] -> the completion gate
    passes (fail-soft; existing P49 behavior retained)."""
    return []


def battery_regressions(
    prior: list[ScenarioResult], current: list[ScenarioResult]
) -> list[str]:
    """green->red regressions: scenario_ids GREEN in the prior recorded results and RED
    now. Typed diff over ScenarioResult.status (exact equality, no text parsing); an empty
    prior (degenerate: no recorded history) yields no regression."""
    prior_status = {r.scenario_id: r.status for r in prior}
    return sorted(
        r.scenario_id
        for r in current
        if r.status == "red" and prior_status.get(r.scenario_id) == "green"
    )


def watchdog_tick(
    *,
    read_status: Callable[[], str],
    head_advanced: Callable[[str | None], bool],
    refire: Callable[[], RefireOutcome],
    ledger: ProbeLedger,
    notify: Callable[[str, dict], None],
    completion_proof: Callable[[list[ScenarioResult]], CompletionProof],
    run_battery: Callable[[], list[ScenarioResult]] = _no_battery,
    declared_use_cases: Callable[[], list[str]] = list,
    prior_battery: Callable[[], list[ScenarioResult]] = _no_battery,
    held: Callable[[], str | None] = lambda: None,
    already_proven: Callable[[], str | None] = lambda: None,
    proof_dir: Path,
    daily_bound: int | None = None,
    keep_human_classes: tuple[str, ...] = KEEP_HUMAN_CLASSES,
    tz: str = OPERATOR_TZ,
    now: Callable[[], float] = time.time,
) -> str:
    """One idle tick. Returns one verdict token; every branch is exact-string.

    COMPLETION -> write proof + notify + stop. RUNNING -> hold (mid-execution).
    HALTED -> keep-human hold / bound-exhausted hold / head-unchanged hold, else
    refire once and record the attempt. Deterministic: no git/net/wait — all
    substrate access is an injected seam.
    """
    if daily_bound is None:
        from loom.config import config

        daily_bound = config().probe_daily_attempt_bound

    # Operator hold is checked FIRST — before status, battery, or any refire
    # decision. A held program produces the typed verdict with the verbatim
    # reason and burns nothing (2026-08-14: a refire pierced an explicit hold
    # and consumed a daily attempt; the executor-side refusal caught it).
    hold_reason = held()
    if hold_reason is not None:
        notify("probe_hold_program", {"reason": hold_reason})
        return PROGRAM_HELD

    status = read_status()
    if status == COMPLETION:
        from loom.config import config

        if config().probe_completion_announce_once:
            proven = already_proven()
            if proven is not None:
                notify(event_probe_hold_already_proven, {"reason": proven})
                return HOLD_ALREADY_PROVEN
        # A use-case program whose battery binding is UNBOUND must refuse the
        # proof, never write one on a vacuously-empty battery (the invalidated
        # 2026-08-17 SUCCESS proof rode exactly this: unset config -> [] ->
        # "no reds"). Unbound = the no-battery default seam; the check reads
        # the injected callables only — zero module-scope IO (round 1 and 2 of
        # the cascade's attempt both crashed import-smoke on module-level
        # file reads; this is the third round, hand-written).
        use_cases = declared_use_cases()
        if use_cases and run_battery is _no_battery:
            notify("proof_refused_no_battery",
                   {"declared_use_cases": use_cases,
                    "reason": "battery binding unbound for a use-case program"})
            return REFUSED_NO_BATTERY
        prior = prior_battery()
        current = run_battery()
        reds = [r for r in current if r.status == "red"]
        if reds:
            regressed = battery_regressions(prior, current)
            if regressed:
                notify(
                    "probe_halt_battery_regression",
                    {"severity": HALT_SEVERITY, "regressed_scenarios": regressed},
                )
                return HOLD_BATTERY_REGRESSION
            notify("probe_hold_battery_red", {"red_scenarios": [r.scenario_id for r in reds]})
            return HOLD_BATTERY_RED
        # The proof is constructed FROM the battery this tick just executed — the
        # results travel into the artifact (a proof carries its evidence inline;
        # the 2026-08-17 vacuous proof was written by a binding that could not see
        # the battery and defaulted every evidence field empty).
        path = write_proof(completion_proof(current), proof_dir)
        notify("probe_completion", {"proof": str(path)})
        return COMPLETED_STOP
    if status != HALTED:  # RUNNING / mid-execution — never refire
        notify("probe_hold_mid_execution", {"status": status})
        return HOLD_MID_EXECUTION

    fclass = _last_failure_class(ledger)
    if fclass in keep_human_classes:
        notify("probe_hold_keep_human", {"failure_class": fclass})
        return HOLD_KEEP_HUMAN
    if _attempts_today(ledger, now, tz) >= daily_bound:
        notify("probe_hold_bound_exhausted", {"bound": daily_bound})
        return HOLD_BOUND_EXHAUSTED
    if not head_advanced(ledger.last_failed_sha()):
        return HOLD_HEAD_UNCHANGED

    outcome = refire()
    ledger.append(
        attempt=len(ledger.read()) + 1,
        sha=outcome.sha,
        outcome="success" if outcome.success else "failure",
        evidence_ref=outcome.evidence_ref,
        stage=None if outcome.success else outcome.stage,
        failure_class=None if outcome.success else outcome.failure_class,
    )
    notify("probe_refired", {"sha": outcome.sha, "success": outcome.success})
    return REFIRED


def main(argv: list[str] | None = None, *, bindings: object | None = None,
         now: Callable[[], float] = time.time) -> str:
    """`python -m loom.rerun_watchdog` — one production idle tick.

    Loads .env BEFORE any config() read / binding construction (the #182
    load-order regression: config() never touches .env by doctrine, so an
    entrypoint that skips load_env ticks against an empty PROBE_PROGRAM_ID),
    builds the production seams, runs exactly one watchdog_tick, prints and
    returns the verdict token. ``bindings`` is injectable for hermetic tests."""
    load_env()
    if bindings is None:
        from loom.rerun_bindings import ProbeUnconfigured, build_bindings
        try:
            bindings = build_bindings()
        except ProbeUnconfigured:
            # B67: the typed refusal event is already recorded; exit clean, no refire.
            print(REFUSED_UNCONFIGURED)
            return REFUSED_UNCONFIGURED
    verdict = watchdog_tick(
        read_status=bindings.read_status,
        head_advanced=bindings.head_advanced,
        refire=bindings.refire,
        ledger=bindings.ledger,
        notify=bindings.notify,
        completion_proof=bindings.completion_proof,
        run_battery=bindings.run_battery,
        prior_battery=bindings.prior_battery,
        held=bindings.held,
        already_proven=bindings.already_proven,
        declared_use_cases=bindings.declared_use_cases,
        proof_dir=bindings.proof_dir,
        now=now,
    )
    print(verdict)
    return verdict


if __name__ == "__main__":  # pragma: no cover — module execution wrapper
    main()
