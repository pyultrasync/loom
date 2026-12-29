"""shared-approval-step — the ONE record-approval-and-resume step.

Both approval entry points call ``approve_wait``: the Plane webhook (Plane IS the board
and already says Approved, so no board write) and the run page's approve route
(the run's owner approves;Approved is recorded on the configured board first).
Exactly-once is reap_then_claim's status CAS (UPDATE ... WHERE status IN claimable,
rowcount == 1) — no second store. A second approval of the same wait (incl. Plane
echoing loom's own Approved write) finds the run in flight or loses the claim and
emits a typed ``run_approval_already_applied``; it never resumes twice.
The run page's reject route ends a waiting run through ``loom.owner_cancel`` instead.
"""

from __future__ import annotations

import enum
from collections.abc import Callable, Sequence
from pathlib import Path
from urllib.parse import parse_qs

from fastapi import Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlmodel import Session as DBSession
from sqlmodel import select

from loom import owner_cancel as _owner_cancel
from loom.config import config
from loom.core.events import (
    MERGE_POLICY_HOLD_KIND,
    EventLedger,
    event_merge_policy_approval_recorded,
    event_run_approval_already_applied,
    event_run_approval_board_recorded,
    event_run_approval_refused,
    event_run_owner_cancel_refused,
)
from loom.plane.mapping import APPROVAL_STATE, transition_allowed
from loom.plane.schemas import IssueUpdate, PlaneAPIError
from loom.runner.resume import ResumeOutcome, reap_then_claim
from loom.server.sessions import SESSION_COOKIE, resolve_session
from loom.storage import Run, RunStatus

APPROVAL_PATH = "/api/runs/{run_id}/approve"
REJECT_PATH = "/api/runs/{run_id}/reject"
SHIP_GATE_KIND = "ship_gate"
APPROVABLE_KINDS = frozenset({SHIP_GATE_KIND, MERGE_POLICY_HOLD_KIND})

CLAIMABLE = (RunStatus.awaiting_approval, RunStatus.quota_paused, RunStatus.resource_paused)
IN_FLIGHT = (RunStatus.resuming, RunStatus.running)

REFUSE_NOT_OWNER = "not_run_owner"
REFUSE_RUN_NOT_FOUND = "run_not_found"
REFUSE_NOT_WAITING = "not_awaiting_approval"
REFUSE_REF_UNRESOLVED = "issue_ref_unresolved"
REFUSE_ILLEGAL_TRANSITION = "approval_transition_illegal"
REFUSE_APPROVED_STATE_ABSENT = "approval_state_absent"
REFUSE_BOARD_WRITE_FAILED = "board_write_failed"
REFUSE_ALREADY_APPROVED = "approval_already_recorded"
ALREADY_RUN_IN_FLIGHT = "run_in_flight"
ALREADY_CLAIM_LOST = "claim_lost"


class ApprovalOutcome(str, enum.Enum):
    CLAIMED = "claimed"
    DEFERRED = "deferred"
    CLAIM_LOST = "claim_lost"
    ALREADY_APPROVED = "already_approved"
    NO_WAITING_RUN = "no_waiting_run"
    REFUSED = "refused"


# The webhook's pre-refactor "resumed" set: a claimable match existed, whatever the claim result.
RESUMED_OUTCOMES = frozenset({
    ApprovalOutcome.CLAIMED, ApprovalOutcome.DEFERRED, ApprovalOutcome.CLAIM_LOST,
})


def _ledger(now) -> EventLedger:
    # Built lazily, only when appending: a request that never appends never touches the dir.
    return EventLedger(Path(config().graph_checkpoint_path).parent / "events.jsonl", now=now)


def _names_issue(run: Run, issue_id: str) -> bool:
    pg = run.pending_gate or {}
    ps = run.pause_state or {}
    return (
        pg.get("issue_id") == issue_id
        or issue_id in (pg.get("issue_ids") or [])
        or issue_id in ps
    )


def _run_naming(engine, issue_id: str, statuses, run_id: str | None = None) -> Run | None:
    query = select(Run).where(Run.status.in_(statuses))
    if run_id is not None:
        query = query.where(Run.run_id == run_id)
    with DBSession(engine) as db:
        runs = db.exec(query).all()
    return next((run for run in runs if _names_issue(run, issue_id)), None)


def _refuse(now, run_id: str, reason: str, **detail) -> None:
    _ledger(now).append(kind=event_run_approval_refused, run_id=run_id,
                        detail={"reason": reason, **detail})


def _already(now, run: Run, issue_id: str, reason: str) -> None:
    _ledger(now).append(
        kind=event_run_approval_already_applied, run_id=run.run_id,
        detail={"issue_id": issue_id, "reason": reason, "run_status": run.status.value})


