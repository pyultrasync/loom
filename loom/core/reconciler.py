"""GRAPH-SPEC v4 §7 reconciler (e2c) — the poll-driven fallback resume path.

One :func:`tick` is a single reconciliation pass in the §7 order,
resume-before-mirror [F5]:

(a) RESUME — claimable runs (``awaiting_approval``/``quota_paused``/
    ``resource_paused``) whose PL issue reads ``Approved`` or whose stored
    ``resume_after`` has passed go through the ONE §5.3 helper
    (:func:`loom.runner.resume.reap_then_claim`) — covering lost AND
    consumed-no-op webhooks [RR13] and deferred still-alive attempts [F14].
(b) DEFERRED-MIRROR — paused runs (EXACTLY ``quota_paused``/
    ``resource_paused``) get the eventually-consistent PL ``Blocked`` mirror
    (§5.1); an ``Approved`` issue is a resume signal owned by (a), never
    overwritten [F5]; zero-issue runs (pre-issue DB-only pauses [F14]) skip.
(b1) FINISHED-RUN WRITE-BACK — a program node whose newest run is ``done`` but whose
    issue is not completed on the board gets the driver's own Done write
    (:mod:`loom.plan.done_writeback`), once per run; a failed write retries next tick.
(c) STALE-RESUMING RE-CLAIM — ``resuming`` rows past ``claim_lease_sec`` are
    re-claimed via :func:`loom.runner.resume.reclaim_stale_resuming` [F6].
(d) DIVERGENCE → BLOCKED (R4) — a paused run's issue pinned by §5.2 at
    ``Blocked`` (mirror landed) or its recorded ``return_state`` (mirror
    pending) that sits in ANY OTHER gate state (and is not ``Approved`` — (a)'s
    signal — nor ``Shipped`` — a legitimate pre-pause mid-wave ship) cannot be
    reconciled: loud PL ``Blocked`` + comment + events record. NEVER auto-heal.

Boot (§5.4) DELEGATES to :func:`loom.server.runs.boot_pass` — exactly one
implementation; this module contains no hand-rolled state-flip UPDATE.
Resume/claim transitions likewise live only in ``loom.runner.resume``.

``(project_id, issue_id)`` pairs come from the LG checkpoint's ``plane_refs``
(the ONLY carrier of project_id — pending_gate/pause_state carry issue_id
only); ``refs_for=`` is the injectable seam over that read. The poll cadence is
:func:`poll_interval_sec` (``config().reconciler_poll_sec``); looping the tick
belongs to its owner — a single tick never sleeps.
"""

from __future__ import annotations

import logging
import sqlite3
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from sqlalchemy import func, update
from sqlmodel import Session, select

from loom.config import config
from loom.core.attention import HELD_PROGRAM_NOTICE_KEY, AttentionLedger
from loom.core.events import (
    MERGE_POLICY_HOLD_KIND,
    REQUEUE_ELIGIBLE_CLASSES,
    EventLedger,
    event_held_program_check_skipped,
    event_held_program_paused_run,
    event_held_program_paused_run_cleared,
    event_requeue_declined_repeat_signature,
    event_resume_shape_uninterpretable,
    event_run_quiet_running,
    event_run_repaused_substrate_limit,
    event_stale_queued_run_claimed,
)
from loom.plane.mapping import APPROVAL_STATE, transition_allowed
from loom.plane.schemas import IssueUpdate, PlaneAPIError
from loom.resources import is_substrate_limit, parse_reset_ts
from loom.runner.local_board_hold import PATH_RECONCILER_TICK, hold_if_local_board_project_missing
from loom.runner.resume import reap_then_claim, reclaim_stale_resuming
from loom.runner.runner import RunStatus as RunnerRunStatus
from loom.server.runs import GRAPH_RUN_ARGV, boot_pass, claim_running_and_resume, identity_matches
from loom.storage import QuotaLedger, Run, RunStatus

_log = logging.getLogger("loom.core.reconciler")

_CLAIMABLE = (RunStatus.awaiting_approval, RunStatus.quota_paused, RunStatus.resource_paused)
_PAUSED = (RunStatus.quota_paused, RunStatus.resource_paused)  # §7(b)/(d) scope, exact

# paused-env-run-with-refs-report (DARK, RECONCILER_PAUSED_REFS_REPORT): the reason and
# the operator's resume options for a referenced resource_paused run with no resume_after.
_PAUSED_REFS_REASON = ("resource_paused with no resume_after and board issue refs — the "
                       "issues sit Blocked; auto-resume cannot act")
_PAUSED_REFS_RESUME_OPTIONS = (
    ("remedy, then transition a referenced issue from Blocked to Approved — the next "
     "reconciler tick resumes the run"),
    "cancel the run",
)

_REQUEUE_ELIGIBLE = REQUEUE_ELIGIBLE_CLASSES  # B35: only these persisted classes requeue


def _escalate_at_ceiling(
    run_id: str,
    plan_slug: str,
    failure_trail: str,
    now: str,
    ledger: AttentionLedger,
) -> bool:
    """Emit exactly one visible operator escalation with the final failure trail."""
    return ledger.escalate(run_id=run_id, plan_slug=plan_slug, evidence=failure_trail, now=now)


