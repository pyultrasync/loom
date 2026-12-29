"""Hermetic tests for the no-live-run hold: the idle-advance pass HOLDS a program whose every
unfinished node reads in flight while no run row but cancelled ones (or none) is behind any of
them — ONE typed program_no_live_run_held per hold write, the last event of the holding pass;
later passes skip the program until `resume` or `release`. Every other run state keeps today's
path. The REAL program_tick_drive runs over THE Plane fake; it is only counted.

SIMULATION program-execution matrix: P-EXEC."""
from __future__ import annotations

import pytest
from sqlmodel import Session as DBSession

import loom.plan.idle_advance as idle
from loom.config import reset_config
from loom.core.events import (
    EventLedger,
    event_program_advance_failed,
    event_program_idle_tick,
    event_program_no_live_run_held,
    event_program_stalled,
)
from loom.plan.__main__ import main
from loom.plan.contracts import ProgramBrief
from loom.plan.edges import get_hold, set_issue_advances, set_program_source, upsert_program_node
from loom.plan.executor import LIVE_RUN_STATUSES
from loom.plan.lease import program_lease, program_lease_dir
from loom.plane.schemas import IssueCreate, ProjectCreate
from loom.storage import Run, RunStatus, init_db, make_engine
from tests.fakes.plane import FakePlane

pytestmark = pytest.mark.unit

_REPO = "https://github.com/o/r"
_RUNNING = RunStatus.running.value
_DONE = RunStatus.done.value
_FAILED = RunStatus.failed.value


def _clear_module_state() -> None:
    reset_config()
    idle._HANDOFF_INFLIGHT.clear()
    idle._ADVANCE_FAILURE_SIG.clear()


class _Harness:
    """One program on THE Plane fake (project id == program id) plus its database and ledger."""

    def __init__(self, root) -> None:
        self.root = root
        self.plane = FakePlane()
        self.pid = self.plane.create_project(ProjectCreate(name="prog", identifier="PROG")).id
        self._state_id = {s.group: s.id for s in self.plane.list_states(self.pid).results}
        self.drives: list[str] = []
        self.launches: list[str] = []
        self.restart()
        init_db(self.engine)
        brief = ProgramBrief(
            goal="g", config_answers={"program": "p", "user_id": "u", "repo": _REPO})
        with DBSession(self.engine) as s:
            set_program_source(s, program_id=self.pid, repo=_REPO,
                               brief_json=brief.model_dump_json())

    def restart(self) -> None:
        """A new process: new engine, new ledger object, no module state."""
        _clear_module_state()
        self.engine = make_engine(f"sqlite:///{self.root}/loom.db")
        self.ledger = EventLedger(self.root / "events.jsonl")

    def node(self, status: str | None, *runs: Run) -> str:
        """An issue of the program with its node row (None == never launched) and runs, given
        oldest first. A done issue is Done on the board; any other stays admissible there, so
        only the node/run state can keep the tick from launching it."""
        group = "completed" if status == _DONE else "backlog"
        issue = self.plane.create_issue(
            self.pid, IssueCreate(name="n", state=self._state_id[group])).id
        with DBSession(self.engine) as s:
            set_issue_advances(s, program_id=self.pid, issue_id=issue, advances=[])
            if status is not None:
                upsert_program_node(s, program_id=self.pid, issue_id=issue, need="n",
                                    status=status, pr_url="")
        for ts, run in enumerate(runs, start=1):
            run.created_ts = run.updated_ts = float(ts)
            self.add_run(issue, run)
        return issue

    def add_run(self, issue: str, run: Run) -> None:
        run.program_id, run.plane_issue_id = self.pid, issue
        with DBSession(self.engine) as s:
            s.add(run)
            s.commit()

    def _launch_factory(self, *_a, **_k):
        def _launch(issue_id, *_a2, **_k2):
            self.launches.append(issue_id)
            raise AssertionError(f"launched {issue_id}")
        return _launch

    def tick(self) -> list[dict]:
        """One idle-advance pass; returns the events it appended."""
        before = len(self.ledger.read())
        idle.advance_idle_programs(self.engine, runner=None, plane=self.plane,
                                   ledger=self.ledger, launch_factory=self._launch_factory,
                                   spawn=lambda _name, fn: fn())
        return self.ledger.read()[before:]

    def events(self, kind: str) -> list[dict]:
        return [e for e in self.ledger.read() if e["kind"] == kind]

    def hold_reason(self) -> str | None:
        with DBSession(self.engine) as s:
            hold = get_hold(s, self.pid)
            return None if hold is None else hold.reason


