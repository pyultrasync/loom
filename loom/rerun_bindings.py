"""Production seam bindings for loom.rerun_watchdog.watchdog_tick (B59).

watchdog_tick ships as a pure decision core with SEVEN injectable seams and zero
production callers (P43 finding 2026-08-11). This module supplies the PRODUCTION
binding of every seam over loom's EXISTING machinery — mirroring
loom.plan.execute_bindings (B58), which binds executor.execute_program's ``launch``
seam over the shipped run-launch surface. Every seam stays injectable so
loom.rerun_watchdog.main and the hermetic tests wire fakes; nothing here reads a
clock, runs git, or launches a run except through a seam a test can replace.
Wired by loom.rerun_watchdog.main.
"""
from __future__ import annotations

import json
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from pydantic import ValidationError
from sqlmodel import Session

from loom.battery.__main__ import _load_scenario, run_program
from loom.battery.scenario import (
    Scenario,
    ScenarioResult,
    record_red_status,
    run_scenario,
)
from loom.config import config
from loom.core.events import (
    EventLedger,
    event_probe_brief_unreadable,
    event_rerun_watchdog_refused_unconfigured,
)
from loom.plan.edges import list_program_nodes
from loom.plan.program_run import delivery_refs
from loom.plan.proof import AttemptRecord, BatteryAbsent, CompletionProof, ProofScenarioRow
from loom.probe_ledger import ProbeLedger
from loom.rerun_watchdog import (
    ALREADY_PROVEN_REASON,
    COMPLETION,
    HALTED,
    PROVEN_NOTIFY_KINDS,
    RUNNING,
    STATUS_NOTIFY_KINDS,
    RefireOutcome,
    _no_battery,
)
from loom.storage import RunStatus, init_db, make_engine

# The loom checkout root (parent of the loom package) — read-only HEAD source.
LOOM_REPO_ROOT = Path(__file__).resolve().parents[1]

# Fallbacks when the ledger holds no work_failure record for the probe program
# (e.g. the executor escalated only a program_halt event): the refire attempt is
# still recorded, classified work (ProbeAttempt requires both on a failure row).
_DEFAULT_STAGE = "execute"
_DEFAULT_FAILURE_CLASS = "work"

# The two settings a production tick cannot run without (B67). Exact env names,
# paired with the Config attribute that carries each.
PROBE_SETTINGS: tuple[tuple[str, str], ...] = (
    ("PROBE_PROGRAM_ID", "probe_program_id"),
    ("PROBE_BRIEF_PATH", "probe_brief_path"),
)


class ProbeUnconfigured(RuntimeError):
    """build_bindings refused: probe setting(s) unset or blank (B67). The typed
    refusal event is already recorded when this is raised."""

    def __init__(self, missing: list[str]) -> None:
        super().__init__(f"probe settings unset: {', '.join(missing)}")
        self.missing = missing


@dataclass(frozen=True)
class WatchdogBindings:
    """The seven production seams watchdog_tick requires, as one typed bundle."""

    read_status: Callable[[], str]
    head_advanced: Callable[[str | None], bool]
    refire: Callable[[], RefireOutcome]
    ledger: ProbeLedger
    notify: Callable[[str, dict], None]
    completion_proof: Callable[[], CompletionProof]
    proof_dir: Path
    run_battery: Callable[[], list[ScenarioResult]] = _no_battery
    prior_battery: Callable[[], list[ScenarioResult]] = _no_battery
    held: Callable[[], str | None] = lambda: None
    already_proven: Callable[[], str | None] = lambda: None
    declared_use_cases: Callable[[], list[str]] = list


def held_reader(engine, program_id: str) -> Callable[[], str | None]:
    """held seam: the program's ProgramHold reason when held, else None — read from
    the REAL hold store (loom.plan.edges.get_hold) so `python -m loom.plan hold`
    and the watchdog can never disagree about what held means."""
    from loom.plan.edges import get_hold

    def _held() -> str | None:
        with Session(engine) as session:
            row = get_hold(session, program_id)
        return row.reason if row is not None else None

    return _held


def status_reader(engine, program_id: str) -> Callable[[], str]:
    """read_status seam: derive the program status from its program_nodes rows.
    Exact RunStatus-value equality (never a free string): any ``running`` row ->
    RUNNING; a non-empty set all ``done`` -> COMPLETION; anything else -> HALTED."""

    def _read() -> str:
        with Session(engine) as session:
            statuses = [r.status for r in list_program_nodes(session, program_id)]
        if any(s == RunStatus.running.value for s in statuses):
            return RUNNING
        if statuses and all(s == RunStatus.done.value for s in statuses):
            return COMPLETION
        return HALTED

    return _read