def _failure_trail_for(run_id: str) -> str | None:
    """Return the final failure trail for a run, or None if unavailable."""
    return None


def _plan_slug_for(run_id: str) -> str | None:
    """Return the plan slug for a run, or None if unavailable."""
    return None


def requeue_cooling_down(failed_ts: float, now: float) -> bool:
    """True while a failed run is still inside the wait before its auto-requeue [B35].
    Shared by pass (g) and the run-program follow; both times are wall-clock."""
    return now - failed_ts < config().requeue_cooldown_sec


def poll_interval_sec() -> int:
    """The tick cadence for the loop owner — read, never slept-on in a tick."""
    return config().reconciler_poll_sec


def _checkpoint_refs(run_id: str) -> list[tuple[str, str]]:
    """Default ``refs_for``: ``plane_refs`` out of the SqliteSaver checkpoint
    (thread_id == run_id) at ``config().graph_checkpoint_path``."""
    from langgraph.checkpoint.sqlite import SqliteSaver

    path = Path(config().graph_checkpoint_path)
    if not path.exists():
        return []
    conn = sqlite3.connect(str(path), check_same_thread=False)
    try:
        tup = SqliteSaver(conn).get_tuple({"configurable": {"thread_id": run_id}})
    finally:
        conn.close()
    if tup is None:
        return []
    refs = (tup.checkpoint.get("channel_values") or {}).get("plane_refs") or {}
    return [(r["project_id"], r["issue_id"]) for r in refs.values()]


def _write_blocked(plane, project_id: str, issue_id: str,
                   names: dict[str, str], comment_html: str) -> None:
    """The runs.py cancel-mirror shape: state write, then the loud comment."""
    blocked_id = next(sid for sid, n in names.items() if n == "Blocked")
    plane.update_issue(project_id, issue_id, IssueUpdate(state=blocked_id))
    plane.create_comment(project_id, issue_id, comment_html)


def _resource_resume_decision(*, attempts: int, updated_ts: float, resume_after,
                              pending_gate: dict[str, Any], now, wall_now,
                              cooldown: int, max_hold: int) -> str:
    """B48 auto-resume verdict for a resource_paused run — exact tokens only.
    Total hold is bounded as attempts*cooldown (reconciler owns `attempts`; the
    create path is out of scope so there is no persisted hold-start ts)."""
    if pending_gate.get("resource_hold_escalated"):
        return "parked"                         # operator owns it — no auto action
    if attempts * cooldown >= max_hold:
        return "escalate"                       # total-hold clamp exhausted
    if wall_now() - updated_ts < cooldown:
        return "wait"                           # retry spacing not yet elapsed
    if now() < resume_after:
        return "wait"                           # reset time not reached
    return "resume"


def _escalate_resource_hold(engine, plane, issues, run_id, now) -> None:
    """Exhausted resource hold: stop retrying, escalate to the OPERATOR only —
    a loud PL comment per issue ref + an events record, and mark the run so it
    is not re-escalated or auto-resumed. NEVER reap_then_claim / runner.submit
    (no model-agent channel)."""
    for project_id, issue_id, _names, _current in issues:
        plane.create_comment(
            project_id, issue_id,
            f"<p><b>loom resource hold exhausted.</b></p><p>run {run_id} exceeded "
            "RESOURCE_MAX_HOLD_SEC of substrate unavailability; auto-resume stopped. "
            "Operator action required to resume.</p>",
        )
    _events_ledger(now).append(
        kind="resource_hold_exhausted", run_id=run_id,
        detail={"reason": "resource_max_hold_exceeded"},
    )
    with Session(engine) as session:
        run = session.get(Run, run_id)
        gate = dict(run.pending_gate or {})
        gate["resource_hold_escalated"] = True
        run.pending_gate = gate
        session.add(run)
        session.commit()


