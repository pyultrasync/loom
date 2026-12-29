"""Hermetic unit tests for program-advance-nonblocking-launch (DARK,
PROGRAM_ADVANCE_NONBLOCKING): the idle-advance pass hands each program's drive to an
off-loop worker so a launched run that stays queued/paused never blocks the reconciler
loop's heartbeat or resume pass. Every docstring cites SIMULATION R1 (+ P-EXEC-01)."""
from __future__ import annotations

import functools
import threading

import pytest
from sqlmodel import Session as DBSession

from loom.config import Config, reset_config
from loom.core.events import (
    EventLedger,
    event_program_advance_dispatched,
    event_program_advance_handed_off,
    event_program_idle_tick,
    event_server_loop_heartbeat,
)
from loom.plan import idle_advance
from loom.plan.edges import Edge, add_edge
from loom.plan.executor import LaunchOutcome
from loom.plane.schemas import IssueCreate, ProjectCreate
from loom.storage import init_db, make_engine
from tests.fakes.plane import FakePlane

pytestmark = pytest.mark.unit

PID = "prog-nb"


@pytest.fixture(autouse=True)
def _hermetic(tmp_path, monkeypatch):
    monkeypatch.setenv("LOOM_PROGRAM_LEASE_DIR", str(tmp_path / "leases"))
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "checkpoints.sqlite"))
    monkeypatch.delenv("PROGRAM_ADVANCE_NONBLOCKING", raising=False)
    reset_config()
    idle_advance._HANDOFF_INFLIGHT.clear()
    yield
    idle_advance._HANDOFF_INFLIGHT.clear()
    reset_config()


def _knob_on(monkeypatch):
    monkeypatch.setenv("PROGRAM_ADVANCE_NONBLOCKING", "true")
    reset_config()


def _engine(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path}/loom.db")
    init_db(engine)
    return engine


def _seed_plane_with_two_issues(plane: FakePlane, program_id: str):
    """Create a Plane project (id=program_id) with two issues A (root) blocking B."""
    project = plane.create_project(ProjectCreate(name=f"P{program_id[:4].upper()}", identifier="TST"))
    plane._projects[program_id] = plane._projects.pop(project.id)
    plane._states[program_id] = plane._states.pop(project.id)
    plane._issues[program_id] = plane._issues.pop(project.id)
    plane._projects[program_id].id = program_id
    issue_a = plane.create_issue(program_id, IssueCreate(name="Issue A", description_html="<p>a</p>"))
    issue_b = plane.create_issue(program_id, IssueCreate(name="Issue B", description_html="<p>b</p>"))
    return issue_a, issue_b


def _add_program_source(engine, program_id, *, repo="https://github.com/org/repo",
                        program="prog", user_id="u1"):
    from loom.plan.contracts import ProgramBrief
    from loom.plan.edges import set_program_source
    brief = ProgramBrief(goal="g", config_answers={"program": program,
                                                   "user_id": user_id, "repo": repo})
    with DBSession(engine) as s:
        set_program_source(s, program_id=program_id, repo=repo,
                           brief_json=brief.model_dump_json())


def _program(tmp_path):
    """One approved program whose root issue A blocks B."""
    engine = _engine(tmp_path)
    plane = FakePlane()
    issue_a, issue_b = _seed_plane_with_two_issues(plane, PID)
    with DBSession(engine) as s:
        add_edge(s, Edge(program_id=PID, from_issue_id=issue_a.id, to_issue_id=issue_b.id))
    _add_program_source(engine, PID)
    return engine, plane, issue_a


def _kinds(ledger: EventLedger, kind: str) -> list[dict]:
    return [e for e in ledger.read() if e["kind"] == kind]


def _success_launch(calls: list):
    def _launch(issue_id: str, name: str, brief_html: str) -> LaunchOutcome:
        calls.append(issue_id)
        return LaunchOutcome(issue_id=issue_id, success=True)
    return _launch


def _sync_spawn(name, fn):
    fn()


def _join_workers(timeout: float = 5.0) -> None:
    for t in threading.enumerate():
        if t.name == f"{idle_advance._HANDOFF_WORKER_PREFIX}{PID}":
            t.join(timeout=timeout)
            assert not t.is_alive(), "handed-off worker did not finish"