def head_reader(repo_root: Path = LOOM_REPO_ROOT) -> Callable[[], str]:
    """Read-only ``git rev-parse HEAD`` of the loom checkout (never mutates it —
    isolation doctrine). Injectable so tests never touch a real checkout."""

    def _head() -> str:
        return subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "HEAD"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()

    return _head


def head_advanced_binding(head_sha: Callable[[], str]) -> Callable[[str | None], bool]:
    """head_advanced seam: True iff HEAD moved past the last-failed sha. Exact
    string inequality; a None prior (no failure yet) counts as advanced."""

    def _advanced(prev: str | None) -> bool:
        return prev is None or head_sha() != prev

    return _advanced


def _newest_failure(events: EventLedger, program_id: str) -> tuple[str, str, str]:
    """Newest work_failure record for this program -> (stage, failure_class,
    evidence_ref); the doctrine defaults when the ledger holds none."""
    for rec in reversed(events.read()):
        if rec.get("kind") == "work_failure" and rec.get("plan_slug") == program_id:
            d = rec.get("detail") or {}
            return (
                d.get("stage") or _DEFAULT_STAGE,
                d.get("failure_class") or _DEFAULT_FAILURE_CLASS,
                d.get("evidence_ref", ""),
            )
    return _DEFAULT_STAGE, _DEFAULT_FAILURE_CLASS, ""


def refire_binding(
    program_id: str,
    brief_path: str,
    events: EventLedger,
    head_sha: Callable[[], str],
    plan_main: Callable[[list[str]], int],
) -> Callable[[], RefireOutcome]:
    """refire seam: drive one `python -m loom.plan execute` via the plan main()
    function. Exit code 0 -> RefireOutcome(success=True); a non-zero (escalation/
    block) exit -> success=False carrying the newest failure record's stage +
    class. sha is the post-run HEAD in both cases."""

    def _refire() -> RefireOutcome:
        code = plan_main(["execute", "--program", program_id, "--brief", brief_path])
        sha = head_sha()
        if code == 0:
            return RefireOutcome(success=True, sha=sha)
        stage, fclass, ref = _newest_failure(events, program_id)
        return RefireOutcome(
            success=False, sha=sha, stage=stage,
            failure_class=fclass, evidence_ref=ref,
        )

    return _refire


def notify_binding(events: EventLedger, program_id: str) -> Callable[[str, dict], None]:
    """notify seam: record the tick's operator event on the EXISTING EventLedger
    capture stream (never an ad-hoc notifier) — mirrors executor.ledger_escalate."""

    def _notify(name: str, data: dict) -> None:
        events.append(kind=name, run_id=program_id, plan_slug=program_id, detail=data)

    return _notify


def already_proven_reader(events: EventLedger, program_id: str) -> Callable[[], str | None]:
    """already_proven seam (PROBE_COMPLETION_ANNOUNCE_ONCE): ALREADY_PROVEN_REASON iff the
    newest STATUS_NOTIFY_KINDS row for the program on the durable EventLedger the notify
    seam writes is a completion (PROVEN_NOTIFY_KINDS), else None (not proven: a never-
    proven program, or one re-opened since). Exact kind/plan_slug equality, keyed on
    program identity, never on the proof file's date; restart-safe by construction."""

    def _proven() -> str | None:
        for rec in reversed(events.read()):
            if rec.get("plan_slug") != program_id or rec.get("kind") not in STATUS_NOTIFY_KINDS:
                continue
            return ALREADY_PROVEN_REASON if rec.get("kind") in PROVEN_NOTIFY_KINDS else None
        return None

    return _proven


def _brief_use_case_ids(brief_path: str, *, events: EventLedger | None = None,
                        program_id: str = "") -> list[str]:
    """Typed use-case ids from the probe brief — the proof's declared_use_cases
    source. Missing/unreadable brief -> [] (ad-hoc semantics), never a crash:
    the CompletionProof validator is the enforcement layer, this is the carrier.
    A MISSING brief (FileNotFoundError) is silent. With PROBE_BRIEF_READ_FAILURE_EVENTS
    on, an EXISTING but unreadable/unparseable brief emits ONE typed
    probe_brief_unreadable on `events`, keyed on the explicit `program_id`."""
    from pathlib import Path as _P
    try:
        data = json.loads(_P(brief_path).read_text(encoding="utf-8"))
        return [str(u["id"]) for u in (data.get("use_cases") or []) if "id" in u]
    except FileNotFoundError:
        return []
    except (OSError, ValueError, TypeError, KeyError) as exc:
        if events is not None and config().probe_brief_read_failure_events:
            events.append(
                kind=event_probe_brief_unreadable, run_id=program_id, plan_slug=program_id,
                detail={"program_id": program_id,
                        "exception_class": type(exc).__name__,
                        "reason": "probe brief exists but could not be read or parsed"},
            )
        return []


