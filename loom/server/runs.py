"""Run admission API + §5.4 boot reconciliation (GRAPH-SPEC §1, §5.4, §5.5).

The server enqueues fresh runs (DB row first, honest QUEUED with pgid NULL —
the graph child records its own pgid/proc_start_ts at actual spawn), cancels
with the §5.5 ordering (runner → DB-authoritative cancelled → workspace
teardown → best-effort Plane mirror), and reconciles the DB against reality at
boot when the runner's in-memory state has been rebuilt empty.
"""

from __future__ import annotations

import logging
import os
import signal
import sys
from collections.abc import Callable, Iterable
from pathlib import Path

from sqlalchemy import update
from sqlmodel import Session, select

from loom.board_backend import BOARD_BACKEND_LOCAL
from loom.config import config
from loom.core.events import EventLedger, event_plane_preflight_skipped
from loom.core.network_gate import check_network_reachable
from loom.core.preflight import (
    PLANE_PREFLIGHT_RUN_CREDENTIALS,
    PreflightError,
    check_run_credentials,
)
from loom.core.ship import validate_repo_url
from loom.plan.contracts import RunBrief
from loom.plane.mapping import transition_allowed
from loom.plane.schemas import IssueUpdate, PlaneAPIError
from loom.runner import Runner
from loom.runner.local_board_hold import PATH_CLAIM_RUNNING, hold_if_local_board_project_missing
from loom.runner.resume import GRAPH_RESUME_ARGV, reclaim_stale_resuming
from loom.storage import Run, RunStatus
from loom.workspace.worktrees import load_leases, remove_workspace

_log = logging.getLogger("loom.server.runs")


def GRAPH_RUN_ARGV(run_id: str) -> list:
    """GRAPH-SPEC §1 fresh-run argv — mirrors resume.py's GRAPH_RESUME_ARGV."""
    return [sys.executable, "-m", "loom.core.graph_main", "--run", run_id]


def create_run(
    engine,
    runner: Runner,
    *,
    user_id: str,
    repo_url: str,
    need: str,
    now: Callable[[], float],
    opener: Callable[..., object] | None = None,
    program_id: str | None = None,
    plane_issue_id: str | None = None,
    brief: RunBrief | None = None,
) -> str:
    """GRAPH-SPEC §1: validate, persist QUEUED, submit the fresh-run argv.

    pgid/proc_start_ts are NEVER set here — the graph child records them at
    actual spawn (§1, §5.4), so admission stays honest."""
    url = validate_repo_url(repo_url)  # raises ShipError before any DB write
    check_network_reachable(url, opener=opener)  # b38: probe repo host BEFORE creds/DB — offline -> NetworkUnavailable (resource)
    preflight = check_run_credentials(engine, user_id, url)
    if not preflight.ok:  # b10: fail fast BEFORE any DB row or agent spawn — zero tokens
        raise PreflightError(preflight)
    with Session(engine) as session:
        run = Run(
            user_id=user_id,
            need=need,
            repo_url=url,
            status=RunStatus.queued,
            program_id=program_id,
            plane_issue_id=plane_issue_id,
            brief=brief.model_dump() if brief is not None else None,
            created_ts=now(),
            updated_ts=now(),
        )
        session.add(run)
        session.commit()
        session.refresh(run)
        run_id = run.run_id
    if preflight.plane_check_skipped:  # local-board-backend-wired: typed skip, never silent
        EventLedger(Path(config().graph_checkpoint_path).parent / "events.jsonl").append(
            kind=event_plane_preflight_skipped, run_id=run_id,
            detail={"preflight": PLANE_PREFLIGHT_RUN_CREDENTIALS,
                    "reason": preflight.plane_check_skipped,
                    "board_backend": BOARD_BACKEND_LOCAL})
    runner.submit(user_id, run_id, GRAPH_RUN_ARGV(run_id))
    return run_id


def cancel_run(
    engine,
    runner: Runner,
    *,
    run_id: str,
    now: Callable[[], float],
    home: Path | None = None,
    plane=None,
    issue_refs: Iterable[tuple[str, str]] = (),
    sleep=None,
    monotonic=None,
) -> None:
    """GRAPH-SPEC §5.5 cancel ordering: runner → DB cancelled (authoritative,
    §5.1) → server-side workspace teardown → best-effort Plane mirror."""
    if run_id in runner._runs:  # not resident after a restart — skip, DB still wins
        runner.cancel(run_id)

    with Session(engine) as session:
        run = session.get(Run, run_id)
        run.status = RunStatus.cancelled
        run.updated_ts = now()
        session.add(run)
        session.commit()

    if home is not None:
        for lease in load_leases(home):
            if lease.run_id == run_id and lease.state == "leased":
                remove_workspace(lease, home=home, force=True, sleep=sleep, monotonic=monotonic)

    try:
        for project_id, issue_id in issue_refs:
            issue = plane.get_issue(project_id, issue_id)
            names = {s.id: s.name for s in plane.list_states(project_id).results}
            current = names.get(issue.state)
            if current == "Shipped":
                _log.info("cancel %s: issue %s is Shipped — skipping", run_id, issue_id)
                continue
            if current is None or not transition_allowed(current, "Blocked"):
                _log.info("cancel %s: issue %s in %r — no legal Blocked edge, skipping",
                          run_id, issue_id, current)
                continue
            blocked_id = next(sid for sid, n in names.items() if n == "Blocked")
            plane.update_issue(project_id, issue_id, IssueUpdate(state=blocked_id))
            plane.create_comment(project_id, issue_id, "<p>cancelled</p>")
    except PlaneAPIError:  # best-effort mirror — a Plane failure never fails the cancel
        _log.info("cancel %s: Plane mirror failed (best-effort, ignored)", run_id, exc_info=True)


