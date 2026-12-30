"""Read-only follow of ONE persisted program, for `python -m loom.plan run-program`.

The command (loom/plan/__main__.py `_run_program`) composes the existing planning and
starting steps; this module only answers "where did the program end up?". Every answer is
derived from persisted rows (holds, runs, halts, nodes) by enum equality, never from printed
output or an exit code. Nothing here writes to the board, the runs table or the ledger, and
nothing here launches, approves or resumes work. with_recorded_reasons adds the failed runs'
recorded text to the reason; that text never decides a state.
"""
from __future__ import annotations

import enum
import io
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import TextIO

from sqlmodel import Session, select

from loom import liveness
from loom.config import config
from loom.core.events import EventLedger
from loom.core.reconciler import requeue_cooling_down
from loom.ledger_summary import RUN_FAILURE_KIND
from loom.plan.edges import get_hold, list_halts, list_program_nodes
from loom.plan.execute_bindings import _read_status
from loom.plan.persist import program_issue_universe, unfinished_issue_ids
from loom.runner import RunStatus as RunnerRunStatus
from loom.server.runs import _default_proc_alive
from loom.storage import Run, RunStatus

POLL_INTERVAL_SEC = 5.0
# Consecutive polls with unfinished issues, no active run and no requeue cooling down before
# the follow gives up.
UNATTENDED_POLLS_MAX = 120

ACTIVE_RUN_STATUSES = frozenset({RunStatus.queued, RunStatus.running, RunStatus.resuming})
HELD_RUN_STATUSES = frozenset(
    {RunStatus.awaiting_approval, RunStatus.quota_paused, RunStatus.resource_paused})
# The pending_gate key under which loom.server.approval.approve_wait keeps an approval, per
# waiting status. It is written before the resume claims the run.
_APPROVAL_KEYS = {RunStatus.awaiting_approval: "owner_approved_commits",
                  RunStatus.resource_paused: "approval_recorded"}
_NOT_RECORDED = "not recorded"
_NEXT_STEP = ("next step: once it is approved or can continue, follow it with: "
              "python -m loom.plan run-program --program ")
# Characters kept from each end of a long recorded failure text: a run's record starts with
# the failed plan's error and ends with the summary naming every failed plan.
_REASON_END_CHARS = 400


class FinalState(str, enum.Enum):
    """Where a followed program ended; the value is the printed wording."""

    finished = "finished"
    failed = "failed"
    cancelled = "cancelled"
    held_for_approval = "held for approval"
    held = "held"
    refused = "refused"
    not_picked_up = "not picked up"


EXIT_CODES: dict[FinalState, int] = {
    FinalState.finished: 0,
    FinalState.failed: 1,
    FinalState.cancelled: 1,
    FinalState.held_for_approval: 3,
    FinalState.held: 3,
    FinalState.refused: 4,
    FinalState.not_picked_up: 5,
}


@dataclass(frozen=True)
class ProgramOutcome:
    state: FinalState
    reason: str
    approval_run_ids: tuple[str, ...] = ()  # the runs a held for approval state waits on


class ProgramRunHeld(RuntimeError):
    """The run being driven is waiting on a person or a resource; stop driving, not failing."""

    def __init__(self, run_id: str, status: RunStatus) -> None:
        super().__init__(f"run {run_id} is {status.value}")
        self.run_id = run_id
        self.status = status


class ProgramRunDied(RuntimeError):
    """The run being driven lost its process before a final status was written."""

    def __init__(self, run_id: str, status: RunStatus) -> None:
        super().__init__(_died_reason(run_id, status))


def _died_reason(run_id: str, status: RunStatus) -> str:
    return (f"run {run_id}: its process ended without a final status; "
            f"its row is left {status.value}")


class StderrTee(io.TextIOBase):
    """Pass writes through to ``target`` and keep a copy, so a refusal's own words can be
    repeated as the reason. The copy is reason TEXT only and never decides a state, and holds
    only the creating thread's writes: in the server other threads share sys.stderr."""

    def __init__(self, target: TextIO) -> None:
        self._target = target
        self._copy = io.StringIO()
        self._owner = threading.get_ident()

    def write(self, text: str) -> int:
        self._target.write(text)
        if threading.get_ident() == self._owner:
            self._copy.write(text)
        return len(text)

    def flush(self) -> None:
        self._target.flush()

    @property
    def text(self) -> str:
        return self._copy.getvalue().strip()


def server_is_driving() -> bool:
    """True iff the loom server's reconciler loop stamped a fresh beat."""
    age = liveness.read_beat_age("reconciler")
    return age is not None and 0 <= age <= liveness.STALE_THRESHOLD_SEC


def held_aware_poll(engine, runner) -> Callable[[str], RunStatus]:
    """A runner_launch ``poll_status`` that reaps finished children (freeing the per-user
    slot for the next issue) and raises ProgramRunHeld instead of waiting on a held run.
    It also raises ProgramRunDied when the child ended without a final status; the row is
    read after the reap, so a final status written just before the exit wins."""

    def _poll(run_id: str) -> RunStatus:
        runner.reap()
        status = _read_status(engine, run_id)
        if status in HELD_RUN_STATUSES:
            raise ProgramRunHeld(run_id, status)
        child = runner._runs.get(run_id)
        if status in ACTIVE_RUN_STATUSES and (
                child is None or child.status is RunnerRunStatus.FAILED):
            raise ProgramRunDied(run_id, status)
        return status

    return _poll


