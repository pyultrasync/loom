"""Hermetic unit tests for loom.plan.idle_advance.advance_idle_programs and the
reconciler_loop->advance wiring. SIMULATION program-execution matrix IDs are
cited in each docstring."""
from __future__ import annotations

import threading

import pytest
from sqlmodel import Session as DBSession

from loom.config import reset_config
from loom.core.events import EventLedger, event_program_idle_tick
from loom.plan.edges import Edge, add_edge, set_hold
from loom.plan.executor import LaunchOutcome
from loom.plan.idle_advance import advance_idle_programs
from loom.plane.schemas import IssueCreate, ProjectCreate
from loom.storage import Run, RunStatus, init_db, make_engine
from tests.fakes.plane import FakePlane

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _blocking_advance(monkeypatch):
    """P-EXEC-06: pin PROGRAM_ADVANCE_NONBLOCKING off (now default-on) -- these tests
    assert the inline, blocking program drive."""
    monkeypatch.setenv("PROGRAM_ADVANCE_NONBLOCKING", "false")
    reset_config()
    yield
    reset_config()


def _engine(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path}/loom.db")
    init_db(engine)
    return engine


def _seed_plane_with_two_issues(plane: FakePlane, program_id: str):
    """Create a Plane project (id=program_id) with two issues A (root) blocking B."""
    project = plane.create_project(ProjectCreate(name=f"P{program_id[:4].upper()}", identifier="TST"))
    # We need the project id to be program_id so program_tick_drive finds the right project.
    # FakePlane assigns a random id; instead we override by using a pre-keyed fake project.
    # Work around: patch the project dict to move it under program_id.
    plane._projects[program_id] = plane._projects.pop(project.id)
    plane._states[program_id] = plane._states.pop(project.id)
    plane._issues[program_id] = plane._issues.pop(project.id)
    plane._projects[program_id].id = program_id

    issue_a = plane.create_issue(program_id, IssueCreate(name="Issue A", description_html="<p>a</p>"))
    issue_b = plane.create_issue(program_id, IssueCreate(name="Issue B", description_html="<p>b</p>"))
    return issue_a, issue_b


def _add_program_run(engine, program_id: str, user_id: str = "u1",
                     repo_url: str = "https://github.com/org/repo",
                     brief: dict | None = None) -> None:
    with DBSession(engine) as s:
        run = Run(
            user_id=user_id,
            program_id=program_id,
            repo_url=repo_url,
            brief=brief,
            updated_ts=1.0,
            status=RunStatus.queued,
        )
        s.add(run)
        s.commit()


def _add_program_source(engine, program_id, *, repo="https://github.com/org/repo",
                        program="prog", user_id="u1"):
    from loom.plan.contracts import ProgramBrief
    from loom.plan.edges import set_program_source
    brief = ProgramBrief(goal="g", config_answers={"program": program,
                                                   "user_id": user_id, "repo": repo})
    with DBSession(engine) as s:
        set_program_source(s, program_id=program_id, repo=repo,
                           brief_json=brief.model_dump_json())


@pytest.mark.unit
def test_program_advance_ready_predicate(tmp_path):
    """SIMULATION P-EXEC-05: direct predicate matrix for program_advance_ready.
    approved+unheld=True; unapproved=False; approved+held=False; unapproved+held=False."""
    from loom.plan.edges import program_advance_ready, set_hold

    engine = _engine(tmp_path)
    _add_program_source(engine, "pid-ok")
    _add_program_source(engine, "pid-held")
    with DBSession(engine) as s:
        set_hold(s, program_id="pid-held", reason="test hold")

    with DBSession(engine) as s:
        assert program_advance_ready(s, "pid-ok") is True
        assert program_advance_ready(s, "pid-unapproved") is False
        assert program_advance_ready(s, "pid-held") is False


