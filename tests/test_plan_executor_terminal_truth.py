"""Terminal-truth ordering tests for the program executor.

Incident: program 092fd644, node 571bc820 — a best-effort Plane reconcile on
failure raised PlaneAPIError and masked the node failure, leaving the node in
the completed group instead of cancelled. Plan-slug: plane-terminal-truth-ordering.

These tests assert the invariant: the completed-group ('Done') write is
reachable ONLY after a terminal-success outcome, and a failure can NEVER leave
a node in the completed group regardless of what the Plane API does during the
failure-revert write.
"""

import pytest

from loom.plan.contracts import IssueSpec, ProgramBrief, ProgramPlan
from loom.plan.executor import LaunchOutcome, execute_program
from loom.plan.persist import persist_plan
from loom.plane.schemas import IssueUpdate, PlaneAPIError
from loom.storage import init_db, make_engine
from tests.fakes.plane import FakePlane

pytestmark = pytest.mark.unit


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


def _make_env():
    engine = make_engine("sqlite:///:memory:")
    init_db(engine)
    plane = FakePlane()
    return engine, plane


def _make_recording_env():
    engine = make_engine("sqlite:///:memory:")
    init_db(engine)
    plane = _RecordingPlane()
    return engine, plane


class FakeLauncher:
    def __init__(self, outcomes: dict):
        self.outcomes = outcomes
        self.calls: list[str] = []

    def __call__(self, issue_id: str, name: str, brief_html: str) -> LaunchOutcome:
        self.calls.append(issue_id)
        success, severity = self.outcomes.get(issue_id, (True, "LOW"))
        return LaunchOutcome(
            issue_id=issue_id,
            success=success,
            severity=severity,
            detail="" if success else "boom",
        )


class _RecordingPlane(FakePlane):
    """FakePlane subclass that records (issue_id, group) for every update_issue call.

    Allows tests to assert completed-group writes by GROUP, not by raw state name.
    """

    def __init__(self) -> None:
        self.group_writes: list[tuple[str, str]] = []
        super().__init__()

    def update_issue(self, project_id: str, issue_id: str, payload: IssueUpdate):
        if payload.state is not None:
            group = self._states[project_id][payload.state].group
            self.group_writes.append((issue_id, group))
        return super().update_issue(project_id, issue_id, payload)


def test_success_writes_completed_group_exactly_once_at_terminal_site():
    """SIMULATION nearest matrix row: plane-terminal-truth-ordering.

    2-node A->B chain; all launches succeed. Each node must have exactly one
    completed-group write, and both issues must end in the 'Done' state.
    """
    engine, plane = _make_recording_env()
    plan = ProgramPlan(
        brief=ProgramBrief(goal="g", config_answers={"program": "g"}),
        issues=[_issue("A"), _issue("B")],
        edges=[(0, 1)],
    )
    res_p = persist_plan(plan, plane, engine)
    pid, (a, b) = res_p.program_id, res_p.issue_ids

    L = FakeLauncher({})
    res = execute_program(engine, plane, pid, launch=L, escalate=lambda o: None)

    assert res.succeeded == [a, b]
    completed_writes = [w for w in plane.group_writes if w[1] == "completed"]
    assert len(completed_writes) == 2

    done_id = next(s.id for s in plane.list_states(pid).results if s.name == "Done")
    assert plane.get_issue(pid, a).state == done_id
    assert plane.get_issue(pid, b).state == done_id


def test_failed_run_never_leaves_completed_group():
    """SIMULATION nearest matrix row: plane-terminal-truth-ordering.

    2-node A->B chain; A fails (LOW). No completed-group write must appear,
    A's final Plane state must be in the 'cancelled' group, and res.failed == [A].
    """
    engine, plane = _make_recording_env()
    plan = ProgramPlan(
        brief=ProgramBrief(goal="g", config_answers={"program": "g"}),
        issues=[_issue("A"), _issue("B")],
        edges=[(0, 1)],
    )
    res_p = persist_plan(plan, plane, engine)
    pid, (a, _b) = res_p.program_id, res_p.issue_ids

    L = FakeLauncher({a: (False, "LOW")})
    res = execute_program(engine, plane, pid, launch=L, escalate=lambda o: None)

    assert res.failed == [a]
    assert not any(w[1] == "completed" for w in plane.group_writes)
    a_state_id = plane.get_issue(pid, a).state
    assert plane._states[pid][a_state_id].group == "cancelled"


def test_429_mid_update_records_failure_and_not_completed():
    """SIMULATION nearest matrix row: plane-terminal-truth-ordering.

    A->B chain; A fails (LOW). The Plane write for the Cancelled state raises
    PlaneAPIError(429). execute_program must NOT raise; the failure is the truth
    (res.failed == [A]); and A must NOT be in the completed group after swallowing
    the transient error (it stays in whatever group it was before the failed write).
    """

    class _ThrottlingPlane(_RecordingPlane):
        def update_issue(self, project_id: str, issue_id: str, payload: IssueUpdate):
            if (
                payload.state is not None
                and self._states[project_id][payload.state].name == "Cancelled"
            ):
                raise PlaneAPIError(429, "429 Too Many Requests", retry_after=30)
            return super().update_issue(project_id, issue_id, payload)

    engine = make_engine("sqlite:///:memory:")
    init_db(engine)
    plane = _ThrottlingPlane()

    plan = ProgramPlan(
        brief=ProgramBrief(goal="g", config_answers={"program": "g"}),
        issues=[_issue("A"), _issue("B")],
        edges=[(0, 1)],
    )
    res_p = persist_plan(plan, plane, engine)
    pid, (a, _b) = res_p.program_id, res_p.issue_ids

    L = FakeLauncher({a: (False, "LOW")})
    res = execute_program(engine, plane, pid, launch=L, escalate=lambda o: None)

    assert res.failed == [a]
    a_state_id = plane.get_issue(pid, a).state
    assert plane._states[pid][a_state_id].group != "completed"
