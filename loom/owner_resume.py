"""owner-resume-blocked-run-cli — the ONE owner-resume entry point.

The run's owner resumes a run paused on a Blocked issue. Both surfaces call
``owner_resume``: ``python -m loom.plan resume-blocked`` (source=cli) is the first, the
run page (sibling plan owner-resume-blocked-run-page, source=page) the second. The resume
itself is ``loom.core.graph._resume_issue``, called unchanged — no second transition path.
Dark behind OWNER_RESUME_BLOCKED: off, every call is a ``switch_off`` refusal with no
ledger, board or engine touch (byte-identical).
"""

from __future__ import annotations

import enum
from collections.abc import Callable
from dataclasses import dataclass

from sqlmodel import Session as DBSession

from loom.config import config
from loom.core.events import event_run_owner_resume_refused, event_run_owner_resumed
from loom.plane.schemas import PlaneAPIError
from loom.storage import Run

SOURCE_CLI = "cli"
SOURCE_PAGE = "page"

REFUSE_SWITCH_OFF = "switch_off"
REFUSE_NOT_CONFIGURED = "resume_not_configured"
REFUSE_RUN_NOT_FOUND = "run_not_found"
REFUSE_NOT_OWNER = "not_run_owner"
REFUSE_NOT_PAUSED = "not_paused_on_issue"
REFUSE_REF_UNRESOLVED = "issue_ref_unresolved"
REFUSE_NOT_BLOCKED = "issue_not_blocked"
REFUSE_BOARD_READ_FAILED = "board_read_failed"
REFUSE_RESUME_FAILED = "resume_transition_failed"


class ResumeOutcome(str, enum.Enum):
    RESUMED = "resumed"
    REFUSED = "refused"


@dataclass(frozen=True)
class OwnerResumeResult:
    outcome: ResumeOutcome
    reason: str = ""
    return_state: str = ""


def _checkpoint_refs(run_id: str) -> list[tuple[str, str]]:
    """(project_id, issue_id) refs from the run's checkpoint — the reconciler's reader."""
    from loom.core.reconciler import _checkpoint_refs as refs  # lazy: approval.py precedent

    return refs(run_id)


def _no_agent(*_a, **_k):
    raise RuntimeError("owner resume never invokes an agent")


def owner_resume(engine, board, run_id: str, issue_id: str, *, actor: str, source: str,
                 now: Callable[[], float], ledger,
                 refs_for: Callable[[str], list[tuple[str, str]]] = _checkpoint_refs,
                 ) -> OwnerResumeResult:
    """Resume ``run_id`` paused on Blocked ``issue_id`` when ``actor`` owns the run."""
    if not config().owner_resume_blocked:
        return OwnerResumeResult(ResumeOutcome.REFUSED, reason=REFUSE_SWITCH_OFF)

    def _refuse(reason: str, **detail) -> OwnerResumeResult:
        ledger.append(kind=event_run_owner_resume_refused, run_id=run_id, detail={
            "reason": reason, "issue_id": issue_id, "actor": actor, "source": source,
            **detail,
        })
        return OwnerResumeResult(ResumeOutcome.REFUSED, reason=reason)

    if ledger is None:
        return OwnerResumeResult(ResumeOutcome.REFUSED, reason=REFUSE_NOT_CONFIGURED)
    if engine is None or board is None:
        return _refuse(REFUSE_NOT_CONFIGURED)

    with DBSession(engine) as db:
        run = db.get(Run, run_id)
        if run is None:
            return _refuse(REFUSE_RUN_NOT_FOUND)
        owner = run.user_id
        entry = (run.pause_state or {}).get(issue_id)
    if owner != actor:
        return _refuse(REFUSE_NOT_OWNER)
    if entry is None:
        return _refuse(REFUSE_NOT_PAUSED)

    project_id = next((p for p, i in refs_for(run_id) if i == issue_id), "")
    if project_id == "":
        return _refuse(REFUSE_REF_UNRESOLVED)

    from loom.core.graph import GraphDeps, GraphError, _issue_state_name, _resume_issue

    deps = GraphDeps(plane=board, engine=engine, run_agent=_no_agent, now=now)
    try:
        current = _issue_state_name(deps, project_id, issue_id)
    except (GraphError, PlaneAPIError) as exc:
        return _refuse(REFUSE_BOARD_READ_FAILED, error=str(exc)[:500])
    if current != "Blocked":
        return _refuse(REFUSE_NOT_BLOCKED, observed_state=current)
    try:
        _resume_issue(deps, run_id, project_id, issue_id)
    except (GraphError, PlaneAPIError, ValueError) as exc:
        return _refuse(REFUSE_RESUME_FAILED, error=str(exc)[:500])

    ledger.append(kind=event_run_owner_resumed, run_id=run_id, detail={
        "issue_id": issue_id, "project_id": project_id, "actor": actor, "source": source,
        "return_state": entry["return_state"],
    })
    return OwnerResumeResult(ResumeOutcome.RESUMED, return_state=entry["return_state"])