def _legal(current: str | None) -> bool:
    if current is None:
        return False
    try:
        return transition_allowed(current, APPROVAL_STATE)
    except ValueError:  # a state outside the gate workflow is never approvable
        return False


def _record_on_board(board, board_refs: Sequence[tuple[str, str]], run_id: str, now) -> bool:
    """Record Approved on every ref, fully prechecked before the first write."""
    try:
        queued: list[tuple[str, str, str]] = []
        for project_id, iid in board_refs:
            names = {s.id: s.name for s in board.list_states(project_id).results}
            current = names.get(board.get_issue(project_id, iid).state)
            if current == APPROVAL_STATE:
                continue
            approved_id = next((sid for sid, n in names.items() if n == APPROVAL_STATE), None)
            if approved_id is None:
                _refuse(now, run_id, REFUSE_APPROVED_STATE_ABSENT, issue_id=iid)
                return False
            if not _legal(current):
                _refuse(now, run_id, REFUSE_ILLEGAL_TRANSITION, issue_id=iid,
                        current_state=current)
                return False
            queued.append((project_id, iid, approved_id))
        for project_id, iid, approved_id in queued:
            board.update_issue(project_id, iid, IssueUpdate(state=approved_id))
    except PlaneAPIError as exc:
        _refuse(now, run_id, REFUSE_BOARD_WRITE_FAILED, error=str(exc)[:500])
        return False
    _ledger(now).append(kind=event_run_approval_board_recorded, run_id=run_id,
                        detail={"issue_ids": [iid for _, iid in board_refs]})
    return True


def approve_wait(engine, runner, issue_id: str, *, now, run_id: str | None = None,
                 board=None, board_refs: Sequence[tuple[str, str]] = (),
                 shown_commits: dict[str, str] | None = None) -> ApprovalOutcome:
    """Record one approval of the wait naming ``issue_id`` and resume it exactly once.

    ``shown_commits`` maps issue id to the commit the run's owner was shown, and is kept
    in ``pending_gate`` ("" at a merge-policy hold when the approval named none).
    """
    run = _run_naming(engine, issue_id, CLAIMABLE, run_id)
    if run is None:
        prior = _run_naming(engine, issue_id, IN_FLIGHT, run_id)
        if prior is not None:
            _already(now, prior, issue_id, ALREADY_RUN_IN_FLIGHT)
            return ApprovalOutcome.ALREADY_APPROVED
        return ApprovalOutcome.NO_WAITING_RUN

    if (board is not None and board_refs
            and not _record_on_board(board, board_refs, run.run_id, now)):
        return ApprovalOutcome.REFUSED

    # deterministic-merge-policy-hold-resume (b): record the explicit Approved
    # transition as the SOLE typed resume signal for a merge-policy hold (never
    # mirror-inferred), then resume. At the ship gate, keep the commits the owner was shown.
    kind = (run.pending_gate or {}).get("kind")
    recorded: dict[str, object] = {}
    if kind == MERGE_POLICY_HOLD_KIND:
        recorded = {"approval_recorded": True, "owner_approved_commits": {
            i: (shown_commits or {}).get(i, "") for i in _waiting_issue_ids(run)}}
    elif kind == SHIP_GATE_KIND and shown_commits:
        recorded = {"owner_approved_commits": shown_commits}
    if recorded:
        with DBSession(engine) as db:
            row = db.get(Run, run.run_id)
            row.pending_gate = {**(row.pending_gate or {}), **recorded}
            db.add(row)
            db.commit()
    if kind == MERGE_POLICY_HOLD_KIND:
        _ledger(now).append(
            kind=event_merge_policy_approval_recorded,
            run_id=run.run_id, detail={"issue_id": issue_id})

    res = reap_then_claim(runner, engine, run.run_id, now=now)
    if res is ResumeOutcome.CLAIMED:
        return ApprovalOutcome.CLAIMED
    if res is ResumeOutcome.DEFERRED:
        return ApprovalOutcome.DEFERRED
    _already(now, run, issue_id, ALREADY_CLAIM_LOST)
    return ApprovalOutcome.CLAIM_LOST


def _default_refs(run_id: str) -> list[tuple[str, str]]:
    # Lazy: loom.core.reconciler imports loom.runner.resume (local_board_hold pattern).
    from loom.core.reconciler import _checkpoint_refs
    return list(_checkpoint_refs(run_id))


def _waiting_issue_ids(run: Run) -> list[str]:
    gate = run.pending_gate or {}
    kind = gate.get("kind")
    if kind == SHIP_GATE_KIND:
        return list(gate.get("issue_ids") or ([gate["issue_id"]] if gate.get("issue_id") else []))
    if kind == MERGE_POLICY_HOLD_KIND:
        return sorted(run.pause_state or {})
    return []