def test_knob_on_launch_blocked_loop_keeps_beating(tmp_path, monkeypatch):
    """SIMULATION R1 (+ P-EXEC-01): knob on, a launched run that stays queued/paused
    blocks only its handed-off worker — the reconciler loop still runs every resume
    pass, writes every beat and heartbeat, and later passes skip the in-flight program
    with a typed handoff-inflight idle tick (never a second worker)."""
    _knob_on(monkeypatch)
    from loom import liveness
    from loom.core import gc as _gc
    from loom.core import reconciler
    from loom.server.app import reconciler_loop

    engine, plane, issue_a = _program(tmp_path)
    ledger = EventLedger(tmp_path / "idle.jsonl")
    release = threading.Event()
    started = threading.Event()
    launched: list[str] = []

    def _launch_factory(pid, user_id, repo_url, brief):
        def _launch(issue_id: str, name: str, brief_html: str) -> LaunchOutcome:
            launched.append(issue_id)
            started.set()
            release.wait(timeout=5)  # the run sits queued/paused until released
            return LaunchOutcome(issue_id=issue_id, success=False, paused=True)
        return _launch

    resumes: list[int] = []
    beats: list[str] = []
    monkeypatch.setattr(idle_advance, "advance_idle_programs", functools.partial(
        idle_advance.advance_idle_programs, ledger=ledger,
        launch_factory=_launch_factory, restart_pending=lambda: False))
    monkeypatch.setattr(reconciler, "tick", lambda *a, **kw: resumes.append(1))
    monkeypatch.setattr(reconciler, "repause_misclassified_substrate_runs",
                        lambda *a, **kw: None)
    monkeypatch.setattr(_gc, "run_gc", lambda *a, **kw: None)
    monkeypatch.setattr(liveness, "write_beat", lambda name, **kw: beats.append(name))

    try:
        reconciler_loop(engine, None, plane, interval_sec=0.0,
                        sleep=lambda s: None, max_ticks=3)()
        for t in threading.enumerate():
            if t.name == "loom-reconciler":
                t.join(timeout=5)
                assert not t.is_alive(), "reconciler loop blocked behind the launched run"
        assert not release.is_set()
        heartbeat = EventLedger(tmp_path / "state" / "events.jsonl")
        assert [e["detail"]["tick"] for e in _kinds(heartbeat, event_server_loop_heartbeat)] \
            == [0, 1, 2]
        assert len(resumes) == 3
        assert beats == ["reconciler"] * 3
        assert started.wait(timeout=5)
        assert launched == [issue_a.id]
        assert len(_kinds(ledger, event_program_advance_dispatched)) == 1
        inflight = [e for e in _kinds(ledger, event_program_idle_tick)
                    if e["detail"]["reason"] == "handoff-inflight"]
        assert len(inflight) == 2
    finally:
        release.set()
        _join_workers()
    assert PID not in idle_advance._HANDOFF_INFLIGHT


def test_handoff_create_run_names_run(tmp_path):
    """SIMULATION R1 (+ P-EXEC-01): the handed-off create_run seam creates the run
    exactly as given and emits ONE typed program_advance_handed_off naming it."""
    ledger = EventLedger(tmp_path / "events.jsonl")
    seen: list[tuple] = []

    def _fake_create(engine, runner, **kw):
        seen.append((engine, runner, kw))
        return "run-xyz"

    create = idle_advance._handoff_create_run(ledger, "prog-1", create_run=_fake_create)
    assert create("eng", "rnr", plane_issue_id="iss-1", need="n") == "run-xyz"
    assert seen == [("eng", "rnr", {"plane_issue_id": "iss-1", "need": "n"})]
    events = _kinds(ledger, event_program_advance_handed_off)
    assert len(events) == 1
    assert events[0]["detail"] == {"program_id": "prog-1", "issue_id": "iss-1",
                                   "run_id": "run-xyz", "handoff": "nonblocking"}


def test_knob_on_production_launch_threads_handoff_create_run(tmp_path, monkeypatch):
    """SIMULATION R1 (+ P-EXEC-01): knob on with the production launch path, the
    runner_launch call carries the handed-off create_run seam and the drive is
    dispatched exactly once."""
    _knob_on(monkeypatch)
    engine, plane, issue_a = _program(tmp_path)
    ledger = EventLedger(tmp_path / "events.jsonl")
    captured: list[dict] = []
    calls: list[str] = []

    def _fake_runner_launch(engine, runner, **kw):
        captured.append(kw)
        return _success_launch(calls)

    monkeypatch.setattr(idle_advance, "runner_launch", _fake_runner_launch)
    idle_advance.advance_idle_programs(engine, None, plane, ledger=ledger,
                                       restart_pending=lambda: False, spawn=_sync_spawn)
    assert len(captured) == 1 and "create_run" in captured[0]
    assert len(_kinds(ledger, event_program_advance_dispatched)) == 1
    assert calls == [issue_a.id]
    assert PID not in idle_advance._HANDOFF_INFLIGHT


