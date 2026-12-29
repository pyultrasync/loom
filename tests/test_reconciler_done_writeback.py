"""Hermetic tests for the reconciler's finished-run write-back (GRAPH-SPEC §7 (b1)):
a run that finished after its launching driver died still gets its issue's Done, once."""
from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest
from sqlmodel import Session

from loom.config import reset_config
from loom.core import reconciler
from loom.core.events import (
    EventLedger,
    event_program_node_done_writeback_failed,
    event_program_node_done_written_back,
)
from loom.plan.contracts import IssueSpec, ProgramBrief, ProgramPlan
from loom.plan.edges import confirmed_board_done_run_ids, list_program_nodes
from loom.plan.executor import LaunchOutcome, execute_program, program_tick_drive
from loom.plan.persist import persist_plan
from loom.plan.scheduler import next_admissible
from loom.plane.schemas import IssueUpdate, PlaneAPIError
from loom.runner import Runner
from loom.storage import Run, RunStatus, init_db, make_engine
from tests.conftest import FakeClock
from tests.fakes.plane import FakePlane

pytestmark = pytest.mark.unit

WALL = 1000.0
PR_REF = "owner/repo#7"
UNFINISHED = [RunStatus.running, RunStatus.awaiting_approval,
              RunStatus.quota_paused, RunStatus.resource_paused]


class DriverGone(BaseException):
    """The launching process died mid-poll: no driver code handles it."""


class FlakyPlane(FakePlane):
    """THE Plane fake, with a per-issue error on the state write."""

    def __init__(self) -> None:
        super().__init__()
        self.fail: dict[str, Exception] = {}

    def update_issue(self, project_id, issue_id, payload):
        if issue_id in self.fail:
            raise self.fail[issue_id]
        return super().update_issue(project_id, issue_id, payload)


# ── harness ───────────────────────────────────────────────────────────────────


@pytest.fixture
def env(tmp_path, monkeypatch, plane_board):
    """Plane board, tmp ledger/leases/database, and a persisted program: A blocks B."""
    checkpoint = tmp_path / "state" / "checkpoints.sqlite"
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(checkpoint))
    monkeypatch.setenv("RECONCILER_PAUSED_REFS_REPORT", "false")
    monkeypatch.setenv("LOOM_PROGRAM_LEASE_DIR", str(tmp_path / "leases"))
    reset_config()
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    plane = FlakyPlane()
    plan = ProgramPlan(
        brief=ProgramBrief(goal="g", config_answers={"program": "g"}),
        issues=[_issue("A"), _issue("B")],
        edges=[(0, 1)],
    )
    res = persist_plan(plan, plane, engine)
    a, b = res.issue_ids
    yield SimpleNamespace(engine=engine, plane=plane, pid=res.program_id, a=a, b=b,
                          ledger=EventLedger(checkpoint.parent / "events.jsonl"))
    reset_config()


def _issue(title: str) -> IssueSpec:
    return IssueSpec(
        title=title, need=f"need-{title}", complexity="standard", model_hint="haiku",
        priority="none", acceptance=[f"acc-{title}"], estimate_pts=1, scope_tag="s",
    )


def _insert_run(env, run_id: str, issue_id: str, status: RunStatus, *,
                created_ts: float = WALL, delivery_ref: str = "") -> None:
    # updated_ts == wall_now keeps a paused run inside the cooldown, so it is not resumed.
    with Session(env.engine) as session:
        session.add(Run(run_id=run_id, user_id="u", status=status, program_id=env.pid,
                        plane_issue_id=issue_id, delivery_ref=delivery_ref,
                        created_ts=created_ts, updated_ts=WALL))
        session.commit()


def _run_status(env, run_id: str) -> RunStatus:
    with Session(env.engine) as session:
        return session.get(Run, run_id).status


def _tick(env) -> None:
    clock = FakeClock()

    def no_spawn(argv):
        pytest.fail(f"the write-back must never spawn a run: {argv}")

    runner = Runner(per_user_max_parallel=4, max_parallel_agents=8, spawn=no_spawn,
                    killpg=lambda pgid, sig: None, sleep=clock.sleep,
                    monotonic=clock.monotonic)
    reconciler.tick(env.engine, runner, env.plane, now=clock.monotonic, sleep=clock.sleep,
                    wall_now=lambda: WALL, refs_for=lambda rid: [])


def _state_writes(env, issue_id: str) -> int:
    return sum(1 for e in env.plane.events
               if e["event"] == "issue.state_changed" and e["issue"] == issue_id)


def _state_id(env, name: str) -> str:
    return next(s.id for s in env.plane.list_states(env.pid).results if s.name == name)


def _state_name(env, issue_id: str) -> str:
    state = env.plane.get_issue(env.pid, issue_id).state
    return next(s.name for s in env.plane.list_states(env.pid).results if s.id == state)


def _node(env, issue_id: str):
    with Session(env.engine) as session:
        return next(n for n in list_program_nodes(session, env.pid)
                    if n.issue_id == issue_id)


def _events(env, kind: str) -> list[dict]:
    return [e for e in env.ledger.read() if e["kind"] == kind]


def _admissible(env) -> list[str]:
    # max_parallel=2: a blocked issue is held by its blocker, never by capacity.
    return next_admissible(env.engine, env.pid, env.plane, env.pid, max_parallel=2)