def register_run_approval(app, *, engine, runner, board, now,
                          refs_for: Callable[[str], list[tuple[str, str]]] | None = None,
                          home: Path | None = None) -> None:
    """Register POST /api/runs/{run_id}/approve and /reject. ``home`` is the leases root
    a rejected run's workspaces are removed from."""
    refs = refs_for or _default_refs

    @app.post(APPROVAL_PATH)
    async def approve_run_ep(run_id: str, request: Request):
        user = resolve_session(engine, request.cookies.get(SESSION_COOKIE), now=now)
        if user is None:
            return JSONResponse({"error": "unauthenticated"}, status_code=401)
        if runner is None or board is None:
            return JSONResponse({"error": "approval not configured"}, status_code=503)
        with DBSession(engine) as db:
            run = db.get(Run, run_id)
        if run is None:
            _refuse(now, run_id, REFUSE_RUN_NOT_FOUND, user_id=user.id)
            return JSONResponse({"error": "not found"}, status_code=404)
        if run.user_id != user.id:  # same body as unknown: no cross-tenant existence leak
            _refuse(now, run_id, REFUSE_NOT_OWNER, user_id=user.id)
            return JSONResponse({"error": "not found"}, status_code=404)
        form = parse_qs((await request.body()).decode("utf-8", "replace"))

        issue_ids = _waiting_issue_ids(run)
        if not issue_ids:
            _refuse(now, run_id, REFUSE_NOT_WAITING, user_id=user.id)
            return JSONResponse({"error": "refused", "reason": REFUSE_NOT_WAITING},
                                status_code=409)
        by_issue = {iid: pid for pid, iid in refs(run_id)}
        missing = [i for i in issue_ids if i not in by_issue]
        if missing:
            _refuse(now, run_id, REFUSE_REF_UNRESOLVED, user_id=user.id, missing=missing)
            return JSONResponse({"error": "refused", "reason": REFUSE_REF_UNRESOLVED},
                                status_code=409)

        outcome = approve_wait(engine, runner, issue_ids[0], now=now, run_id=run_id,
                               board=board, board_refs=[(by_issue[i], i) for i in issue_ids],
                               shown_commits={i: form[i][0] for i in issue_ids if i in form})
        if outcome is ApprovalOutcome.NO_WAITING_RUN:
            _refuse(now, run_id, REFUSE_NOT_WAITING, user_id=user.id,
                    run_status=run.status.value)
        if outcome in (ApprovalOutcome.REFUSED, ApprovalOutcome.NO_WAITING_RUN):
            return JSONResponse({"error": "refused", "status": outcome.value}, status_code=409)
        if "from_run_page" in form:  # the run page's Approve button; other callers read the status
            return RedirectResponse(f"/runs/{run_id}", status_code=303)
        return JSONResponse({"status": outcome.value})

    @app.post(REJECT_PATH)
    async def reject_run_ep(run_id: str, request: Request):
        user = resolve_session(engine, request.cookies.get(SESSION_COOKIE), now=now)
        if user is None:
            return JSONResponse({"error": "unauthenticated"}, status_code=401)
        if runner is None:
            return JSONResponse({"error": "rejection not configured"}, status_code=503)
        # The only await: none may sit between reading the run and owner_cancel's claim.
        form = parse_qs((await request.body()).decode("utf-8", "replace"))

        with DBSession(engine) as db:
            run = db.get(Run, run_id)
        if run is not None and run.user_id == user.id:  # owner_cancel refuses the other cases
            gate = run.pending_gate or {}
            refusal = None
            if run.status not in CLAIMABLE or not _waiting_issue_ids(run):
                refusal = REFUSE_NOT_WAITING
            elif gate.get("owner_approved_commits") or gate.get("approval_recorded"):
                refusal = REFUSE_ALREADY_APPROVED
            if refusal is not None:
                _ledger(now).append(kind=event_run_owner_cancel_refused, run_id=run_id, detail={
                    "reason": refusal, "actor": user.id, "source": _owner_cancel.SOURCE_PAGE,
                    "observed_status": run.status.value,
                })
                return JSONResponse({"error": "refused", "reason": refusal}, status_code=409)

        runner.reap()  # an exited child is not killed
        result = _owner_cancel.owner_cancel(
            engine, run_id, actor=user.id, source=_owner_cancel.SOURCE_PAGE, now=now,
            ledger=_ledger(now), home=home, runner=runner,
            owner_reason=(form.get("reason") or [""])[0])
        if result.outcome is _owner_cancel.CancelOutcome.CANCELLED:
            return RedirectResponse(f"/runs/{run_id}", status_code=303)
        if result.reason in (_owner_cancel.REFUSE_RUN_NOT_FOUND, _owner_cancel.REFUSE_NOT_OWNER):
            return JSONResponse({"error": "not found"}, status_code=404)
        return JSONResponse({"error": "refused", "reason": result.reason}, status_code=409)