def test_knob_off_regression_lock_inline_unchanged(tmp_path, monkeypatch):
    """SIMULATION R1 (+ P-EXEC-01) regression lock: knob off, runner_launch gets
    exactly today's kwargs, program_tick_drive runs on the calling thread, the spawn
    seam is never used and no program_advance_* event is emitted."""
    monkeypatch.setenv("PROGRAM_ADVANCE_NONBLOCKING", "false")
    reset_config()
    engine, plane, issue_a = _program(tmp_path)
    ledger = EventLedger(tmp_path / "events.jsonl")
    captured: list[tuple] = []
    calls: list[str] = []
    drive_threads: list[threading.Thread] = []
    spawned: list[str] = []

    def _fake_runner_launch(*args, **kw):
        captured.append((args, kw))
        return _success_launch(calls)

    real_drive = idle_advance.program_tick_drive

    def _recording_drive(*a, **kw):
        drive_threads.append(threading.current_thread())
        return real_drive(*a, **kw)

    monkeypatch.setattr(idle_advance, "runner_launch", _fake_runner_launch)
    monkeypatch.setattr(idle_advance, "program_tick_drive", _recording_drive)
    idle_advance.advance_idle_programs(
        engine, None, plane, ledger=ledger, restart_pending=lambda: False,
        spawn=lambda name, fn: spawned.append(name))

    assert len(captured) == 1
    assert set(captured[0][1]) == {"user_id", "repo_url", "now", "program_id", "run_brief"}
    assert drive_threads == [threading.current_thread()]
    assert spawned == []
    assert not [e for e in ledger.read() if e["kind"].startswith("program_advance_")]
    ticks = _kinds(ledger, event_program_idle_tick)
    assert len(ticks) == 1
    assert ticks[0]["detail"]["reason"] == "advanced"
    assert ticks[0]["detail"]["launched"] == [issue_a.id]


def test_unset_knob_hands_drive_to_worker(tmp_path, monkeypatch):
    """SIMULATION R1 (+ P-EXEC-01): with PROGRAM_ADVANCE_NONBLOCKING unset the drive is handed to a worker via the spawn seam."""
    engine, plane, _ = _program(tmp_path)
    ledger = EventLedger(tmp_path / "events.jsonl")
    spawned: list[str] = []
    drives: list[int] = []
    monkeypatch.setattr(idle_advance, "program_tick_drive", lambda *a, **kw: drives.append(1))
    idle_advance.advance_idle_programs(
        engine, None, plane, ledger=ledger, restart_pending=lambda: False,
        launch_factory=lambda *a: _success_launch([]),
        spawn=lambda name, fn: spawned.append(name))
    assert spawned == [f"{idle_advance._HANDOFF_WORKER_PREFIX}{PID}"]
    assert drives == []
    assert len(_kinds(ledger, event_program_advance_dispatched)) == 1


def test_switch_reader_defaults_on(monkeypatch):
    """SIMULATION R1: the reader is default-on; blank/true is on, false/0/no/off (any case, padded) is off."""
    monkeypatch.delenv("PROGRAM_ADVANCE_NONBLOCKING", raising=False)
    assert Config().program_advance_nonblocking is True
    for raw, want in (("", True), ("true", True), ("false", False), ("0", False),
                      ("no", False), ("off", False), (" OFF ", False)):
        monkeypatch.setenv("PROGRAM_ADVANCE_NONBLOCKING", raw)
        assert Config().program_advance_nonblocking is want, raw


def test_spawn_failure_releases_slot_typed(tmp_path, monkeypatch):
    """SIMULATION R1 (+ P-EXEC-01): a refused worker start releases the in-flight slot
    and lands a typed handoff-spawn-failed idle tick — never a silent drop."""
    _knob_on(monkeypatch)
    engine, plane, _ = _program(tmp_path)
    ledger = EventLedger(tmp_path / "events.jsonl")
    calls: list[str] = []

    def _refuse(name, fn):
        raise RuntimeError("can't start new thread")

    idle_advance.advance_idle_programs(
        engine, None, plane, ledger=ledger, restart_pending=lambda: False,
        launch_factory=lambda *a: _success_launch(calls), spawn=_refuse)
    failed = [e for e in _kinds(ledger, event_program_idle_tick)
              if e["detail"]["reason"] == "handoff-spawn-failed"]
    assert len(failed) == 1
    assert failed[0]["detail"]["exc"] == "RuntimeError"
    assert PID not in idle_advance._HANDOFF_INFLIGHT
    assert calls == []