def _latest_runs(session: Session, program_id: str) -> dict[str, Run]:
    rows = session.exec(
        select(Run).where(Run.program_id == program_id).order_by(Run.created_ts)).all()
    return {row.plane_issue_id or "": row for row in rows}


def _issue_statuses(session: Session, program_id: str, latest: dict[str, Run]) -> dict[str, str]:
    """Status per issue; an issue's latest run wins over its node row."""
    status_of: dict[str, str] = {
        n.issue_id: n.status for n in list_program_nodes(session, program_id)}
    status_of.update({issue: r.status.value for issue, r in latest.items()})
    return status_of


def _ended_process_runs(engine, program_id: str,
                        proc_alive: Callable[[int], bool]) -> set[str]:
    """The active runs whose recorded process is gone."""
    with Session(engine) as session:
        return {r.run_id for r in _latest_runs(session, program_id).values()
                if r.status in ACTIVE_RUN_STATUSES and r.pgid is not None
                and not proc_alive(r.pgid)}


def read_outcome(engine, program_id: str, *, server_live: bool,
                 now: Callable[[], float] = time.time,
                 proc_alive: Callable[[int], bool] = _default_proc_alive,
                 ) -> tuple[ProgramOutcome | None, bool]:
    """(outcome, the program is attended). outcome is None while the program is not final.
    Attended means a run is active or its requeue is cooling down. With no server live, active
    runs are attended only while one has a live process. A failure the reconciler would still
    requeue is final only when no server is live to requeue it."""
    # Processes first, rows second: a final status written just before the exit is then seen.
    ended = set() if server_live else _ended_process_runs(engine, program_id, proc_alive)
    with Session(engine) as session:
        hold = get_hold(session, program_id)
        if hold is not None:
            return ProgramOutcome(FinalState.held, f"program hold: {hold.reason}"), False

        latest = _latest_runs(session, program_id)
        for status, state in (
            (RunStatus.awaiting_approval, FinalState.held_for_approval),
            (RunStatus.quota_paused, FinalState.held),
            (RunStatus.resource_paused, FinalState.held),
        ):
            waiting = [r for r in latest.values() if r.status == status
                       and not (r.pending_gate or {}).get(_APPROVAL_KEYS.get(status))]
            if waiting:
                return ProgramOutcome(state, "; ".join(
                    f"run {r.run_id} is {status.value} "
                    f"(gate: {(r.pending_gate or {}).get('kind', _NOT_RECORDED)})"
                    + (f": {r.pending_gate['message']}"
                       if (r.pending_gate or {}).get("message") else "")
                    for r in waiting),
                    tuple(r.run_id for r in waiting)
                    if state is FinalState.held_for_approval else ()), False

        active = [r for r in latest.values() if r.status in ACTIVE_RUN_STATUSES]
        if active:
            if server_live or any(
                    r.pgid is not None and r.run_id not in ended for r in active):
                return None, True
            died = [r for r in active if r.run_id in ended]
            if died:
                return ProgramOutcome(FinalState.failed, "; ".join(
                    _died_reason(r.run_id, r.status) for r in died)), False
            return None, False  # queued with no process recorded: nothing here will start it

        if config().program_durable_halt:
            halts = [h for h in list_halts(session, program_id) if h.halted]
            if halts:
                return ProgramOutcome(FinalState.failed, "; ".join(
                    f"program halted on issue {h.halt_issue}: {h.reason}"
                    for h in halts)), False

        issues = program_issue_universe(session, program_id)
        status_of = _issue_statuses(session, program_id, latest)
        requeueable = unfinished_issue_ids(session, program_id) if server_live else set()
        for status, state in ((RunStatus.failed, FinalState.failed),
                              (RunStatus.cancelled, FinalState.cancelled)):
            ended = sorted(i for i in issues - requeueable
                           if status_of.get(i) == status.value)
            if ended:
                parts = []
                for issue in ended:
                    run = latest.get(issue)
                    run_id = run.run_id if run else _NOT_RECORDED
                    failure_class = (run.failure_class if run else None) or _NOT_RECORDED
                    parts.append(f"issue {issue} {status.value} "
                                 f"(run: {run_id}, failure class: {failure_class})")
                return ProgramOutcome(state, "; ".join(parts)), False

        if issues and all(status_of.get(i) == RunStatus.done.value for i in issues):
            return ProgramOutcome(FinalState.finished, f"{len(issues)} issue(s) done"), False
        return None, any(
            r.status == RunStatus.failed and issue in requeueable
            and requeue_cooling_down(r.updated_ts, now()) for issue, r in latest.items())