@pytest.mark.unit
def test_idle_advance_selects_approved_unheld_skips_held_and_unapproved(tmp_path, monkeypatch):
    """SIMULATION P-EXEC-06: advance_idle_programs advances only approved+unheld programs;
    a held program with a ProgramSource is skipped; a program with no ProgramSource is
    never enumerated and never launched."""
    monkeypatch.setenv("LOOM_PROGRAM_LEASE_DIR", str(tmp_path / "leases"))
    from loom.plan.edges import program_advance_ready, set_hold

    pid_ok = "prog-ok"
    pid_held = "prog-held"

    engine = _engine(tmp_path)
    plane = FakePlane()

    issue_a_ok, issue_b_ok = _seed_plane_with_two_issues(plane, pid_ok)
    # pid_held is skipped by program_advance_ready before any plane access, so we
    # seed its edges with fixed IDs rather than calling _seed_plane_with_two_issues
    # (which would collide on the hardcoded "TST" identifier).

    with DBSession(engine) as s:
        add_edge(s, Edge(program_id=pid_ok, from_issue_id=issue_a_ok.id,
                         to_issue_id=issue_b_ok.id))
        add_edge(s, Edge(program_id=pid_held, from_issue_id="held-issue-a",
                         to_issue_id="held-issue-b"))
    _add_program_source(engine, pid_ok)
    _add_program_source(engine, pid_held)
    with DBSession(engine) as s:
        set_hold(s, program_id=pid_held, reason="operator hold")

    with DBSession(engine) as s:
        assert program_advance_ready(s, "pid-unapproved") is False

    ledger = EventLedger(tmp_path / "events.jsonl")
    calls: list[str] = []
    advance_idle_programs(
        engine, runner=None, plane=plane,
        ledger=ledger,
        launch_factory=_make_launch_factory(calls),
    )

    assert calls == [issue_a_ok.id], f"only pid_ok root issue expected, got {calls}"
    advanced = [e for e in _events_of_kind(ledger, event_program_idle_tick)
                if e["detail"].get("reason") == "advanced"]
    assert len(advanced) == 1
    assert advanced[0]["detail"]["program_id"] == pid_ok


def _make_launch_factory(calls: list):
    """Return a launch_factory(pid, uid, url, brief) -> Launch callable.
    Each launch call appends the issue_id to `calls` and returns success."""
    def _launch_factory(program_id, user_id, repo_url, brief):
        def _launch(issue_id: str, name: str, brief_html: str) -> LaunchOutcome:
            calls.append(issue_id)
            return LaunchOutcome(issue_id=issue_id, success=True)
        return _launch
    return _launch_factory


def _events_of_kind(ledger: EventLedger, kind: str) -> list[dict]:
    return [e for e in ledger.read() if e["kind"] == kind]


@pytest.mark.unit
def test_idle_advance_launches_unheld_program_ready_issue(tmp_path, monkeypatch):
    """SIMULATION P-EXEC-01: one unheld program with a ready root issue is advanced
    exactly once; the event ledger records reason='advanced' with the launched id."""
    monkeypatch.setenv("LOOM_PROGRAM_LEASE_DIR", str(tmp_path / "leases"))

    program_id = "prog-001"
    engine = _engine(tmp_path)
    plane = FakePlane()
    issue_a, issue_b = _seed_plane_with_two_issues(plane, program_id)

    with DBSession(engine) as s:
        # A blocks B: A is the root and will be ready; B is blocked by A.
        add_edge(s, Edge(program_id=program_id, from_issue_id=issue_a.id,
                         to_issue_id=issue_b.id))
    _add_program_source(engine, program_id)

    ledger = EventLedger(tmp_path / "events.jsonl")
    calls: list[str] = []
    advance_idle_programs(
        engine, runner=None, plane=plane,
        ledger=ledger,
        launch_factory=_make_launch_factory(calls),
    )

    assert calls == [issue_a.id], f"expected only issue A launched, got {calls}"
    tick_events = _events_of_kind(ledger, event_program_idle_tick)
    assert len(tick_events) == 1
    ev = tick_events[0]
    assert ev["detail"]["reason"] == "advanced"
    assert ev["detail"]["launched"] == [issue_a.id]
    assert ev["detail"]["program_id"] == program_id


@pytest.mark.unit
def test_idle_advance_skips_held_program(tmp_path, monkeypatch):
    """SIMULATION P-EXEC-02: a held program emits no event and the launch seam
    is never called — operator hold is honoured by the idle advance loop."""
    monkeypatch.setenv("LOOM_PROGRAM_LEASE_DIR", str(tmp_path / "leases"))

    program_id = "prog-002"
    engine = _engine(tmp_path)
    plane = FakePlane()
    issue_a, issue_b = _seed_plane_with_two_issues(plane, program_id)

    with DBSession(engine) as s:
        add_edge(s, Edge(program_id=program_id, from_issue_id=issue_a.id,
                         to_issue_id=issue_b.id))
        set_hold(s, program_id=program_id, reason="operator paged on 092fd644")
    _add_program_source(engine, program_id)

    ledger = EventLedger(tmp_path / "events.jsonl")
    calls: list[str] = []
    advance_idle_programs(
        engine, runner=None, plane=plane,
        ledger=ledger,
        launch_factory=_make_launch_factory(calls),
    )

    assert calls == [], "launch factory must not be called for a held program"
    advanced_events = [e for e in _events_of_kind(ledger, event_program_idle_tick)
                       if e["detail"].get("reason") == "advanced"]
    assert advanced_events == [], "no reason='advanced' event for a held program"