def _default_proc_alive(pgid: int) -> bool:
    try:
        os.kill(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # alive, just not ours


def identity_matches(
    pgid: int | None,
    proc_start_ts: float | None,
    *,
    proc_alive: Callable[[int], bool] | None = None,
    proc_start_time: Callable[[int], float | None] | None = None,
    start_time_tolerance_sec: float = 1.0,
) -> bool:
    """§5.4 identity probe — the ONE probe both boot_pass and the reconciler
    midlife pass (B43) share. True iff ``pgid`` is alive AND its start time
    matches the recorded ``proc_start_ts`` within tolerance; a gone process or a
    recycled pgid whose start time diverged is False (treated dead). Defaults
    mirror boot_pass: real os.kill liveness (``_default_proc_alive``) and a
    start-time seam that knows nothing unless a real one is injected [F7]."""
    proc_alive = proc_alive or _default_proc_alive
    proc_start_time = proc_start_time or (lambda _pgid: None)
    if pgid is None or not proc_alive(pgid):
        return False
    st = proc_start_time(pgid)
    return (
        st is not None
        and proc_start_ts is not None
        and abs(st - proc_start_ts) <= start_time_tolerance_sec
    )


def claim_running_and_resume(
    engine, runner: Runner, run_id: str, user_id: str, *, now: Callable[[], float]
) -> bool:
    """CAS-reclaim a ``running`` row (§5.4 shape) — the ONE claim path shared by
    boot_pass and the reconciler midlife pass (B43). A single-UPDATE rowcount-1
    (WHERE status==running) is the CAS; the winner submits the resume argv (a
    running row HAS a checkpoint — resume, never fresh). Returns True on win."""
    if hold_if_local_board_project_missing(engine, run_id, path=PATH_CLAIM_RUNNING):
        return False
    with Session(engine) as session:
        res = session.exec(
            update(Run)
            .where(Run.run_id == run_id, Run.status == RunStatus.running)
            .values(status=RunStatus.resuming, resuming_ts=now())
        )
        session.commit()
    if res.rowcount == 1:
        runner.submit(user_id, run_id, GRAPH_RESUME_ARGV(run_id))
        return True
    return False


def boot_pass(
    engine,
    runner: Runner,
    *,
    now: Callable[[], float],
    proc_alive: Callable[[int], bool] | None = None,
    proc_start_time: Callable[[int], float | None] | None = None,
    claim_lease_sec: int | None = None,
    start_time_tolerance_sec: float = 1.0,
    term_grace_sec: float = 10.0,
    poll_sec: float = 0.5,
) -> None:
    """GRAPH-SPEC §5.4 boot reconciliation (runner in-memory state is empty).

    The default proc_start_time knows nothing (None), so identity NEVER
    matches and a running row is treated as dead — the safe direction of
    §5.4 [F7]: never kill a recycled pgid."""
    proc_alive = proc_alive or _default_proc_alive
    proc_start_time = proc_start_time or (lambda _pgid: None)
    if claim_lease_sec is None:
        claim_lease_sec = config().claim_lease_sec

    with Session(engine) as session:
        rows = [
            (r.run_id, r.user_id, r.status, r.pgid, r.proc_start_ts)
            for r in session.exec(
                select(Run).where(
                    Run.status.in_((RunStatus.queued, RunStatus.running, RunStatus.resuming))
                )
            ).all()
        ]

    for run_id, user_id, status, pgid, proc_start_ts in rows:
        if status == RunStatus.queued:
            # No checkpoint exists yet → fresh submit, never resume [F3].
            runner.submit(user_id, run_id, GRAPH_RUN_ARGV(run_id))
        elif status == RunStatus.running:
            matched = identity_matches(
                pgid, proc_start_ts, proc_alive=proc_alive,
                proc_start_time=proc_start_time,
                start_time_tolerance_sec=start_time_tolerance_sec,
            )
            if matched:  # confirmed orphan of a previous server life: kill it
                runner.killpg(pgid, signal.SIGTERM)
                deadline = runner.monotonic() + term_grace_sec
                while proc_alive(pgid) and runner.monotonic() < deadline:
                    runner.sleep(poll_sec)
                if proc_alive(pgid):
                    runner.killpg(pgid, signal.SIGKILL)
            # Boot-claim then resume — the shared §5.4 claim path (B43).
            claim_running_and_resume(engine, runner, run_id, user_id, now=now)
        elif status == RunStatus.resuming:
            reclaim_stale_resuming(
                runner, engine, run_id, now=now, claim_lease_sec=claim_lease_sec
            )