def _print_run_changes(engine, program_id: str, seen: dict[str, RunStatus]) -> None:
    """Print one line per run that is new or whose status differs from ``seen`` (by run id,
    updated here). It goes to stderr, so stdout keeps only the closing lines' text."""
    with Session(engine) as session:
        rows = session.exec(
            select(Run.plane_issue_id, Run.run_id, Run.status)
            .where(Run.program_id == program_id).order_by(Run.created_ts)).all()
    for issue, run_id, status in rows:
        if seen.get(run_id) != status:
            seen[run_id] = status
            print(f"issue {issue or _NOT_RECORDED}: run {run_id} is {status.value}",
                  file=sys.stderr)


def follow_program(engine, program_id: str, *, sleep: Callable[[float], None] | None = None,
                   server_live: Callable[[], bool] = server_is_driving,
                   now: Callable[[], float] = time.time,
                   proc_alive: Callable[[int], bool] = _default_proc_alive) -> ProgramOutcome:
    """Poll persisted state until the program is final, held, or left unattended for
    UNATTENDED_POLLS_MAX consecutive polls. Unbounded only while a run is active or its
    requeue is cooling down. Each poll reports the runs it finds new or changed."""
    sleep = sleep or time.sleep
    idle = 0
    seen: dict[str, RunStatus] = {}
    while True:
        serving = server_live()
        outcome, attended = read_outcome(engine, program_id, server_live=serving, now=now,
                                         proc_alive=proc_alive)
        # After the outcome is read, so the status that ended the follow is printed too.
        _print_run_changes(engine, program_id, seen)
        if outcome is not None:
            return outcome
        idle = 0 if attended else idle + 1
        if idle >= UNATTENDED_POLLS_MAX:
            who = ("the loom server is running and has not launched one" if serving
                   else "no loom server is running to launch one")
            return ProgramOutcome(
                FinalState.not_picked_up,
                f"the program has unfinished issues but no run is active; {who}")
        sleep(POLL_INTERVAL_SEC)


def with_recorded_reasons(outcome: ProgramOutcome, engine, ledger: EventLedger,
                          program_id: str) -> ProgramOutcome:
    """A failed outcome with each failed issue's recorded failure text appended to its reason;
    any other outcome unchanged. A missing record and an unreadable one are worded apart."""
    if outcome.state is not FinalState.failed:
        return outcome
    with Session(engine) as session:
        latest = _latest_runs(session, program_id)
        status_of = _issue_statuses(session, program_id, latest)
        failed = sorted(issue for issue in program_issue_universe(session, program_id)
                        if status_of.get(issue) == RunStatus.failed.value)
        run_ids = {i: latest[i].run_id for i in failed if i in latest}
    try:
        details = {row.get("run_id"): row.get("detail") for row in ledger.read()
                   if row.get("kind") == RUN_FAILURE_KIND}
    except (OSError, ValueError):
        details = None  # reported below, on every failed issue's part of the reason

    def _text(issue: str) -> str:
        run_id = run_ids.get(issue)
        if details is not None and run_id not in details:
            return "no failure reason is recorded"
        detail = details[run_id] if details is not None else None
        error_tail = detail.get("error_tail") if isinstance(detail, dict) else None
        if not isinstance(error_tail, str):
            return "its failure record could not be read"
        return _one_line(error_tail) or "no failure reason is recorded"

    return replace(outcome, reason="; ".join(
        [outcome.reason, *(f"issue {issue}: {_text(issue)}" for issue in failed)]))


def _one_line(text: str) -> str:
    """The text on one line; a long one keeps only its two ends."""
    flat = " ".join(text.split())
    if len(flat) <= 2 * _REASON_END_CHARS:
        return flat
    return f"{flat[:_REASON_END_CHARS]} [...] {flat[-_REASON_END_CHARS:]}"


def delivery_refs(engine, program_id: str) -> list[str]:
    """Distinct recorded pull requests: run delivery refs in launch order, then node ones."""
    with Session(engine) as session:
        runs = session.exec(
            select(Run).where(Run.program_id == program_id).order_by(Run.created_ts)).all()
        refs = [r.delivery_ref for r in runs]
        refs += [n.pr_url for n in list_program_nodes(session, program_id)]
    return list(dict.fromkeys(ref for ref in refs if ref))


def render_outcome(outcome: ProgramOutcome, *, program_id: str = "",
                   refs: list[str] | None = None) -> str:
    held = outcome.state in (FinalState.held_for_approval, FinalState.held)
    cfg = config()
    # 0.0.0.0 is a bind address, not one a browser can open.
    host = "127.0.0.1" if cfg.server_host == "0.0.0.0" else cfg.server_host
    return "\n".join([
        f"program: {program_id or 'none started'}",
        f"final state: {outcome.state.value}",
        f"reason: {outcome.reason}",
        *([f"pull request: {ref}" for ref in refs or []] or ["pull request: none recorded"]),
        *([f"{_NEXT_STEP}{program_id}"] if held else []),
        *(f"run page: http://{host}:{cfg.server_port}/runs/{run_id}"
          for run_id in outcome.approval_run_ids),
    ])