def _reconcile_run(engine, runner, plane, run_id: str, status: RunStatus,
                   pause_state: dict[str, Any], pending_gate: dict[str, Any],
                   refs: list[tuple[str, str]], *, now, wall_now=time.time,
                   attempts: int = 0, updated_ts: float = 0.0,
                   cooldown: int = 0, max_hold: int = 0) -> None:
    issues: list[tuple[str, str, dict[str, str], str | None]] = []
    for project_id, issue_id in refs:
        issue = plane.get_issue(project_id, issue_id)
        names = {s.id: s.name for s in plane.list_states(project_id).results}
        issues.append((project_id, issue_id, names, names.get(issue.state)))

    # (a) resume — Approved issue, or the stored resume_after has passed. A
    # resource_paused run carrying a known resume_after (B48) is additionally
    # spaced by RESOURCE_RETRY_COOLDOWN_SEC and clamped by RESOURCE_MAX_HOLD_SEC:
    # past the clamp auto-resume STOPS and the run is escalated to the OPERATOR
    # (events + PL comment), never re-submitted to a model agent. A pause with
    # NO resume_after (unknown reset time) is the operator-probe case and keeps
    # its prior behavior — it never auto-resumes here.
    resume_after = pending_gate.get("resume_after")
    approved = any(current == APPROVAL_STATE for *_, current in issues)
    # deterministic-merge-policy-hold-resume (b): a merge-policy ship hold NEVER
    # resumes from the live Plane mirror (the 2026-09-07 lagging-Approved early-ship
    # race, and the Blocked-landed stuck case). Its SOLE resume signal is the recorded
    # typed approval flag the webhook writes; the mirror is not consulted for it.
    if pending_gate.get("kind") == MERGE_POLICY_HOLD_KIND:
        approved = bool(pending_gate.get("approval_recorded"))
    # B48 legacy/degenerate-shape loud skip (2026-08-21; captured fixture: run
    # f8a27947 sat resource_paused for 18 DAYS with pending_gate holding no
    # resume_after while pause_state carried a legacy approval-gate map — the
    # documented "never auto-resumes here" branch below was SILENT, so nothing
    # and nobody was ever told). A resource_paused row whose resume shape is
    # uninterpretable emits exactly ONE resume_shape_uninterpretable event and
    # is marked so it never silently re-evaluates every tick. Scope: rows with NO
    # issue refs — a row WITH refs already speaks through the PL divergence/
    # approval paths; a ref-less row (the f8a27947 shape) has no voice at all.
    # Operator-probe semantics unchanged — we still never auto-resume it.
    # paused-env-run-with-refs-report (DARK): a referenced row of the same shape (the ship
    # stage's environment pause: kind-less pending_gate, issues Blocked) is otherwise silent
    # forever. Typed holds (pending_gate['kind'] set, e.g. merge-policy) keep their own voice.
    with_refs = (bool(issues) and config().reconciler_paused_refs_report
                 and pending_gate.get("kind") is None)
    if (status == RunStatus.resource_paused and not approved
            and resume_after is None
            and (not issues or with_refs)
            and not pending_gate.get("resume_shape_uninterpretable_flagged")):
        detail: dict[str, Any] = {
            "reason": "resource_paused with no resume_after — legacy or "
                      "operator-probe shape; auto-resume cannot act",
            "pending_gate_keys": sorted(pending_gate),
            "pause_state_keys": sorted(pause_state or {})}
        if issues:
            detail["reason"] = _PAUSED_REFS_REASON
            detail["issue_refs"] = [{"project_id": p, "issue_id": i}
                                    for p, i, _n, _c in issues]
            detail["resume_options"] = list(_PAUSED_REFS_RESUME_OPTIONS)
        _events_ledger(now).append(
            kind=event_resume_shape_uninterpretable, run_id=run_id, detail=detail,
        )
        with Session(engine) as session:
            run = session.get(Run, run_id)
            gate = dict(run.pending_gate or {})
            gate["resume_shape_uninterpretable_flagged"] = True
            run.pending_gate = gate
            session.add(run)
            session.commit()
    if status == RunStatus.resource_paused and not approved and resume_after is not None:
        decision = _resource_resume_decision(
            attempts=attempts, updated_ts=updated_ts, resume_after=resume_after,
            pending_gate=pending_gate, now=now, wall_now=wall_now,
            cooldown=cooldown, max_hold=max_hold,
        )
        if decision == "escalate":
            _escalate_resource_hold(engine, plane, issues, run_id, now)
            return  # exhausted — operator owns resume; never a model agent
        if decision == "resume":
            with Session(engine) as session:
                session.exec(
                    update(Run)
                    .where(Run.run_id == run_id, Run.status == RunStatus.resource_paused)
                    .values(attempts=attempts + 1)
                )
                session.commit()
            reap_then_claim(runner, engine, run_id, now=now)
            return  # claimed, deferred-live, or lost a race — never also mirror
        # "wait"/"parked": fall through to the deferred-mirror path below.
    elif approved or (resume_after is not None and now() >= resume_after):
        reap_then_claim(runner, engine, run_id, now=now)
        return  # claimed, deferred-live, or lost a race — never also mirror

    if status not in _PAUSED:
        return  # awaiting_approval runs get no mirror and no divergence check

    for project_id, issue_id, names, current in issues:
        if current == APPROVAL_STATE:
            continue  # resume signal owned by (a) — never overwritten [F5]
        entry = pause_state.get(issue_id)
        if (
            entry is not None
            and current is not None
            and current not in ("Blocked", "Shipped", entry.get("return_state"))
        ):
            # (d) divergence (R4): §5.2 pinned this issue at Blocked or its
            # recorded return_state; anything else is irreconcilable — loud.
            if transition_allowed(current, "Blocked"):
                _write_blocked(
                    plane, project_id, issue_id, names,
                    "<p><b>loom detected state divergence.</b></p>"
                    f"<p>run {run_id} is paused ({status.value}) with recorded "
                    f"return state {entry.get('return_state')!r}, but this issue "
                    f"was found in {current!r}. Blocked pending operator review — "
                    "loom never repairs divergence silently.</p>",
                )
            _events_ledger(now).append(
                kind="divergence", run_id=run_id,
                detail={"project_id": project_id, "issue_id": issue_id,
                        "observed_state": current, "run_status": status.value,
                        "expected": ["Blocked", "Shipped", APPROVAL_STATE,
                                     entry.get("return_state")]},
            )
            _log.error("divergence: run %s issue %s in %r (return_state %r) — blocked loud",
                       run_id, issue_id, current, entry.get("return_state"))
            continue
        # (b) deferred mirror — eventual consistency for a pause-time PL miss.
        if current == "Blocked":
            continue  # mirror already landed
        if current is None or not transition_allowed(current, "Blocked"):
            _log.info("mirror %s: issue %s in %r — no legal Blocked edge, skipping",
                      run_id, issue_id, current)
            continue
        _write_blocked(
            plane, project_id, issue_id, names,
            f"<p><b>loom paused this issue.</b></p><p>run {run_id} is "
            f"{status.value}; deferred pause mirror written by the reconciler. "
            "Remedy, then transition the issue out of Blocked to resume.</p>",
        )


