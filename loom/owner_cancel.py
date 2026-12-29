"""owner-cancel-run-command — the ONE owner-cancel entry point.

The run's owner cancels a run that is NOT executing. The callers of ``owner_cancel`` are the
CLI, ``python -m loom.plan cancel-run --run --actor`` (source=cli), and the run page's Reject
(source=page). It cancels through ``loom.server.runs.cancel_run`` — the page's own cancel
path, called unchanged; no second cancel implementation.
"""

from __future__ import annotations

import enum
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import update
from sqlmodel import Session as DBSession

from loom.core.events import event_run_owner_cancel_refused, event_run_owner_cancelled
from loom.storage import Run, RunStatus

SOURCE_CLI = "cli"
SOURCE_PAGE = "page"

CANCEL_REASON_OWNER = "owner_cancel"

REFUSE_NOT_CONFIGURED = "cancel_not_configured"
REFUSE_RUN_NOT_FOUND = "run_not_found"
REFUSE_NOT_OWNER = "not_run_owner"
REFUSE_EXECUTING = "run_executing"
REFUSE_TERMINAL = "run_already_terminal"
REFUSE_STATUS_CHANGED = "run_status_changed"

# graph_main writes these then EXITS 0 — there is no live worker to stop.
CANCELLABLE_STATUSES = frozenset({
    RunStatus.quota_paused, RunStatus.resource_paused, RunStatus.awaiting_approval,
})
TERMINAL_STATUSES = frozenset({RunStatus.done, RunStatus.failed, RunStatus.cancelled})
# Every other status (running, resuming, queued — admitted to the server's in-memory
# runner — and any future status) is refused as executing.


class CancelOutcome(str, enum.Enum):
    CANCELLED = "cancelled"
    REFUSED = "refused"


@dataclass(frozen=True)
class OwnerCancelResult:
    outcome: CancelOutcome
    reason: str = ""
    prior_status: str = ""


def owner_cancel(engine, run_id: str, *, actor: str, source: str, now: Callable[[], float],
                 ledger, home: Path | None, runner=None,
                 owner_reason: str = "") -> OwnerCancelResult:
    """Cancel NOT-executing ``run_id`` when ``actor`` owns the run.

    owner_reason is the owner's own words, recorded as given when not blank.
    """
    def _refuse(reason: str, **detail) -> OwnerCancelResult:
        ledger.append(kind=event_run_owner_cancel_refused, run_id=run_id, detail={
            "reason": reason, "actor": actor, "source": source, **detail,
        })
        return OwnerCancelResult(CancelOutcome.REFUSED, reason=reason)

    if ledger is None:
        return OwnerCancelResult(CancelOutcome.REFUSED, reason=REFUSE_NOT_CONFIGURED)
    if engine is None:
        return _refuse(REFUSE_NOT_CONFIGURED)

    with DBSession(engine) as db:
        run = db.get(Run, run_id)
        if run is None:
            return _refuse(REFUSE_RUN_NOT_FOUND)
        owner = run.user_id
        status = RunStatus(run.status)

    if owner != actor:
        return _refuse(REFUSE_NOT_OWNER)
    if status in TERMINAL_STATUSES:
        return _refuse(REFUSE_TERMINAL, observed_status=status.value)
    if status not in CANCELLABLE_STATUSES:
        return _refuse(REFUSE_EXECUTING, observed_status=status.value)

    cancelled_ts = now()
    with DBSession(engine) as db:
        claimed = db.exec(
            update(Run).where(Run.run_id == run_id, Run.status == status)
            .values(status=RunStatus.cancelled, updated_ts=cancelled_ts))
        db.commit()
    if claimed.rowcount != 1:  # an approval or another cancel got there first
        return _refuse(REFUSE_STATUS_CHANGED, observed_status=status.value)

    from loom.runner import Runner  # lazy: call-time lookup
    from loom.server.runs import cancel_run  # lazy: tests monkeypatch runs.cancel_run

    cancel_run(engine, runner if runner is not None else Runner(), run_id=run_id, now=now,
               home=home, plane=None)
    ledger.append(kind=event_run_owner_cancelled, run_id=run_id, detail={
        "reason": CANCEL_REASON_OWNER, "actor": actor, "source": source,
        "prior_status": status.value,
        **({"owner_reason": owner_reason} if owner_reason.strip() else {}),
    })
    return OwnerCancelResult(CancelOutcome.CANCELLED, prior_status=status.value)
