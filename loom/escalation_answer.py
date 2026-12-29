"""escalation-answer-cli — the ONE write-and-resume path for a VP escalation answer.

Both entry points call ``answer_escalation``: ``python -m loom.plan answer-escalation``
(source=cli) and the run page's answer form (source=page). It writes the answer into the
escalation issue's DESCRIPTION — the exact slot ``loom.core.graph._user_gate`` reads —
on the configured board, then resumes through ``loom.server.approval.approve_wait`` (which
records Approved on the board and claims the run exactly once). No second resume path.
Dark behind ESCALATION_ANSWER: off, every call is a typed ``switch_off`` refusal before
any engine, runner or board is touched.
"""

from __future__ import annotations

import enum
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from html import escape
from pathlib import Path

from sqlmodel import Session as DBSession

from loom.config import config
from loom.core.events import event_escalation_answer_refused, event_escalation_answered
from loom.plane.schemas import IssueUpdate, PlaneAPIError
from loom.server.approval import CLAIMABLE, ApprovalOutcome, approve_wait
from loom.storage import Run

ANSWER_PATH = "/runs/{run_id}/escalation-answer"
ESCALATION_GATE_KIND = "escalation"
SOURCE_CLI = "cli"
SOURCE_PAGE = "page"

REFUSE_SWITCH_OFF = "switch_off"
REFUSE_NOT_CONFIGURED = "answer_not_configured"
REFUSE_RUN_NOT_FOUND = "run_not_found"
REFUSE_NOT_OWNER = "not_run_owner"
REFUSE_NOT_ESCALATED = "not_awaiting_escalation"
REFUSE_EMPTY_ANSWER = "empty_answer"
REFUSE_REF_UNRESOLVED = "issue_ref_unresolved"
REFUSE_BOARD_WRITE_FAILED = "board_write_failed"
REFUSE_RESUME_NOT_APPLIED = "resume_not_applied"


class AnswerOutcome(str, enum.Enum):
    ANSWERED = "answered"
    REFUSED = "refused"


@dataclass(frozen=True)
class AnswerResult:
    outcome: AnswerOutcome
    reason: str = ""
    approval: str = ""


def escalation_ref(run_id: str) -> tuple[str, str] | None:
    """(project_id, issue_id) of the run's escalation issue, read from ``escalation_ref``
    in the SqliteSaver checkpoint (thread_id == run_id). None when the checkpoint, the
    thread or either id is absent; the caller types that None as a refusal."""
    from langgraph.checkpoint.sqlite import SqliteSaver

    path = Path(config().graph_checkpoint_path)
    if not path.exists():
        return None
    conn = sqlite3.connect(str(path), check_same_thread=False)
    try:
        tup = SqliteSaver(conn).get_tuple({"configurable": {"thread_id": run_id}})
    finally:
        conn.close()
    if tup is None:
        return None
    ref = (tup.checkpoint.get("channel_values") or {}).get("escalation_ref") or {}
    project_id, issue_id = ref.get("project_id") or "", ref.get("issue_id") or ""
    if not project_id or not issue_id:
        return None
    return project_id, issue_id


def answer_escalation(engine, runner, board, run_id: str, *, actor: str, answer: str,
                      source: str, now, ledger,
                      ref_for: Callable[[str], tuple[str, str] | None] = escalation_ref,
                      ) -> AnswerResult:
    """Write ``answer`` to the run's escalation issue and resume it via approve_wait.
    Every refusal emits ONE typed escalation_answer_refused and returns before any board
    write or resume; success emits ONE escalation_answered."""

    def _refuse(reason: str, **detail) -> AnswerResult:
        ledger.append(kind=event_escalation_answer_refused, run_id=run_id,
                      detail={"reason": reason, "actor": actor, "source": source, **detail})
        return AnswerResult(AnswerOutcome.REFUSED, reason=reason)

    if not config().escalation_answer:
        return _refuse(REFUSE_SWITCH_OFF)
    if engine is None or runner is None or board is None:
        return _refuse(REFUSE_NOT_CONFIGURED)
    with DBSession(engine) as db:
        run = db.get(Run, run_id)
    if run is None:
        return _refuse(REFUSE_RUN_NOT_FOUND)
    if run.user_id != actor:
        return _refuse(REFUSE_NOT_OWNER)
    gate = run.pending_gate or {}
    issue_id = gate.get("issue_id") or ""
    if (run.status not in CLAIMABLE or gate.get("kind") != ESCALATION_GATE_KIND
            or not issue_id):
        return _refuse(REFUSE_NOT_ESCALATED, run_status=run.status.value)
    text = answer.strip()
    if not text:
        return _refuse(REFUSE_EMPTY_ANSWER, issue_id=issue_id)
    ref = ref_for(run_id)
    if ref is None or ref[1] != issue_id:
        return _refuse(REFUSE_REF_UNRESOLVED, issue_id=issue_id)
    try:
        board.update_issue(ref[0], issue_id, IssueUpdate(
            description_html=f"<p>{escape(text, quote=False)}</p>"))
    except PlaneAPIError as exc:
        return _refuse(REFUSE_BOARD_WRITE_FAILED, issue_id=issue_id, error=str(exc)[:500])
    approval = approve_wait(engine, runner, issue_id, now=now, run_id=run_id, board=board,
                            board_refs=[(ref[0], issue_id)])
    if approval in (ApprovalOutcome.REFUSED, ApprovalOutcome.NO_WAITING_RUN):
        return _refuse(REFUSE_RESUME_NOT_APPLIED, issue_id=issue_id, approval=approval.value)
    ledger.append(kind=event_escalation_answered, run_id=run_id,
                  detail={"issue_id": issue_id, "actor": actor, "source": source,
                          "approval": approval.value})
    return AnswerResult(AnswerOutcome.ANSWERED, approval=approval.value)