def _events_ledger(now) -> EventLedger:
    path = Path(config().graph_checkpoint_path).parent / "events.jsonl"
    return EventLedger(path, now=now)


def _run_failure_signatures(events: list[dict[str, Any]], run_id: str) -> list:
    """Ordered per-run failure signatures from this run's run_failure ledger
    records — (failure_class, stage, classifying_rule), the SAME stable key
    loom.failure_grouping computes. Filtered by run_id, so the comparison is
    strictly per-run (never cross-run/global). Fail-loud on a malformed record,
    mirroring loom.ledger_summary/failure_grouping."""
    from loom.failure_grouping import FailureSignature
    from loom.ledger_summary import RUN_FAILURE_KIND

    sigs = []
    for e in events:
        if e.get("run_id") != run_id or e.get("kind") != RUN_FAILURE_KIND:
            continue
        d = e.get("detail") or {}
        sigs.append(FailureSignature(
            failure_class=str(d["failure_class"]),
            stage=str(d["stage"]),
            classifying_rule=str(d["classifying_rule"]),
        ))
    return sigs


_REPAUSE_FAILURE_TEXT_KEYS = ("error_tail", "error", "reason")


def _run_failure_text(events: list[dict[str, Any]], run_id: str) -> str:
    """Concatenate every stored failure-text field across a run's ledger events."""
    parts: list[str] = []
    for e in events:
        if e.get("run_id") != run_id:
            continue
        detail = e.get("detail") or {}
        for key in _REPAUSE_FAILURE_TEXT_KEYS:
            val = detail.get(key)
            if isinstance(val, str):
                parts.append(val)
    return "\n".join(parts)


def _release_program_halt(engine, run_id: str, ledger: EventLedger,
                          now: Callable[[], float] = time.time) -> None:
    """program-durable-halt: a halt latched on a run the reconciler just
    reclassified as a substrate-limit PAUSE was never a work failure — acknowledge
    the halted row for that program node (typed program_halt_released); the operator
    keeps every other halt. A repause of a DIFFERENT run than the one the halt latched
    on declines the release and says so (typed program_halt_release_declined) — never
    a silent no-op for an operator who expected the un-halt."""
    if not config().program_durable_halt:
        return
    from loom.core.events import (
        event_program_halt_release_declined,
        event_program_halt_released,
    )
    from loom.plan.edges import ProgramHalt

    released: dict[str, Any] | None = None
    declined: dict[str, Any] | None = None
    with Session(engine) as session:
        run = session.get(Run, run_id)
        if run is None or not run.program_id or not run.plane_issue_id:
            return
        row = session.get(ProgramHalt, (run.program_id, run.plane_issue_id))
        if row is None or not row.halted:
            return  # nothing halted on this node: a plain miss, not a divergence
        if row.evidence_run_id != run_id:
            declined = {"program_id": run.program_id, "halt_issue": run.plane_issue_id,
                        "halt_evidence_run_id": row.evidence_run_id,
                        "repaused_run_id": run_id,
                        "reason": "the halt latched on a different run; it stands"}
        else:
            # ACKNOWLEDGE, never delete: the row's reason + evidence are the halt's
            # provenance, and record_halt reads acknowledged_at to decide whether a
            # LATER failure of the same issue re-arms the halt. A delete would both
            # erase the history and make the next stale-evidence pass re-halt.
            row.halted = False
            row.acknowledged_at = now()
            row.skip_reported = False
            session.add(row)
            session.commit()
            released = {"program_id": run.program_id, "halt_issue": run.plane_issue_id,
                        "halt_reason": row.reason, "released_by": "substrate_repause",
                        "run_id": run_id}
    if declined is not None:
        ledger.append(kind=event_program_halt_release_declined,
                      run_id=declined["halt_issue"], plan_slug=declined["program_id"],
                      detail=declined)
        return
    ledger.append(kind=event_program_halt_released, run_id=released["halt_issue"],
                  plan_slug=released["program_id"], detail=released)


