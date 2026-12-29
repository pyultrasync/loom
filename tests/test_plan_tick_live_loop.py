"""Hermetic unit tests for program_tick_drive (live-tick caller) and the
`tick` CLI command. SIMULATION nearest matrix row: scenario 5 (wave/DAG composition).
"""
from __future__ import annotations

import pytest
from sqlmodel import Session

from loom.core.events import (
    EventLedger,
    event_program_tick_skip_launched,
    event_program_tick_skip_live_run,
)
from loom.plan.__main__ import main
from loom.plan.contracts import IssueSpec, ProgramBrief, ProgramPlan
from loom.plan.edges import list_program_nodes, upsert_program_node
from loom.plan.executor import LaunchOutcome, program_tick_drive
from loom.plan.persist import persist_plan
from loom.storage import Run, RunStatus, init_db, make_engine
from tests.fakes.plane import FakePlane

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _lease_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("LOOM_PROGRAM_LEASE_DIR", str(tmp_path / "leases"))


def _issue(t: str) -> IssueSpec:
    return IssueSpec(
        title=t, need=f"need-{t}", complexity="standard", model_hint="haiku",
        priority="none", acceptance=[f"acc-{t}"], estimate_pts=1, scope_tag="s",
    )


def _env():
    engine = make_engine("sqlite:///:memory:")
    init_db(engine)
    return engine, FakePlane()


def _diamond(engine, plane):
    plan = ProgramPlan(
        brief=ProgramBrief(goal="g", config_answers={"program": "g"}),
        issues=[_issue("A"), _issue("B"), _issue("C"), _issue("D")],
        edges=[(0, 1), (0, 2), (1, 3), (2, 3)],
    )
    res = persist_plan(plan, plane, engine)
    return res.program_id, res.issue_ids


class _Recorder:
    def __init__(self, outcomes=None):
        self.outcomes = outcomes or {}
        self.calls: list[str] = []

    def __call__(self, issue_id: str, name: str, brief_html: str) -> LaunchOutcome:
        self.calls.append(issue_id)
        success = self.outcomes.get(issue_id, True)
        return LaunchOutcome(issue_id=issue_id, success=success, run_id=f"run-{issue_id}")


def test_tick_launches_ready_and_writes_terminal_to_board():
    """SIMULATION scenario 5: single tick on a fresh diamond launches only the root
    (A), writes RunStatus.done to the program_nodes row, and moves the Plane issue
    into the completed state group."""
    engine, plane = _env()
    pid, ids = _diamond(engine, plane)
    L = _Recorder()

    res = program_tick_drive(engine, plane, pid, launch=L)

    assert res.launched == [ids[0]]
    assert res.succeeded == [ids[0]]

    # Plane board: A's issue should be in the 'completed' state group
    states = {s.id: s for s in plane.list_states(pid).results}
    issue_a = plane.get_issue(pid, ids[0])
    assert states[issue_a.state].group == "completed"

    # program_nodes row: A stamped as done
    with Session(engine) as s:
        rows = {n.issue_id: n.status for n in list_program_nodes(s, pid)}
    assert rows[ids[0]] == RunStatus.done.value


def test_second_tick_does_not_relaunch_same_issue():
    """SIMULATION scenario 5: A is launched exactly once across two consecutive ticks;
    the second tick advances to a dependent (B or C) rather than relaunching A."""
    engine, plane = _env()
    pid, ids = _diamond(engine, plane)
    L = _Recorder()

    program_tick_drive(engine, plane, pid, launch=L)
    assert L.calls == [ids[0]]

    program_tick_drive(engine, plane, pid, launch=L)
    # A must not appear a second time
    assert L.calls.count(ids[0]) == 1
    # second tick launched at least one dependent
    assert len(L.calls) == 2


def test_tick_skips_inflight_issue_with_typed_event(tmp_path):
    """SIMULATION scenario 5: when A's program_nodes row is already RunStatus.running
    (in-flight), program_tick_drive skips it (no re-launch), emits the typed
    event_program_tick_skip_launched, and reports launched==[]."""
    engine, plane = _env()
    pid, ids = _diamond(engine, plane)
    a = ids[0]

    with Session(engine) as s:
        upsert_program_node(
            s, program_id=pid, issue_id=a,
            need="need-A", status=RunStatus.running.value, pr_url="",
        )

    ledger = EventLedger(tmp_path / "events.jsonl")
    L = _Recorder()

    res = program_tick_drive(engine, plane, pid, launch=L, ledger=ledger)

    assert L.calls == []
    assert res.launched == []
    kinds = [e["kind"] for e in ledger.read()]
    assert event_program_tick_skip_launched in kinds


