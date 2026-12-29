import pytest
from sqlmodel import Session

from loom.core.events import (
    EventLedger,
    event_program_node_skipped_verified,
    event_program_resume_from_verified,
)
from loom.plan.contracts import IssueSpec, ProgramBrief, ProgramPlan
from loom.plan.edges import upsert_program_node
from loom.plan.executor import LaunchOutcome, program_tick_drive
from loom.plan.persist import persist_plan
from loom.plane.schemas import IssueUpdate
from loom.storage import RunStatus, init_db, make_engine
from tests.fakes.plane import FakePlane


def _issue(title):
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


class Recording:
    def __init__(self):
        self.calls = []

    def __call__(self, issue_id, name, brief_html):
        self.calls.append(issue_id)
        return LaunchOutcome(issue_id=issue_id, success=True, severity="LOW")


@pytest.mark.unit
def test_resume_skips_verified_nodes_and_launches_only_remaining(tmp_path):
    """resume-program-from-verified-node (SIMULATION.md program-resume): a program
    interrupted after 2 verified nodes resumes and launches ONLY the remaining ready
    node, re-executing none of the verified ones, with typed resume + skip events."""
    engine, plane = _env()
    pid, (a, b, c) = _persist(plane, engine, ["A", "B", "C"], [(0, 1), (1, 2)])
    done = _state_id(plane, pid, "Done")
    for verified in (a, b):
        _stamp(engine, pid, verified, RunStatus.done)
        plane.update_issue(pid, verified, IssueUpdate(state=done))
    ledger = EventLedger(tmp_path / "events.jsonl")
    launch = Recording()

    result = program_tick_drive(engine, plane, pid, launch=launch, ledger=ledger)

    assert launch.calls == [c]
    assert a not in launch.calls and b not in launch.calls
    assert result.launched == [c]
    records = ledger.read()
    resume = [r for r in records if r["kind"] == event_program_resume_from_verified]
    assert len(resume) == 1
    assert set(resume[0]["detail"]["skipped_verified_ids"]) == {a, b}
    assert resume[0]["detail"]["launch_candidates"] == [c]
    skipped = {
        r["run_id"] for r in records
        if r["kind"] == event_program_node_skipped_verified
    }
    assert skipped == {a, b}


@pytest.mark.unit
def test_no_resume_event_when_no_verified_nodes(tmp_path):
    """resume-program-from-verified-node: a fresh (never-interrupted) program with no
    verified node emits NO resume event — the resume path is scoped to genuine resumes."""
    engine, plane = _env()
    pid, (_a, _b) = _persist(plane, engine, ["A", "B"], [(0, 1)])
    ledger = EventLedger(tmp_path / "events.jsonl")

    program_tick_drive(engine, plane, pid, launch=Recording(), ledger=ledger)

    kinds = {r["kind"] for r in ledger.read()}
    assert event_program_resume_from_verified not in kinds
    assert event_program_node_skipped_verified not in kinds