@pytest.fixture
def prog(tmp_path, monkeypatch):
    monkeypatch.setenv("LOOM_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("LOOM_PROGRAM_LEASE_DIR", str(tmp_path / "leases"))
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "checkpoints.sqlite"))
    monkeypatch.setenv("BOARD_BACKEND", "plane")
    monkeypatch.setattr("loom.programs.program_evidence.default_battery_root",
                        lambda: tmp_path / "battery")
    _clear_module_state()
    harness = _Harness(tmp_path)
    real_drive = idle.program_tick_drive

    def _counted(engine, plane, pid, **kw):
        harness.drives.append(pid)
        return real_drive(engine, plane, pid, **kw)

    monkeypatch.setattr(idle, "program_tick_drive", _counted)
    yield harness
    _clear_module_state()


def _run(status: RunStatus, **kw) -> Run:
    return Run(user_id="u", status=status, **kw)


def _cancelled() -> Run:
    return _run(RunStatus.cancelled)


def _transient() -> Run:
    return _run(RunStatus.failed, failure_class="transient", attempts=0)


@pytest.mark.parametrize("status", sorted(idle._IN_FLIGHT_NODE_STATUSES))
def test_cancelled_run_held_once_across_restarts(prog, status):
    """SIMULATION program-execution matrix: P-EXEC — a done node plus an in-flight node whose
    only run is cancelled: one drive, one typed event (the last), then silence over restarts."""
    prog.node(_DONE)
    run = _cancelled()
    run_id = run.run_id
    stuck = prog.node(status, run)

    prog.tick()
    after_first = prog.ledger.read()
    for _ in range(3):
        prog.restart()
        prog.tick()

    held = prog.events(event_program_no_live_run_held)
    assert len(held) == 1
    assert held[0]["detail"]["program_id"] == prog.pid
    assert held[0]["detail"]["reason"] == "no_live_run"
    assert held[0]["detail"]["nodes"] == {
        stuck: {"status": status, "cancelled_run_ids": [run_id]}}
    assert prog.ledger.read() == after_first
    assert after_first[-1] == held[0]
    assert prog.drives == [prog.pid]
    assert prog.launches == []
    assert prog.hold_reason() == f"no_live_run: {stuck}"


def test_running_node_without_any_run_row_is_held(prog):
    """SIMULATION program-execution matrix: P-EXEC — a running node with no run row at all."""
    stuck = prog.node(_RUNNING)

    prog.tick()

    held = prog.events(event_program_no_live_run_held)
    assert len(held) == 1
    assert held[0]["detail"]["nodes"] == {stuck: {"status": _RUNNING, "cancelled_run_ids": []}}
    assert prog.hold_reason() == f"no_live_run: {stuck}"


# Each case is the program's nodes as (node status, run factories oldest first). The live run is
# the OLDER row, so a rule that reads only the latest run would wrongly hold the program.
_DRIVEN_CASES = {
    **{f"live-{st.value}": [(_RUNNING, [lambda st=st: _run(st), _cancelled])]
       for st in sorted(LIVE_RUN_STATUSES, key=lambda st: st.value)},
    "one-of-two-live": [(_RUNNING, [_cancelled]),
                        (_RUNNING, [lambda: _run(RunStatus.running)])],
    "done-run": [(_RUNNING, [lambda: _run(RunStatus.done)])],
    "failed-transient-run": [(_RUNNING, [_transient])],
    "beside-requeueable-failure": [(_RUNNING, [_cancelled]), (_FAILED, [_transient])],
}


@pytest.mark.parametrize("nodes", _DRIVEN_CASES.values(), ids=_DRIVEN_CASES.keys())
def test_any_other_run_state_is_driven_as_today(prog, nodes):
    """SIMULATION program-execution matrix: P-EXEC — any run row but a cancelled one, or a
    failure the requeue rule still owns, keeps the program driven and ticking."""
    for status, runs in nodes:
        prog.node(status, *(make() for make in runs))

    for n in range(1, 4):
        appended = prog.tick()
        assert len(prog.drives) == n
        assert appended[-1]["kind"] == event_program_idle_tick

    assert prog.events(event_program_no_live_run_held) == []
    assert prog.hold_reason() is None
    assert prog.launches == []


