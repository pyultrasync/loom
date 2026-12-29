import pytest
from sqlmodel import Session

from loom.core.events import EventLedger, event_program_node_resumed
from loom.plan.contracts import IssueSpec, ProgramBrief, ProgramPlan
from loom.plan.edges import upsert_program_node
from loom.plan.executor import LaunchOutcome, program_tick_drive
from loom.plan.persist import persist_plan
from loom.plane.schemas import IssueUpdate
from loom.storage import RunStatus, init_db, make_engine
from tests.fakes.plane import FakePlane

pytestmark = pytest.mark.unit


def _issue(title: str) -> IssueSpec:
    return IssueSpec(
        title=title, need=f"need-{title}", complexity="standard", model_hint="haiku",
        priority="none", acceptance=[f"acc-{title}"], estimate_pts=1, scope_tag="s",
    )


def _env():
    engine = make_engine("sqlite:///:memory:")
    init_db(engine)
    return engine, FakePlane()


def _persist(plane, engine, titles, edges):
    plan = ProgramPlan(
        brief=ProgramBrief(goal="g", config_answers={"program": "g"}),
        issues=[_issue(t) for t in titles], edges=edges,
    )
    res = persist_plan(plan, plane, engine)
    return res.program_id, res.issue_ids


def _stamp(engine, pid, issue_id, status):
    with Session(engine) as s:
        upsert_program_node(
            s, program_id=pid, issue_id=issue_id, need="", status=status.value, pr_url=""
        )


def _state_id(plane, pid, name):
    return next(s.id for s in plane.list_states(pid).results if s.name == name)


class RecordingLauncher:
    def __init__(self):
        self.calls: list[str] = []

    def __call__(self, issue_id, name, brief_html):
        self.calls.append(issue_id)
        return LaunchOutcome(issue_id=issue_id, success=True)


@pytest.mark.unit
def test_resume_starts_at_last_verified_node_and_emits_event(tmp_path):
    """program-node-resume (SIMULATION P-EXEC resume): A->B->C with A,B verified (done);
    the tick launches ONLY C — verified nodes are never re-executed — and emits
    event_program_node_resumed naming C's verified blocker B and the verified set."""
    engine, plane = _env()
    pid, (a, b, c) = _persist(plane, engine, ["A", "B", "C"], [(0, 1), (1, 2)])
    for node in (a, b):
        _stamp(engine, pid, node, RunStatus.done)
        plane.update_issue(pid, node, IssueUpdate(state=_state_id(plane, pid, "Done")))

    ledger = EventLedger(tmp_path / "events.jsonl")
    launch = RecordingLauncher()
    result = program_tick_drive(engine, plane, pid, launch=launch, ledger=ledger)

    assert launch.calls == [c]
    assert a not in launch.calls and b not in launch.calls
    assert result.launched == [c]
    resumes = [e for e in ledger.read() if e["kind"] == event_program_node_resumed]
    assert len(resumes) == 1
    assert resumes[0]["detail"]["issue_id"] == c
    assert resumes[0]["detail"]["verified_blockers"] == [b]
    assert resumes[0]["detail"]["resumed_from"] == sorted([a, b])


@pytest.mark.unit
def test_fresh_root_launch_emits_no_resume_event(tmp_path):
    """program-node-resume: launching a DAG root (no verified blocker) is a from-scratch
    start, not a resume — no event_program_node_resumed is emitted."""
    engine, plane = _env()
    pid, (a, _b) = _persist(plane, engine, ["A", "B"], [(0, 1)])

    ledger = EventLedger(tmp_path / "events.jsonl")
    launch = RecordingLauncher()
    program_tick_drive(engine, plane, pid, launch=launch, ledger=ledger)

    assert launch.calls == [a]
    resumes = [e for e in ledger.read() if e["kind"] == event_program_node_resumed]
    assert resumes == []
