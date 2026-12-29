"""Local-board program missing-nodes hold — program-level twin of
loom.runner.local_board_hold, SIMULATION E14.

Under BOARD_BACKEND=local (and the dark LOCAL_BOARD_PROGRAM_NODES_HOLD knob), a
program whose persisted issue ids (issue_advances) are not all on the local board
is an ENVIRONMENT failure, not a work failure: tick/execute admission calls
`hold_if_program_nodes_missing` first, which lands a durable ProgramHold with the
exact reason HOLD_REASON and emits exactly one typed event when the hold lands.
Resume/release of that hold is refused (read-only, typed event) while the nodes
stay absent. Knob off or BOARD_BACKEND=plane: both guards return before any DB read.
"""

from sqlmodel import Session

from loom.board_backend import BOARD_BACKEND_LOCAL, local_board_selected
from loom.config import config
from loom.core.events import (
    EventLedger,
    event_program_held_local_board_nodes_missing,
    event_program_resume_refused_local_board_nodes_missing,
)
from loom.local_board import LocalBoard
from loom.plan.edges import get_hold, list_program_issue_ids, set_hold
from loom.plane.schemas import PlaneAPIError

HOLD_REASON = "local_board_program_nodes_missing"

PATH_TICK = "tick"
PATH_EXECUTE = "execute"
PATH_IDLE_ADVANCE = "idle_advance"

OP_RESUME = "resume"
OP_RELEASE = "release"


def _active() -> bool:
    return config().local_board_program_nodes_hold and local_board_selected(
        config().board_backend)


def _node_exists(board: LocalBoard, program_id: str, issue_id: str) -> bool:
    try:
        board.get_issue(program_id, issue_id)
    except PlaneAPIError as exc:
        if exc.status == 404:
            return False
        raise
    return True


def missing_program_nodes(engine, program_id: str) -> list[str]:
    """Persisted issue ids of the program absent from the local board (sorted input,
    so deterministic output)."""
    with Session(engine) as session:
        expected = list_program_issue_ids(session, program_id)
    board = LocalBoard(engine)
    return [i for i in expected if not _node_exists(board, program_id, i)]


def hold_if_program_nodes_missing(
    engine, program_id: str, *, path: str, ledger: EventLedger,
) -> bool:
    """True = the missing-nodes hold landed now; the caller's existing get_hold check
    refuses admission."""
    if not _active():
        return False
    with Session(engine) as session:
        # An existing hold of ANY reason is never overwritten.
        if get_hold(session, program_id) is not None:
            return False
    missing = missing_program_nodes(engine, program_id)
    if not missing:
        return False
    with Session(engine) as session:
        set_hold(session, program_id=program_id, reason=HOLD_REASON)
    ledger.append(
        kind=event_program_held_local_board_nodes_missing,
        run_id=program_id,
        plan_slug=program_id,
        detail={
            "program_id": program_id,
            "reason": HOLD_REASON,
            "board_backend": BOARD_BACKEND_LOCAL,
            "missing_issue_ids": missing,
            "admission_path": path,
            "failure_class": "environment",
        },
    )
    return True


def refuse_resume_if_nodes_missing(
    engine, program_id: str, *, op: str, ledger: EventLedger,
) -> list[str]:
    """Non-empty = refused; the caller must NOT touch the hold row. Read-only."""
    if not _active():
        return []
    with Session(engine) as session:
        hold = get_hold(session, program_id)
        ours = hold is not None and hold.reason == HOLD_REASON
    if not ours:
        return []
    missing = missing_program_nodes(engine, program_id)
    if missing:
        ledger.append(
            kind=event_program_resume_refused_local_board_nodes_missing,
            run_id=program_id,
            plan_slug=program_id,
            detail={
                "program_id": program_id,
                "reason": HOLD_REASON,
                "op": op,
                "missing_issue_ids": missing,
                "failure_class": "environment",
            },
        )
    return missing