@pytest.mark.parametrize("other", [None, RunStatus.queued.value], ids=["never-launched", "queued"])
def test_launchable_node_is_not_no_live_run(prog, other):
    """SIMULATION program-execution matrix: P-EXEC — a stuck node beside one the tick can still
    launch is not a no-live-run program."""
    prog.node(_RUNNING, _cancelled())
    assert idle._no_live_run(prog.engine, prog.pid) is not None  # the stuck node alone is

    prog.node(other)

    assert idle._no_live_run(prog.engine, prog.pid) is None


def test_all_done_program_still_stalls(prog):
    """SIMULATION program-execution matrix: P-EXEC — nothing unfinished: the stall path stands."""
    prog.node(_DONE)
    prog.node(_DONE)

    for _ in range(3):
        prog.tick()

    ticks = prog.events(event_program_idle_tick)
    assert [t["detail"]["reason"] for t in ticks] == ["stalled"] * 3
    assert len(prog.events(event_program_stalled)) == 1
    assert prog.events(event_program_no_live_run_held) == []
    assert prog.hold_reason() is None


def test_leased_program_is_never_judged(prog):
    """SIMULATION program-execution matrix: P-EXEC — another driver holds the lease (it may be
    between stamping the node and creating its run): lease-held, no hold."""
    prog.node(_RUNNING)

    with program_lease(prog.pid, lease_dir=program_lease_dir()):
        prog.tick()

    ticks = prog.events(event_program_idle_tick)
    assert [t["detail"]["reason"] for t in ticks] == ["lease-held"]
    assert prog.events(event_program_no_live_run_held) == []
    assert prog.hold_reason() is None


def test_unreadable_runs_never_hold(prog, monkeypatch):
    """SIMULATION program-execution matrix: P-EXEC — a failed run read is the typed advance
    failure, never a hold."""
    prog.node(_RUNNING, _cancelled())

    def _boom(*_a, **_k):
        raise RuntimeError("runs unreadable")

    monkeypatch.setattr("loom.plan.persist._runs_by_issue", _boom)

    appended = prog.tick()

    assert appended[-1]["kind"] == event_program_advance_failed
    assert appended[-1]["detail"]["reason"] == "runs unreadable"
    assert prog.events(event_program_no_live_run_held) == []
    assert prog.hold_reason() is None


@pytest.mark.parametrize("command", [
    ["resume"], ["release", "--actor", "owner", "--reason", "looked at it"],
], ids=["resume", "release"])
def test_owner_command_drives_once_then_holds_again(prog, command):
    """SIMULATION program-execution matrix: P-EXEC — `resume` / `release` clears the hold; the
    next pass drives, records a second hold while nothing changed, and is silent after it."""
    stuck = prog.node(_RUNNING, _cancelled())
    prog.tick()
    assert prog.hold_reason() is not None

    argv = [command[0], "--program", prog.pid, *command[1:]]
    assert main(argv, engine=prog.engine, ledger=prog.ledger) == 0
    assert prog.hold_reason() is None

    appended = prog.tick()
    assert len(prog.drives) == 2
    assert appended[-1]["kind"] == event_program_no_live_run_held
    assert len(prog.events(event_program_no_live_run_held)) == 2
    assert prog.hold_reason() == f"no_live_run: {stuck}"

    assert prog.tick() == []
    assert len(prog.drives) == 2


def test_resumed_program_with_a_live_run_stays_driven(prog):
    """SIMULATION program-execution matrix: P-EXEC — after `resume`, a running run behind the
    node keeps the program driven on every pass with no second hold."""
    stuck = prog.node(_RUNNING, _cancelled())
    prog.tick()
    assert main(["resume", "--program", prog.pid], engine=prog.engine, ledger=prog.ledger) == 0
    prog.add_run(stuck, _run(RunStatus.running))

    for n in range(2, 5):
        appended = prog.tick()
        assert len(prog.drives) == n
        assert appended[-1]["kind"] == event_program_idle_tick

    assert len(prog.events(event_program_no_live_run_held)) == 1
    assert prog.hold_reason() is None
