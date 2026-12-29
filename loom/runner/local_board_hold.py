"""Local-board missing-project hold — plan local-board-run-missing-project-hold, SIMULATION E14.

Under BOARD_BACKEND=local, an unfinished run whose checkpoint plane_refs name a
project the local board does not hold is an ENVIRONMENT failure, not a work
failure: every resume path calls `hold_if_local_board_project_missing` first, which
parks the row as resource_paused with a typed pending_gate kind (sticky, never
resumed) and emits exactly one typed event when the hold lands. Under
BOARD_BACKEND=plane the guard returns before any DB or checkpoint read.
"""

import time
from collections.abc import Iterable
from pathlib import Path

from sqlalchemy import update
from sqlmodel import Session

from loom.board_backend import BOARD_BACKEND_LOCAL, local_board_selected
from loom.config import config
from loom.core.events import (
    LOCAL_BOARD_PROJECT_MISSING_HOLD_KIND,
    EventLedger,
    event_run_held_local_board_project_missing,
)
from loom.local_board import LocalBoard
from loom.plane.schemas import PlaneAPIError
from loom.storage import Run, RunStatus

HOLD_REASON = "checkpoint_project_absent_from_local_board"

PATH_REAP_THEN_CLAIM = "reap_then_claim"
PATH_RECLAIM_STALE_RESUMING = "reclaim_stale_resuming"
PATH_CLAIM_RUNNING = "claim_running_and_resume"
PATH_RECONCILER_TICK = "reconciler_tick"
PATH_GRAPH_MAIN_RESUME = "graph_main_resume"

_UNFINISHED = (RunStatus.running, RunStatus.resuming, RunStatus.awaiting_approval,
               RunStatus.quota_paused, RunStatus.resource_paused)


def _default_refs(run_id: str) -> list[tuple[str, str]]:
    # Lazy: loom.core.reconciler imports loom.runner.resume, which imports this module.
    from loom.core.reconciler import _checkpoint_refs
    return list(_checkpoint_refs(run_id))


def _project_exists(board: LocalBoard, project_id: str) -> bool:
    try:
        board.get_project(project_id)
        return True
    except PlaneAPIError as exc:
        if exc.status == 404:
            return False
        raise


def is_local_board_hold(pending_gate) -> bool:
    return (pending_gate or {}).get("kind") == LOCAL_BOARD_PROJECT_MISSING_HOLD_KIND


def hold_if_local_board_project_missing(
    engine,
    run_id: str,
    *,
    path: str,
    refs: Iterable[tuple[str, str]] | None = None,
    ledger: EventLedger | None = None,
) -> bool:
    """True = the run is held (or already was); the caller must not claim or resume it."""
    if not local_board_selected(config().board_backend):
        return False
    with Session(engine) as session:
        run = session.get(Run, run_id)
        if run is None:
            return False
        if is_local_board_hold(run.pending_gate):
            return True  # sticky: already held and evented
        prior_status = run.status.value
        prior_gate = run.pending_gate
    pairs = list(refs) if refs is not None else _default_refs(run_id)
    board = LocalBoard(engine)
    missing = sorted({pid for pid, _ in pairs if not _project_exists(board, pid)})
    if not missing:
        return False
    gate = {
        "kind": LOCAL_BOARD_PROJECT_MISSING_HOLD_KIND,
        "reason": HOLD_REASON,
        "missing_project_ids": missing,
        "prior_status": prior_status,
        "prior_pending_gate": prior_gate,
    }
    with Session(engine) as session:
        res = session.exec(
            update(Run)
            .where(Run.run_id == run_id, Run.status.in_(_UNFINISHED))
            .values(status=RunStatus.resource_paused, pending_gate=gate,
                    updated_ts=time.time())
        )
        session.commit()
    if res.rowcount == 1:
        (ledger or EventLedger(Path(config().graph_checkpoint_path).parent / "events.jsonl")).append(
            kind=event_run_held_local_board_project_missing,
            run_id=run_id,
            detail={
                "reason": HOLD_REASON,
                "board_backend": BOARD_BACKEND_LOCAL,
                "missing_project_ids": missing,
                "prior_status": prior_status,
                "resume_path": path,
                "failure_class": "environment",
            },
        )
    # rowcount 0: the row left the unfinished set under us — the claim still must not proceed.
    return True