# ── cases ─────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("status", UNFINISHED)
def test_run_finished_after_driver_died_unblocks_dependent(env, status) -> None:
    def dying_launch(issue_id, name, brief_html):
        _insert_run(env, "run-a", issue_id, status)
        raise DriverGone

    with pytest.raises(DriverGone):
        program_tick_drive(env.engine, env.plane, env.pid, launch=dying_launch)

    _tick(env)
    assert _state_writes(env, env.a) == 0
    assert _run_status(env, "run-a") == status

    with Session(env.engine) as session:
        run = session.get(Run, "run-a")
        run.status = RunStatus.done
        run.delivery_ref = PR_REF
        session.add(run)
        session.commit()
    assert env.b not in _admissible(env)

    _tick(env)
    assert _state_name(env, env.a) == "Done"
    assert _state_writes(env, env.a) == 1
    node = _node(env, env.a)
    assert (node.status, node.pr_url) == (RunStatus.done.value, PR_REF)
    assert _admissible(env) == [env.b]

    launched: list[str] = []

    def launch(issue_id, name, brief_html):
        launched.append(issue_id)
        return LaunchOutcome(issue_id=issue_id, success=True)

    program_tick_drive(env.engine, env.plane, env.pid, launch=launch)
    assert launched == [env.b]

    [event] = _events(env, event_program_node_done_written_back)
    assert event["run_id"] == "run-a"
    assert event["detail"]["run_id"] == "run-a"
    assert event["detail"]["issue_id"] == env.a


def test_written_back_run_is_settled_and_reopen_is_respected(env) -> None:
    _insert_run(env, "run-a", env.a, RunStatus.done)
    _tick(env)
    assert _state_name(env, env.a) == "Done"
    assert _state_writes(env, env.a) == 1

    _tick(env)
    assert _state_writes(env, env.a) == 1
    assert env.plane.comments == {}

    env.plane.update_issue(env.pid, env.a, IssueUpdate(state=_state_id(env, "Todo")))
    _tick(env)
    assert _state_name(env, env.a) == "Todo"
    assert _state_writes(env, env.a) == 2  # the write-back, then the person's reopen
    assert env.plane.comments == {}
    assert len(_events(env, event_program_node_done_written_back)) == 1


def test_driver_written_done_is_confirmed_and_never_reread(env, monkeypatch) -> None:
    def launch(issue_id, name, brief_html):
        run_id = f"run-{name}"
        _insert_run(env, run_id, issue_id, RunStatus.done)
        return LaunchOutcome(issue_id=issue_id, success=True, run_id=run_id)

    result = execute_program(env.engine, env.plane, env.pid, launch=launch,
                             escalate=lambda outcome: pytest.fail("unexpected escalation"))
    assert result.succeeded == [env.a, env.b]
    with Session(env.engine) as session:
        assert confirmed_board_done_run_ids(session) == {"run-A", "run-B"}

    # pytest.fail raises a BaseException, so the per-node containment cannot hide it.
    monkeypatch.setattr(env.plane, "get_issue",
                        lambda *args: pytest.fail("a confirmed run was read again"))
    _tick(env)
    assert [_state_writes(env, i) for i in (env.a, env.b)] == [1, 1]
    assert _events(env, event_program_node_done_writeback_failed) == []


def test_board_already_done_only_stamps_the_node(env) -> None:
    env.plane.update_issue(env.pid, env.a, IssueUpdate(state=_state_id(env, "Done")))
    _insert_run(env, "run-a", env.a, RunStatus.done, delivery_ref=PR_REF)
    before = _state_writes(env, env.a)

    _tick(env)

    assert _state_writes(env, env.a) == before
    assert _events(env, event_program_node_done_written_back) == []
    node = _node(env, env.a)
    assert (node.status, node.pr_url) == (RunStatus.done.value, PR_REF)


@pytest.mark.parametrize("status", [*UNFINISHED, RunStatus.failed, RunStatus.cancelled])
def test_newest_run_not_finished_gets_no_write(env, status) -> None:
    _insert_run(env, "lone", env.a, status)
    # Inserted newest-first with ids sorting the other way: only created_ts decides.
    _insert_run(env, "a-newer", env.b, status, created_ts=WALL)
    _insert_run(env, "z-older", env.b, RunStatus.done, created_ts=WALL - 100)

    _tick(env)

    assert [_state_writes(env, i) for i in (env.a, env.b)] == [0, 0]
    assert _events(env, event_program_node_done_written_back) == []


@pytest.mark.parametrize("error", [PlaneAPIError(503, "down"), httpx.ConnectError("refused")],
                         ids=["plane_api_error", "connect_error"])
def test_failed_write_is_contained_reported_once_and_retried(env, error) -> None:
    _insert_run(env, "run-a", env.a, RunStatus.done, created_ts=WALL - 1)
    _insert_run(env, "run-b", env.b, RunStatus.done, created_ts=WALL)
    env.plane.fail[env.a] = error

    _tick(env)
    _tick(env)

    assert _state_name(env, env.b) == "Done"
    assert _state_name(env, env.a) != "Done"
    [event] = _events(env, event_program_node_done_writeback_failed)
    assert event["run_id"] == "run-a"
    assert event["detail"]["reason"].startswith(f"{type(error).__name__}:")

    env.plane.fail.clear()
    _tick(env)

    assert _state_name(env, env.a) == "Done"
    assert [_state_writes(env, i) for i in (env.a, env.b)] == [1, 1]