def completion_proof_binding(
    program_id: str,
    ledger: ProbeLedger,
    head_sha: Callable[[], str],
    now: Callable[[], float],
    declared_use_cases: list[str] | None = None,
    merged_pull_requests: Callable[[], list[str]] = list,
) -> Callable[[list], CompletionProof]:
    """completion_proof seam: assemble the P49 CompletionProof from the probe
    ledger rows, current HEAD, and THE BATTERY RESULTS THE TICK JUST EXECUTED —
    the evidence travels into the artifact (2026-08-17: a binding that could not
    see the battery wrote a vacuous SUCCESS proof; the CompletionProof validator
    now refuses a use-case proof without scenario rows, so this binding is what
    makes honest proofs constructible at all). ``declared_use_cases`` comes from
    the program's brief; empty/None keeps ad-hoc behavior (battery_absent marker).
    ``date``/``timestamp`` derive from the injected clock (writer stays clock-free)."""

    def _proof(results: list) -> CompletionProof:
        rows = ledger.read()
        stamp = datetime.fromtimestamp(now(), UTC)
        use_cases = list(declared_use_cases or [])
        return CompletionProof(
            program_id=program_id,
            date=stamp.strftime("%Y-%m-%d"),
            probe_id=program_id,
            sha=head_sha(),
            timestamp=stamp.isoformat(),
            outcome_ref="SUCCESS",
            merged_pull_requests=merged_pull_requests(),
            attempts=[
                AttemptRecord(attempt=r.attempt, sha=r.sha, outcome=r.outcome)
                for r in rows
            ],
            declared_use_cases=use_cases,
            scenario_rows=[
                ProofScenarioRow(scenario_id=res.scenario_id, status=res.status,
                                 detail=res.theme, commands=res.commands)
                for res in results
            ],
            battery_absent=None if use_cases else BatteryAbsent(),
        )

    return _proof


def battery_binding(
    program_id: str,
    repo_path: str,
    battery_root: Path,
) -> Callable[[], list[ScenarioResult]]:
    """run_battery seam: run the program's use-case battery against repo_path via the
    shipped runner (run_program, which persists each typed ScenarioResult row to
    red_status.jsonl). Fail-soft: an unconfigured program id or repo path -> [] -> the
    completion gate passes."""

    def _run() -> list[ScenarioResult]:
        if not program_id or not repo_path:
            return []
        return run_program(program_id, Path(repo_path), battery_root=battery_root)

    return _run


_LEGACY_ROW_DETAIL = "(legacy row, pre-detail-requirement)"


def _coerce_prior_row(line: str) -> ScenarioResult:
    """Deserialize one red_status.jsonl row, tolerating pre-#293 legacy rows whose RED
    status carries empty/missing detail (they predate the non-empty-detail validator,
    finding scenario-red-carries-no-evidence). Such a row is coerced with a placeholder
    detail so the green->red regression diff -- which consumes only scenario_id + status
    -- still sees it. A row failing validation for any OTHER reason re-raises loud."""
    try:
        return ScenarioResult.model_validate_json(line)
    except ValidationError:
        data = json.loads(line)
        if data.get("status") == "red" and not str(data.get("detail") or "").strip():
            data["detail"] = _LEGACY_ROW_DETAIL
            return ScenarioResult.model_validate(data)
        raise


def prior_battery_binding(
    program_id: str,
    battery_root: Path,
) -> Callable[[], list[ScenarioResult]]:
    """prior_battery seam: the last recorded status per scenario_id from the program's
    durable red_status.jsonl ledger (the store run_program appends to). Read BEFORE the
    current run appends so the diff sees the prior state. Fail-soft: no program id / no
    ledger -> [] -> no prior -> no regression (degenerate case)."""

    def _prior() -> list[ScenarioResult]:
        if not program_id:
            return []
        ledger = Path(battery_root) / program_id / "red_status.jsonl"
        if not ledger.exists():
            return []
        latest: dict[str, ScenarioResult] = {}
        for line in ledger.read_text(encoding="utf-8").splitlines():
            if line.strip():
                row = _coerce_prior_row(line)
                latest[row.scenario_id] = row
        return list(latest.values())

    return _prior


def declared_scenarios(
    battery_dir: Path,
    declared: list[str],
    warn: Callable[[str, dict], None],
) -> list[Scenario]:
    """Load every scenario_*.py under battery_dir; KEEP only those whose scenario_id
    is in `declared` (exact set membership — no prefix/fuzzy match). Each dropped file
    emits exactly one 'battery_undeclared_scenario' WARNING carrying its scenario_id +
    path, never a crash. Duplicate ids in `declared` fail loud (ValueError) — a
    divergent declared set is never silently deduped."""
    if len(set(declared)) != len(declared):
        seen: set[str] = set()
        dups: list[str] = []
        for i in declared:
            if i in seen and i not in dups:
                dups.append(i)
            seen.add(i)
        raise ValueError(f"duplicate declared_use_cases ids: {dups}")
    allowed = set(declared)
    kept: list[Scenario] = []
    for path in sorted(Path(battery_dir).glob("scenario_*.py")):
        scenario = _load_scenario(path)
        if scenario.scenario_id in allowed:
            kept.append(scenario)
        else:
            warn("battery_undeclared_scenario",
                 {"scenario_id": scenario.scenario_id, "path": str(path)})
    return kept