@pytest.mark.unit
def test_idle_advance_refuses_submit_while_kickstart_pending(tmp_path, monkeypatch):
    """SIMULATION P-EXEC-06: with a self-deploy restart pending, the idle-advance
    driver refuses to submit — the launch seam never fires and a typed
    driver_submit_skipped_kickstart_pending event names the declined program; with
    no restart pending the same program advances and the launch seam fires."""
    monkeypatch.setenv("LOOM_PROGRAM_LEASE_DIR", str(tmp_path / "leases"))
    from loom.core.events import event_driver_submit_skipped_kickstart_pending

    program_id = "prog-kick"
    engine = _engine(tmp_path)
    plane = FakePlane()
    issue_a, issue_b = _seed_plane_with_two_issues(plane, program_id)
    with DBSession(engine) as s:
        add_edge(s, Edge(program_id=program_id, from_issue_id=issue_a.id,
                         to_issue_id=issue_b.id))
    _add_program_source(engine, program_id)

    # kickstart pending -> refuse: no launch, one typed skip naming the program.
    ledger = EventLedger(tmp_path / "events-pending.jsonl")
    calls: list[str] = []
    advance_idle_programs(
        engine, runner=None, plane=plane, ledger=ledger,
        launch_factory=_make_launch_factory(calls),
        restart_pending=lambda: True,
    )
    assert calls == [], "no submit while a self-deploy kickstart is pending"
    skips = _events_of_kind(ledger, event_driver_submit_skipped_kickstart_pending)
    assert len(skips) == 1
    assert skips[0]["detail"]["program_id"] == program_id
    assert skips[0]["detail"]["reason"] == "self-deploy-restart-pending"
    assert _events_of_kind(ledger, event_program_idle_tick) == [], \
        "a refused submit emits no advanced idle-tick"

    # no kickstart pending -> the same program advances and the launch seam fires.
    ledger2 = EventLedger(tmp_path / "events-clear.jsonl")
    calls2: list[str] = []
    advance_idle_programs(
        engine, runner=None, plane=plane, ledger=ledger2,
        launch_factory=_make_launch_factory(calls2),
        restart_pending=lambda: False,
    )
    assert calls2 == [issue_a.id], "the same program advances when no restart is pending"
    assert _events_of_kind(ledger2, event_driver_submit_skipped_kickstart_pending) == []


@pytest.mark.unit
def test_idle_advance_no_repo_emits_typed_event(tmp_path, monkeypatch):
    """SIMULATION P-EXEC-03: a program whose Run rows carry no repo_url emits a
    typed event_program_idle_tick with reason='no-repo'; the launch seam is never
    called (no bare silent skip)."""
    monkeypatch.setenv("LOOM_PROGRAM_LEASE_DIR", str(tmp_path / "leases"))

    program_id = "prog-003"
    engine = _engine(tmp_path)
    plane = FakePlane()

    # Seed a ProgramSource with empty repo — list_program_sources will find this program.
    _add_program_source(engine, program_id, repo="")

    ledger = EventLedger(tmp_path / "events.jsonl")
    calls: list[str] = []
    advance_idle_programs(
        engine, runner=None, plane=plane,
        ledger=ledger,
        launch_factory=_make_launch_factory(calls),
    )

    assert calls == [], "launch factory must not be called when repo_url is absent"
    tick_events = _events_of_kind(ledger, event_program_idle_tick)
    assert len(tick_events) == 1
    ev = tick_events[0]
    assert ev["detail"]["reason"] == "no-repo"
    assert ev["detail"]["program_id"] == program_id
    assert ev["detail"]["launched"] == []


@pytest.mark.unit
def test_reconciler_loop_calls_idle_advance(tmp_path, monkeypatch):
    """SIMULATION P-EXEC-04 (LOOP-WIRING REGRESSION): reconciler_loop._loop must
    call advance_idle_programs exactly once per tick. This test FAILS if the
    loop->advance call is removed from loom/server/app.py."""
    import loom.plan.idle_advance
    from loom.core import reconciler as _reconciler
    from loom.server.app import reconciler_loop

    advance_calls: list = []
    done = threading.Event()

    def fake_advance(engine, runner, plane, **kw):
        advance_calls.append(1)
        if len(advance_calls) >= 2:
            done.set()

    monkeypatch.setattr(loom.plan.idle_advance, "advance_idle_programs", fake_advance)
    monkeypatch.setattr(_reconciler, "tick", lambda *a, **kw: None)

    start = reconciler_loop("eng", "run", "plane",
                            interval_sec=0.0, sleep=lambda s: None, max_ticks=2)
    start()
    assert done.wait(timeout=5.0), "advance_idle_programs was not called within timeout"
    assert len(advance_calls) == 2, (
        f"expected advance_idle_programs called 2 times (max_ticks), got {len(advance_calls)}"
    )