def repause_misclassified_substrate_runs(
    engine, *, ledger: EventLedger | None = None,
    now: Callable[[], float] | None = None,
) -> list[str]:
    """Reconciler remediation for already-misrecorded substrate-limit runs. A run stored
    RunStatus.failed with failure_class=='work' whose recorded failure text carries a
    pinned substrate-limit marker is reclassified to RunStatus.resource_paused carrying
    the parsed reset time in pending_gate['resume_after']. Returns reclassified run_ids."""
    _now = now or time.time
    ledger = ledger if ledger is not None else _events_ledger(_now)
    with Session(engine) as session:
        candidates = [
            r.run_id for r in session.exec(
                select(Run).where(
                    Run.status == RunStatus.failed,
                    Run.failure_class == "work",
                )
            ).all()
        ]
    if not candidates:
        return []  # nothing to reclassify — skip the (large) ledger read
    events = ledger.read()
    repaused: list[str] = []
    for run_id in candidates:
        text = _run_failure_text(events, run_id)
        if not is_substrate_limit(text):
            continue
        resume_after = parse_reset_ts(text, now=_now())
        gate = {"resume_after": resume_after} if resume_after is not None else None
        with Session(engine) as session:
            res = session.exec(
                update(Run)
                .where(Run.run_id == run_id, Run.status == RunStatus.failed)
                .values(status=RunStatus.resource_paused, failure_class="resource",
                        pending_gate=gate, updated_ts=_now())
            )
            session.commit()
        if res.rowcount != 1:
            continue
        repaused.append(run_id)
        ledger.append(
            kind=event_run_repaused_substrate_limit, run_id=run_id,
            detail={"reason": "stored failed/work failure text carries a substrate-limit "
                              "marker — reclassified to resource_paused",
                    "resume_after": resume_after, "prior_class": "work"},
        )
        _release_program_halt(engine, run_id, ledger, _now)
    return repaused


HOLD_REASON_EMPTY = "no hold reason recorded"  # a hold set with a blank reason


def report_held_program_paused_runs(
    engine, *, ledger: EventLedger | None = None,
    now: Callable[[], float] | None = None,
) -> list[str]:
    """REPORT-ONLY (reconciler-held-program-paused-run-notice). A paused run (every
    status in _PAUSED) whose program carries a durable ProgramHold gets ONE typed
    held_program_paused_run per (run, hold) and its pending_gate stamped with
    HELD_PROGRAM_NOTICE_KEY so the canonical attention entry names the hold. Dedup is
    durable: the stamp carries the hold's held_at, so a re-hold after a release reports
    again. A stamp whose hold is gone is removed (typed _cleared); an unreadable hold
    record is a typed _check_skipped. Writes are a CAS on the unchanged status and
    touch ONLY pending_gate — never status, never updated_ts (the B48 cooldown clock).
    Returns the run_ids reported this pass."""
    from sqlalchemy.exc import SQLAlchemyError

    from loom.plan.edges import get_hold

    _now = now or time.time
    ledger = ledger if ledger is not None else _events_ledger(_now)
    with Session(engine) as session:
        paused = [
            (r.run_id, r.status, r.program_id, dict(r.pending_gate or {}))
            for r in session.exec(select(Run).where(Run.status.in_(_PAUSED))).all()
            if r.program_id
        ]
    reported: list[str] = []
    for run_id, status, program_id, gate in paused:
        prior = gate.get(HELD_PROGRAM_NOTICE_KEY)
        with Session(engine) as session:
            try:
                hold = get_hold(session, program_id)
            except SQLAlchemyError as exc:
                ledger.append(
                    kind=event_held_program_check_skipped, run_id=run_id,
                    plan_slug=program_id,
                    detail={"reason": "program hold record unreadable; notice not evaluated",
                            "error": f"{type(exc).__name__}: {exc}",
                            "run_status": status.value})
                continue
            held_at = hold.held_at if hold is not None else None
            hold_reason = hold.reason if hold is not None else ""
        if hold is None and prior is None:
            continue  # program not held, nothing stamped — no notice
        if isinstance(prior, dict) and held_at is not None and prior.get("held_at") == held_at:
            continue  # already reported for this hold epoch
        new_gate = dict(gate)
        if held_at is None:
            new_gate.pop(HELD_PROGRAM_NOTICE_KEY)
        else:
            shown = hold_reason if hold_reason.strip() else HOLD_REASON_EMPTY
            new_gate[HELD_PROGRAM_NOTICE_KEY] = {
                "program_id": program_id, "hold_reason": shown, "held_at": held_at}
        with Session(engine) as session:
            res = session.exec(
                update(Run)
                .where(Run.run_id == run_id, Run.status == status)
                .values(pending_gate=new_gate)
            )
            session.commit()
        if res.rowcount != 1:
            continue  # the run left its paused status under us — nothing to report
        if held_at is None:
            ledger.append(
                kind=event_held_program_paused_run_cleared, run_id=run_id,
                plan_slug=program_id,
                detail={"reason": "program no longer held; stale hold notice removed",
                        "program_id": program_id, "prior_held_at": prior.get("held_at")
                        if isinstance(prior, dict) else None,
                        "run_status": status.value})
            continue
        ledger.append(
            kind=event_held_program_paused_run, run_id=run_id, plan_slug=program_id,
            detail={"reason": "paused run's program is on a durable operator hold; "
                              "report-only, status unchanged",
                    "run_id": run_id, "program_id": program_id,
                    "hold_reason": shown,
                    "hold_reason_recorded": bool(hold_reason.strip()),
                    "held_at": held_at, "run_status": status.value})
        reported.append(run_id)
    return reported


