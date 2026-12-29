import pytest
from sqlmodel import Session

from loom.plan.contracts import IssueSpec, ProgramBrief, ProgramPlan
from loom.plan.edges import upsert_program_node
from loom.plan.executor import LaunchOutcome, execute_program, program_tick
from loom.plan.persist import persist_plan
from loom.plane.schemas import IssueUpdate
from loom.storage import RunStatus, init_db, make_engine
from tests.fakes.plane import FakePlane


def _issue(title: str) -> IssueSpec:
    return IssueSpec(
        title=title,
        need=f"need-{title}",
        complexity="standard",
        model_hint="haiku",
        priority="none",
        acceptance=[f"acc-{title}"],
        estimate_pts=1,
        scope_tag="s",
    )


def _env():
    engine = make_engine("sqlite:///:memory:")
    init_db(engine)
    return engine, FakePlane()


def _persist(plane, engine, titles, edges):
    plan = ProgramPlan(
        brief=ProgramBrief(goal="g", config_answers={"program": "g"}),
        issues=[_issue(t) for t in titles],
        edges=edges,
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


class RefusingLauncher:
    def __call__(self, issue_id, name, brief_html):
        return LaunchOutcome(
            issue_id=issue_id, success=False, severity="LOW", detail="gate refused"
        )


@pytest.mark.unit
def test_failed_node_holds_dependent_even_when_plane_state_diverged():
    """program-tick-failed-node-blocks-dependents (SIMULATION.md blocker-halt): A's run is
    FAILED but its Plane work-state has diverged to Done; the tick must treat FAILED as
    NOT-satisfied and withhold dependent B from the launch set (RED at HEAD)."""
    engine, plane = _env()
    pid, (a, b) = _persist(plane, engine, ["A", "B"], [(0, 1)])
    _stamp(engine, pid, a, RunStatus.failed)
    plane.update_issue(pid, a, IssueUpdate(state=_state_id(plane, pid, "Done")))

    result = program_tick(engine, plane, pid)

    assert b in result["blocked"]
    assert b not in result["launched"]


@pytest.mark.unit
def test_done_node_still_admits_its_dependent():
    """program-tick-failed-node-blocks-dependents (SIMULATION.md blocker-halt): a genuinely
    DONE upstream C releases its dependent D — D is launched and never blocked; the
    failed-blocker filter must not over-block."""
    engine, plane = _env()
    pid, (c, d) = _persist(plane, engine, ["C", "D"], [(0, 1)])
    _stamp(engine, pid, c, RunStatus.done)
    plane.update_issue(pid, c, IssueUpdate(state=_state_id(plane, pid, "Done")))

    result = program_tick(engine, plane, pid)

    assert d not in result["blocked"]
    assert d in result["launched"]


@pytest.mark.unit
def test_failed_and_done_upstreams_route_dependents_differently():
    """program-tick-failed-node-blocks-dependents (SIMULATION.md blocker-halt): in ONE DAG
    the FAILED upstream A holds dependent B (blocked, un-launched) while the DONE upstream
    C leaves dependent D released (not blocked)."""
    engine, plane = _env()
    pid, (a, b, c, d) = _persist(plane, engine, ["A", "B", "C", "D"], [(0, 1), (2, 3)])
    _stamp(engine, pid, a, RunStatus.failed)
    plane.update_issue(pid, a, IssueUpdate(state=_state_id(plane, pid, "Cancelled")))
    _stamp(engine, pid, c, RunStatus.done)
    plane.update_issue(pid, c, IssueUpdate(state=_state_id(plane, pid, "Done")))

    result = program_tick(engine, plane, pid)

    assert b in result["blocked"]
    assert b not in result["launched"]
    assert d not in result["blocked"]


@pytest.mark.unit
def test_run_ending_on_failure_event_does_not_release_dependent():
    """program-tick-failed-node-blocks-dependents (SIMULATION.md blocker-halt): a run driven
    to terminal failure through the launch seam (failure event -> RunStatus.failed) does
    not release its dependent — B stays blocked and un-launched on the next tick."""
    engine, plane = _env()
    pid, (_a, b) = _persist(plane, engine, ["A", "B"], [(0, 1)])

    execute_program(
        engine, plane, pid, launch=RefusingLauncher(), escalate=lambda o: None
    )

    result = program_tick(engine, plane, pid)

    assert b in result["blocked"]
    assert b not in result["launched"]