def declared_battery_seam(
    battery_dir: Path,
    repo_path: str,
    declared: list[str],
    warn: Callable[[str, dict], None],
) -> Callable[[], list[ScenarioResult]]:
    """run_battery seam over ONLY the declared scenarios under battery_dir (undeclared
    files warned + excluded by declared_scenarios). Returns the _no_battery SENTINEL
    when NO declared scenario remains (all-undeclared / unbound) so the tick's existing
    REFUSED_NO_BATTERY path fires — never a hollow [] seam that forges a silent green."""
    kept = declared_scenarios(battery_dir, declared, warn)
    if not kept:
        return _no_battery

    def _run() -> list[ScenarioResult]:
        results: list[ScenarioResult] = []
        for scenario in kept:
            result = run_scenario(scenario, checkout_path=Path(repo_path))
            record_red_status(result, battery_dir=Path(battery_dir))
            results.append(result)
        return results

    return _run


def build_bindings(
    *,
    engine=None,
    events: EventLedger | None = None,
    plan_main: Callable[[list[str]], int] | None = None,
    head_sha: Callable[[], str] | None = None,
    now: Callable[[], float] = time.time,
) -> WatchdogBindings:
    """Compose the seven production seams from config() (called AFTER load_env by
    loom.rerun_watchdog.main). No hardcoded program id / brief path — both flow
    from config().probe_program_id / probe_brief_path. Every dependency is an
    injectable keyword so tests build the bundle without git/DB/subprocess."""
    cfg = config()
    # B67: refuse BEFORE any engine, brief read or refire seam is built. A blank or
    # whitespace-only value counts as unset (the crash read an EMPTY brief path).
    missing = [env for env, attr in PROBE_SETTINGS if not getattr(cfg, attr).strip()]
    if missing:
        if events is None:
            events = EventLedger(Path(cfg.graph_checkpoint_path).parent / "events.jsonl")
        events.append(
            kind=event_rerun_watchdog_refused_unconfigured,
            run_id="rerun_watchdog",
            detail={"missing": missing,
                    "reason": "probe setting(s) unset; refusing to refire"},
        )
        raise ProbeUnconfigured(missing)
    program_id = cfg.probe_program_id
    brief_path = cfg.probe_brief_path
    state_dir = Path(cfg.graph_checkpoint_path).parent
    if engine is None:
        engine = make_engine(cfg.database_url)
        init_db(engine)
    if events is None:
        events = EventLedger(state_dir / "events.jsonl")
    if head_sha is None:
        head_sha = head_reader()
    if plan_main is None:
        from loom.plan.__main__ import main as plan_main
    ledger = ProbeLedger(state_dir / "probe_ledger.jsonl")
    declared = _brief_use_case_ids(brief_path, events=events, program_id=program_id)
    notify = notify_binding(events, program_id)
    # run_battery runs ONLY scenarios whose id is declared in the brief; each
    # undeclared scenario file emits one WARNING (id + path) via `notify` and is
    # never counted. An all-undeclared (or unbound) battery resolves to the
    # _no_battery SENTINEL so the tick's REFUSED_NO_BATTERY path fires — never a
    # hollow [] seam that would forge a silent green (2026-08-17 vacuous proof).
    if cfg.battery_program_id and cfg.battery_repo_path:
        run_battery = declared_battery_seam(
            LOOM_REPO_ROOT / "battery" / cfg.battery_program_id,
            cfg.battery_repo_path, declared, notify,
        )
    else:
        run_battery = _no_battery
    return WatchdogBindings(
        read_status=status_reader(engine, program_id),
        head_advanced=head_advanced_binding(head_sha),
        refire=refire_binding(program_id, brief_path, events, head_sha, plan_main),
        ledger=ledger,
        notify=notify,
        completion_proof=completion_proof_binding(
            program_id, ledger, head_sha, now,
            declared_use_cases=declared,
            merged_pull_requests=lambda: delivery_refs(engine, program_id)),
        proof_dir=state_dir / "integration",
        declared_use_cases=lambda: declared,
        run_battery=run_battery,
        prior_battery=prior_battery_binding(
            cfg.battery_program_id, LOOM_REPO_ROOT / "battery",
        ),
        held=held_reader(engine, program_id),
        already_proven=already_proven_reader(events, program_id),
    )