def report_quiet_running_runs(
    engine, *, ledger: EventLedger | None = None,
    now: Callable[[], float] | None = None,
    quiet_limit_sec: int | None = None,
) -> list[str]:
    """REPORT-ONLY, DARK (reconciler-quiet-running-run-event). A `running` run whose
    latest own recorded activity — max(created_ts, updated_ts, proc_start_ts, its newest
    events.jsonl row ts, its newest quota_ledger row ts), all wall-clock — is older than
    the quiet limit gets ONE typed run_quiet_running per quiet episode. Dedup is derived
    from the ledger (survives restarts): skip when a run_quiet_running for the run already
    exists at or after its latest activity; the event's own rows never count as activity.
    Never touches status or any Run column. Returns the run_ids reported this pass."""
    _now = now or time.time
    ledger = ledger if ledger is not None else _events_ledger(_now)
    limit = config().reconciler_quiet_run_sec if quiet_limit_sec is None else quiet_limit_sec
    with Session(engine) as session:
        running = [
            (r.run_id, max(r.created_ts or 0.0, r.updated_ts or 0.0, r.proc_start_ts or 0.0))
            for r in session.exec(select(Run).where(Run.status == RunStatus.running)).all()
        ]
        if not running:
            return []  # no running run — nothing to observe
        quota_last = dict(session.exec(
            select(QuotaLedger.run_id, func.max(QuotaLedger.ts))
            .where(QuotaLedger.run_id.in_([rid for rid, _ in running]))
            .group_by(QuotaLedger.run_id)
        ).all())
    event_last: dict[str, float] = {}
    reported_at: dict[str, float] = {}
    for rec in ledger.read():
        ts = rec.get("ts")
        if not isinstance(ts, (int, float)):
            continue
        bucket = reported_at if rec.get("kind") == event_run_quiet_running else event_last
        rid = rec.get("run_id")
        if ts > bucket.get(rid, float("-inf")):
            bucket[rid] = float(ts)
    now_ts = _now()
    reported: list[str] = []
    for run_id, baseline in running:
        last = max(baseline, event_last.get(run_id, 0.0), quota_last.get(run_id) or 0.0)
        quiet = now_ts - last
        if quiet <= limit:
            continue  # recent activity — not quiet
        if reported_at.get(run_id, float("-inf")) >= last:
            continue  # already reported for this quiet episode
        ledger.append(
            kind=event_run_quiet_running, run_id=run_id,
            detail={"reason": "running run's latest recorded activity is older than "
                              "RECONCILER_QUIET_RUN_SEC; report-only, status unchanged",
                    "run_id": run_id, "quiet_sec": int(quiet),
                    "last_activity_ts": last, "quiet_limit_sec": limit,
                    "run_status": RunStatus.running.value})
        reported.append(run_id)
    return reported


