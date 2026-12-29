"""Reap-then-claim resume helper — GRAPH-SPEC §5.3."""

import enum
import sys

from sqlalchemy import update
from sqlmodel import Session

from loom.runner.local_board_hold import (
    PATH_REAP_THEN_CLAIM,
    PATH_RECLAIM_STALE_RESUMING,
    hold_if_local_board_project_missing,
)
from loom.runner.runner import Runner
from loom.runner.runner import RunStatus as RRunStatus
from loom.storage import Run, RunStatus


def GRAPH_RESUME_ARGV(run_id: str) -> list:
    return [sys.executable, "-m", "loom.core.graph_main", "--resume", run_id]


_CLAIMABLE = (RunStatus.awaiting_approval, RunStatus.quota_paused, RunStatus.resource_paused)


class ResumeOutcome(enum.Enum):
    DEFERRED = "deferred"
    CLAIMED = "claimed"
    NOT_CLAIMED = "not_claimed"


def reap_then_claim(runner: Runner, engine, run_id: str, *, now) -> ResumeOutcome:
    runner.reap()

    state = runner._runs.get(run_id)
    if state is not None and state.status == RRunStatus.RUNNING:
        return ResumeOutcome.DEFERRED

    if hold_if_local_board_project_missing(engine, run_id, path=PATH_REAP_THEN_CLAIM):
        return ResumeOutcome.NOT_CLAIMED

    with Session(engine) as session:
        result = session.exec(
            update(Run)
            .where(Run.run_id == run_id, Run.status.in_(_CLAIMABLE))
            .values(status=RunStatus.resuming, resuming_ts=now())
        )
        session.commit()

        if result.rowcount == 1:
            run = session.get(Run, run_id)
            runner.submit(run.user_id, run_id, GRAPH_RESUME_ARGV(run_id))
            return ResumeOutcome.CLAIMED

    return ResumeOutcome.NOT_CLAIMED


def reclaim_stale_resuming(
    runner: Runner, engine, run_id: str, *, now, claim_lease_sec
) -> ResumeOutcome:
    with Session(engine) as session:
        run = session.get(Run, run_id)

        if (
            run is None
            or run.status != RunStatus.resuming
            or runner._runs.get(run_id) is not None
            or now() - run.resuming_ts <= claim_lease_sec
        ):
            return ResumeOutcome.NOT_CLAIMED

        if hold_if_local_board_project_missing(engine, run_id, path=PATH_RECLAIM_STALE_RESUMING):
            return ResumeOutcome.NOT_CLAIMED

        observed_ts = run.resuming_ts

        result = session.exec(
            update(Run)
            .where(
                Run.run_id == run_id,
                Run.status == RunStatus.resuming,
                Run.resuming_ts == observed_ts,
            )
            .values(resuming_ts=now())
        )
        session.commit()

        if result.rowcount == 1:
            runner.submit(run.user_id, run_id, GRAPH_RESUME_ARGV(run_id))
            return ResumeOutcome.CLAIMED

    return ResumeOutcome.NOT_CLAIMED
