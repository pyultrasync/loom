"""program-work-failure-evidence-relaunch (DARK, PROGRAM_WORK_FAILURE_RELAUNCH).

A program issue's FIRST work-class run failure is relaunched exactly once through the
SAME launch seam the executor drivers already hold, so execute_bindings.runner_launch's
RELAUNCH_PRIOR_FAILURE block attaches that failure's typed evidence to the new run's
need. The first-failure count is read from durable Run rows (restart-safe), never from
memory or Run.attempts (the reconciler's requeue counter). Every case that does not
relaunch emits one typed program_work_failure_relaunch_skipped carrying an exact SKIP_*
reason, and the caller's halt/block path runs on the unchanged outcome.

Knob off -> the outcome object is returned before any DB read or ledger write.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from sqlmodel import Session, func, select

from loom.config import config
from loom.core.events import (
    event_program_work_failure_relaunch_skipped,
    event_program_work_failure_relaunched,
)
from loom.storage import Run, RunStatus

if TYPE_CHECKING:
    from loom.plan.executor import Launch, LaunchOutcome

SKIP_EVIDENCE_SWITCH_OFF = "evidence_switch_off"
SKIP_NOT_FIRST = "not_first_work_failure"
SKIP_NOT_WORK = "not_work_failure"
SKIP_NO_RUN = "no_run_of_record"
_WORK = "work"


def work_failure_count(engine, program_id: str, issue_id: str) -> int:
    """Durable count of this node's Run rows that ended failed with class 'work'."""
    with Session(engine) as session:
        return session.exec(
            select(func.count()).select_from(Run).where(
                Run.program_id == program_id,
                Run.plane_issue_id == issue_id,
                Run.status == RunStatus.failed,
                Run.failure_class == _WORK,
            )
        ).one()


def _skip(ledger, program_id: str, issue_id: str, run_id: str, reason: str,
          failure_class: str | None) -> None:
    if ledger is not None:
        ledger.append(
            kind=event_program_work_failure_relaunch_skipped, run_id=issue_id,
            plan_slug=program_id,
            detail={"program_id": program_id, "issue_id": issue_id, "run_id": run_id,
                    "reason": reason, "failure_class": failure_class},
        )


def relaunch_after_first_work_failure(
    engine,
    program_id: str,
    issue_id: str,
    name: str,
    brief_html: str,
    outcome: LaunchOutcome,
    launch: Launch,
    ledger,
) -> LaunchOutcome:
    """Return the outcome the driver should act on: ``outcome`` unchanged, or the
    outcome of ONE relaunch when ``outcome`` is the node's first work-class failure and
    the evidence switch (RELAUNCH_PRIOR_FAILURE) is on. Never recursive."""
    if not config().program_work_failure_relaunch or outcome.success or outcome.paused:
        return outcome
    row = None
    if outcome.run_id:
        with Session(engine) as session:
            row = session.get(Run, outcome.run_id)
    if row is None:
        _skip(ledger, program_id, issue_id, outcome.run_id, SKIP_NO_RUN, None)
        return outcome
    cls = row.failure_class if row.status == RunStatus.failed else None
    if cls != _WORK:
        _skip(ledger, program_id, issue_id, outcome.run_id, SKIP_NOT_WORK, cls)
        return outcome
    if work_failure_count(engine, program_id, issue_id) != 1:
        _skip(ledger, program_id, issue_id, outcome.run_id, SKIP_NOT_FIRST, cls)
        return outcome
    if not config().relaunch_prior_failure:
        _skip(ledger, program_id, issue_id, outcome.run_id, SKIP_EVIDENCE_SWITCH_OFF, cls)
        return outcome
    if ledger is not None:
        ledger.append(
            kind=event_program_work_failure_relaunched, run_id=issue_id,
            plan_slug=program_id,
            detail={"program_id": program_id, "issue_id": issue_id,
                    "failed_run_id": outcome.run_id},
        )
    return launch(issue_id, name, brief_html)