def tick(
    engine,
    runner,
    plane,
    *,
    now: Callable[[], float] | None = None,
    sleep: Callable[[float], None] | None = None,
    refs_for: Callable[[str], Iterable[tuple[str, str]]] | None = None,
    wall_now: Callable[[], float] | None = None,
    proc_alive: Callable[[int], bool] | None = None,
    proc_start_time: Callable[[int], float | None] | None = None,
    gc: Callable[[], None] | None = None,
    attention_ledger: AttentionLedger | None = None,
    now_fn: Callable[[], str] | None = None,
) -> None:
    """One §7 reconciliation pass — see the module docstring for (a)-(d)."""
    now = now or time.monotonic
    sleep = sleep or time.sleep  # seam parity with resume.py; a single tick never sleeps
    refs_for = refs_for or _checkpoint_refs
    wall_now = wall_now or time.time  # created_ts is persisted wall-clock (create_run), not monotonic

    runner.reap()  # §5.3 reap trigger: every reconciler tick [RR5]

    with Session(engine) as session:
        claimable = [
            (r.run_id, r.status, dict(r.pause_state or {}),
             dict(r.pending_gate or {}), r.attempts or 0, r.updated_ts or 0.0)
            for r in session.exec(select(Run).where(Run.status.in_(_CLAIMABLE))).all()
        ]
        resuming_ids = [
            r.run_id
            for r in session.exec(select(Run).where(Run.status == RunStatus.resuming)).all()
        ]

    cfg = config()
    for run_id, status, pause_state, pending_gate, attempts, updated_ts in claimable:
        try:
            refs = list(refs_for(run_id))
            if hold_if_local_board_project_missing(engine, run_id, path=PATH_RECONCILER_TICK,
                                                   refs=refs):
                continue  # held: missing local-board project — never resumed, never mirrored
            _reconcile_run(engine, runner, plane, run_id, status, pause_state,
                           pending_gate, refs, now=now,
                           wall_now=wall_now, attempts=attempts, updated_ts=updated_ts,
                           cooldown=cfg.resource_retry_cooldown_sec,
                           max_hold=cfg.resource_max_hold_sec)
        except PlaneAPIError:
            # E9: Plane unavailable — the mirror is eventually-consistent (§5.1);
            # this run is retried on the next tick. Loud, never silent.
            _log.warning("tick: Plane error reconciling run %s — retrying next tick",
                         run_id, exc_info=True)

    # (b1) finished-run write-back: a program node whose newest run finished successfully
    # but whose issue is not Done on the board (its launching driver is gone) gets the
    # driver's own Done write. Contained per node; dependents unblock through the
    # scheduler's readiness check. Lazy import: loom.plan.executor pulls in the battery.
    from loom.plan.done_writeback import write_back_finished_nodes

    write_back_finished_nodes(engine, plane, ledger=_events_ledger(wall_now), now=wall_now)

    # (b2) held-program notice — REPORT-ONLY: a paused run whose program carries a
    # durable ProgramHold is named once per (run, hold) via a typed event + its
    # attention entry; never resumes, fails or re-statuses anything.
    report_held_program_paused_runs(engine, now=wall_now)

    # (b3) quiet running-run notice — REPORT-ONLY, default-on (RECONCILER_QUIET_RUN_EVENT; explicit off skips): a
    # `running` run with no recorded activity past RECONCILER_QUIET_RUN_SEC is named once
    # per quiet episode via a typed event; never re-statuses, kills or resumes anything.
    if cfg.reconciler_quiet_run_event:
        report_quiet_running_runs(engine, now=wall_now)

    # (c) stale-resuming re-claim [F6] — a crash between claim and submit self-heals.
    for run_id in resuming_ids:
        reclaim_stale_resuming(
            runner, engine, run_id, now=now, claim_lease_sec=config().claim_lease_sec
        )

    # (e) stale-queued claim [B42] — a run whose creator died at the parallel cap
    # sits QUEUED until a restart's boot_pass. Claim queued rows older than
    # QUEUED_CLAIM_AGE_SEC (wall-clock, against the persisted created_ts) so starved
    # runs recover WITHOUT a restart. The age guard leaves create_run's own in-flight
    # submit alone; a run already resident in the runner is skipped; the rowcount-1 CAS
    # (resume.py idiom, WHERE status==queued) drops a row that left queued under us.
    # Fresh-run argv, never resume — a queued run has no checkpoint [F3]; RunAlreadyLive
    # is the runner-level second defense against a double submit.
    with Session(engine) as session:
        queued = [
            (r.run_id, r.user_id, r.created_ts)
            for r in session.exec(select(Run).where(Run.status == RunStatus.queued)).all()
        ]
    if queued:
        threshold = wall_now() - config().queued_claim_age_sec
        for run_id, user_id, created_ts in queued:
            if created_ts > threshold:
                continue  # younger than the age guard — create_run's own submit owns it
            if runner._runs.get(run_id) is not None:
                continue  # already resident — never re-submit
            with Session(engine) as session:
                res = session.exec(
                    update(Run)
                    .where(Run.run_id == run_id, Run.status == RunStatus.queued)
                    .values(updated_ts=wall_now())
                )
                session.commit()
            if res.rowcount == 1:
                runner.submit(user_id, run_id, GRAPH_RUN_ARGV(run_id))
                _events_ledger(now).append(
                    kind=event_stale_queued_run_claimed, run_id=run_id,
                    detail={"reason": "queued run older than QUEUED_CLAIM_AGE_SEC; creator "
                                      "died at the parallel cap — fresh-claimed without a "
                                      "restart",
                            "user_id": user_id, "created_ts": created_ts},
                )

    # (f) midlife orphan reclaim [B43] — a `running` row whose process was hard-killed
    # (SIGKILL / lost pgid) never writes a disposition, so it sits `running` forever
    # until a restart's boot pass (2026-08-03 crash probe). Each `running` row is
    # identity-probed through the SAME §5.4 machinery boot_pass uses
    # (loom.server.runs.identity_matches) and a dead row is reclaimed through the SAME
    # CAS claim path (claim_running_and_resume) — one probe, one claim path, never a
    # parallel reimplementation. Guards, in order: a row younger than QUEUED_CLAIM_AGE_SEC
    # (wall-clock vs created_ts) is spared so a just-spawned row is never raced; a row
    # that never registered its identity (pgid/proc_start_ts NULL) is not a reclaim
    # candidate; a run this server still tracks as RUNNING is healthy; a live process
    # whose recorded identity still matches is a genuine running orphan — left untouched
    # and NEVER killed here (kill is boot_pass's §5.4-only concern [F7]). Only a probe
    # MISS (dead pgid, or a recycled pgid whose start time diverged) resumes.
    with Session(engine) as session:
        running = [
            (r.run_id, r.user_id, r.pgid, r.proc_start_ts, r.created_ts)
            for r in session.exec(select(Run).where(Run.status == RunStatus.running)).all()
        ]
    if running:
        threshold = wall_now() - config().queued_claim_age_sec
        for run_id, user_id, pgid, proc_start_ts, created_ts in running:
            if created_ts > threshold:
                continue  # younger than the age guard — a just-spawned row is never raced
            if pgid is None or proc_start_ts is None:
                continue  # identity never registered — not a reclaim candidate
            resident = runner._runs.get(run_id)
            if resident is not None and resident.status == RunnerRunStatus.RUNNING:
                continue  # this server still tracks it live — healthy, never reclaim
            if identity_matches(pgid, proc_start_ts,
                                proc_alive=proc_alive, proc_start_time=proc_start_time):
                continue  # live process, identity matches — a running orphan, leave it
            claim_running_and_resume(engine, runner, run_id, user_id, now=now)

    # (g) bounded auto-requeue [B35] — a run that FAILED with a transient or
    # environment class is re-submitted through the SAME b42 CAS path (e),
    # bounded by a persisted per-run attempts ceiling and a fixed cooldown.
    # FAIL-CLOSED: a NULL/unknown failure_class (every pre-B35 failed row, or a
    # write path that missed graph_main's except frame) is treated like
    # work-class and NEVER requeued. resource pauses never reach `failed`, and
    # credential/preflight failures never persist a `failed` row (create_run
    # raises PreflightError before any row), so both are excluded by
    # construction. Cooldown is wall-clock from the failure time (updated_ts,
    # written wall-clock by graph_main via deps.now=time.time) through wall_now.
    with Session(engine) as session:
        failed = [
            (r.run_id, r.user_id, r.failure_class, r.attempts or 0, r.updated_ts or 0.0)
            for r in session.exec(select(Run).where(Run.status == RunStatus.failed)).all()
        ]
    if failed:
        max_attempts = config().requeue_max_attempts
        signature_decline = config().requeue_signature_decline
        requeue_events = _events_ledger(now).read() if signature_decline else []
        # Durable once-only marker: a run already declined (its typed decline event is in
        # events.jsonl) is never re-recorded, re-escalated or requeued — keyed on the event
        # log, never process memory, so it survives a server restart.
        declined_ids = {e.get("run_id") for e in requeue_events
                        if e.get("kind") == event_requeue_declined_repeat_signature}
        for run_id, user_id, failure_class, attempts, failed_ts in failed:
            if failure_class not in _REQUEUE_ELIGIBLE:
                continue  # NULL / work / resource / unknown — fail-closed
            if attempts >= max_attempts:
                if attention_ledger is not None and now_fn is not None:
                    _escalate_at_ceiling(
                        run_id=run_id,
                        plan_slug=_plan_slug_for(run_id) or "unknown",
                        failure_trail=_failure_trail_for(run_id) or "trail-unavailable",
                        now=now_fn(),
                        ledger=attention_ledger,
                    )
                continue  # ceiling reached — escalated to operator
            if requeue_cooling_down(failed_ts, wall_now()):
                continue  # still cooling down since the failure
            if runner._runs.get(run_id) is not None:
                continue  # already resident — never re-submit
            if signature_decline:
                if run_id in declined_ids:
                    continue  # already declined + escalated once — never again, never requeue
                sigs = _run_failure_signatures(requeue_events, run_id)
                if len(sigs) >= 2 and sigs[-1] == sigs[-2]:
                    _events_ledger(now).append(
                        kind=event_requeue_declined_repeat_signature, run_id=run_id,
                        detail={"reason": "auto-requeue declined: this failure's "
                                          "signature matches the run's previous "
                                          "failure signature — a bare retry reproduces it",
                                "signature": sigs[-1].model_dump(),
                                "attempts": attempts},
                    )
                    if attention_ledger is not None and now_fn is not None:
                        _escalate_at_ceiling(
                            run_id=run_id,
                            plan_slug=_plan_slug_for(run_id) or "unknown",
                            failure_trail=("requeue declined, repeated failure signature: "
                                           f"{sigs[-1].failure_class}/{sigs[-1].stage}/"
                                           f"{sigs[-1].classifying_rule}"),
                            now=now_fn(),
                            ledger=attention_ledger,
                        )
                    continue  # repeated signature — decline, do not requeue
            with Session(engine) as session:
                res = session.exec(
                    update(Run)
                    .where(Run.run_id == run_id, Run.status == RunStatus.failed)
                    .values(status=RunStatus.queued, attempts=attempts + 1,
                            updated_ts=wall_now())
                )
                session.commit()
            if res.rowcount == 1:
                runner.submit(user_id, run_id, GRAPH_RUN_ARGV(run_id))

    # (h) terminal resource GC [B34] — reclaim worktrees/leases, archive
    # checkpoint rows, and prune old events for runs terminal past GC_AGE_SEC.
    # Off by default (seam None) so a bare tick stays side-effect-free in tests;
    # the production loop (reconciler_loop) injects the real pass. Contained: a
    # GC failure is logged and never breaks the resume path.
    if gc is not None:
        try:
            gc()
        except Exception:  # noqa: BLE001 — GC must never break the resume path
            _log.exception("gc pass failed")


def boot(engine, runner, *, now: Callable[[], float] | None = None, **kwargs) -> None:
    """GRAPH-SPEC §5.4 boot — delegates to the ONE implementation
    (:func:`loom.server.runs.boot_pass`); no state-flip UPDATE lives here."""
    boot_pass(engine, runner, now=(now or time.monotonic), **kwargs)
