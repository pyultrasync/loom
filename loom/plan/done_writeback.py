"""Reconciler write-back of a finished run's Done to the board.

The driver that launched a run writes Done only while its process is alive
(execute_bindings.runner_launch polls in-process). When it is gone, the run still
finishes durably in the ``runs`` table; this pass copies that finish to the board. It
shares the driver's rule for finished (execute_bindings._TERMINAL_SUCCESS) and the
driver's write (executor.write_back_node_done). It launches, resumes and comments nothing.
"""
from __future__ import annotations

import logging
import time
from collections.abc import Callable

from sqlmodel import Session, select

from loom.core.events import (
    EventLedger,
    event_program_node_done_writeback_failed,
    event_program_node_done_written_back,
)
from loom.plan.edges import (
    DONE_WRITEBACK_ALREADY_DONE,
    DONE_WRITEBACK_FAILED,
    confirmed_board_done_run_ids,
    record_done_writeback,
)
from loom.plan.execute_bindings import _TERMINAL_SUCCESS
from loom.plan.executor import _run_delivery_ref, _stamp_node, write_back_node_done
from loom.plan.projection import _DONE_GROUP
from loom.storage import Run, RunStatus

_log = logging.getLogger("loom.plan.done_writeback")


def _unconfirmed_finished_runs(engine) -> list[tuple[str, str, str]]:
    """(run_id, program_id, issue_id) of each program node whose NEWEST run (created_ts,
    then run_id) finished successfully and is not yet confirmed Done on the board. An
    older success under a newer run of any status is never returned."""
    with Session(engine) as session:
        rows = session.exec(
            select(Run.run_id, Run.program_id, Run.plane_issue_id, Run.status)
            .where(Run.program_id.is_not(None), Run.plane_issue_id.is_not(None))
            .order_by(Run.created_ts, Run.run_id)
        ).all()
        newest = {(pid, iid): (rid, status) for rid, pid, iid, status in rows if pid and iid}
        finished = [(rid, pid, iid) for (pid, iid), (rid, status) in newest.items()
                    if status in _TERMINAL_SUCCESS]
        if not finished:
            return []
        confirmed = confirmed_board_done_run_ids(session)
    return [f for f in finished if f[0] not in confirmed]


def write_back_finished_nodes(engine, plane, *, ledger: EventLedger,
                              now: Callable[[], float] = time.time) -> list[str]:
    """One pass. Returns the run_ids whose Done was written to the board. Each node is
    contained: an error is recorded, reported once per error type and retried next tick,
    and the other nodes still run. The board project id IS the program_id (persist.py)."""
    written: list[str] = []
    groups: dict[str, dict[str, str]] = {}  # program_id -> state id -> group, this pass only
    for run_id, program_id, issue_id in _unconfirmed_finished_runs(engine):
        detail = {"program_id": program_id, "issue_id": issue_id, "run_id": run_id}
        try:
            if program_id not in groups:
                groups[program_id] = {
                    s.id: s.group for s in plane.list_states(program_id).results}
            issue = plane.get_issue(program_id, issue_id)
            if groups[program_id].get(issue.state) == _DONE_GROUP:
                # Already completed: no board write. The mirror is still stamped, because a
                # driver can die between its board write and its stamp.
                _stamp_node(engine, program_id, issue_id, issue.name, RunStatus.done,
                            pr_url=_run_delivery_ref(engine, run_id))
                with Session(engine) as session:
                    record_done_writeback(
                        session, run_id=run_id, program_id=program_id, issue_id=issue_id,
                        outcome=DONE_WRITEBACK_ALREADY_DONE, now=now)
                continue
            write_back_node_done(engine, plane, program_id, program_id, issue_id,
                                 issue.name, run_id)
        except Exception as exc:  # noqa: BLE001 -- one node must not stop the tick; typed below
            with Session(engine) as session:
                changed = record_done_writeback(
                    session, run_id=run_id, program_id=program_id, issue_id=issue_id,
                    outcome=DONE_WRITEBACK_FAILED, reason=type(exc).__name__, now=now)
            if changed:
                _log.warning("done write-back failed for run %s; retrying each tick",
                             run_id, exc_info=True)
                ledger.append(
                    kind=event_program_node_done_writeback_failed, run_id=run_id,
                    plan_slug=program_id,
                    detail={**detail, "reason": f"{type(exc).__name__}: {exc}"[:500]})
            continue
        written.append(run_id)
        ledger.append(
            kind=event_program_node_done_written_back, run_id=run_id, plan_slug=program_id,
            detail={**detail, "reason": "run finished successfully but its issue was not "
                                        "Done on the board"})
    return written