def test_tick_cli_drives_one_program(tmp_path):
    """SIMULATION scenario 5: `loom.plan tick --program <id> --brief <path>` returns
    exit code 0 and launches exactly the root issue of a fresh diamond."""
    engine, plane = _env()
    pid, ids = _diamond(engine, plane)

    brief_path = tmp_path / "brief.json"
    brief_path.write_text(
        ProgramBrief(
            goal="g",
            config_answers={"program": "g", "repo": "https://example.com/r", "user_id": "u"},
        ).model_dump_json()
    )

    L = _Recorder()

    class _FakeRunner:
        def submit(self, *a, **k):
            pass

    code = main(
        ["tick", "--program", pid, "--brief", str(brief_path)],
        engine=engine,
        plane_client=plane,
        runner=_FakeRunner(),
        launch=L,
        ledger=EventLedger(tmp_path / "ev.jsonl"),
    )

    assert code == 0
    assert L.calls == [ids[0]]


def _add_run(engine, *, run_id, program_id, issue_id, status, pgid=None):
    with Session(engine) as s:
        s.add(Run(run_id=run_id, user_id="u", need="n", repo_url="r", status=status,
                  pgid=pgid, program_id=program_id, plane_issue_id=issue_id))
        s.commit()


def test_tick_never_double_launches_node_with_live_run(tmp_path):
    """2026-09-07 19:42 double launch: A's owning run is RESUMING (server restart
    re-claim) with a live pgid while its program_nodes row does not say so. The tick
    must NOT launch a second run for A; it emits event_program_tick_skip_live_run
    naming the owning run, and launches nothing."""
    engine, plane = _env()
    pid, ids = _diamond(engine, plane)
    a = ids[0]
    _add_run(engine, run_id="owner", program_id=pid, issue_id=a,
             status=RunStatus.resuming, pgid=4242)
    ledger = EventLedger(tmp_path / "events.jsonl")
    L = _Recorder()

    res = program_tick_drive(engine, plane, pid, launch=L, ledger=ledger)

    assert L.calls == []
    assert res.launched == []
    skips = [e for e in ledger.read() if e["kind"] == event_program_tick_skip_live_run]
    assert len(skips) == 1
    assert skips[0]["run_id"] == "owner"
    assert skips[0]["detail"] == {"program_id": pid, "issue_id": a, "run_id": "owner",
                                  "run_status": "resuming", "pgid": 4242}


def test_tick_skips_node_mirrored_as_resuming(tmp_path):
    """The off-loop nodes-writer mirrors the owning run's status verbatim; a
    program_nodes row reading 'resuming' (or awaiting_approval / resource_paused) is
    in flight and is skipped with the existing typed skip event, never relaunched."""
    engine, plane = _env()
    pid, ids = _diamond(engine, plane)
    a = ids[0]
    with Session(engine) as s:
        upsert_program_node(s, program_id=pid, issue_id=a, need="need-A",
                            status=RunStatus.resuming.value, pr_url="")
    ledger = EventLedger(tmp_path / "events.jsonl")
    L = _Recorder()
    res = program_tick_drive(engine, plane, pid, launch=L, ledger=ledger)
    assert L.calls == [] and res.launched == []
    assert event_program_tick_skip_launched in [e["kind"] for e in ledger.read()]


def test_tick_launches_node_whose_only_run_is_terminal_cancelled(tmp_path):
    """A cancelled (withdrawn) run does not own its node: the tick launches A."""
    engine, plane = _env()
    pid, ids = _diamond(engine, plane)
    _add_run(engine, run_id="old", program_id=pid, issue_id=ids[0],
             status=RunStatus.cancelled)
    L = _Recorder()
    res = program_tick_drive(engine, plane, pid, launch=L)
    assert res.launched == [ids[0]]
