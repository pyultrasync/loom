import pytest
from sqlmodel import Session

from loom.core.events import EventLedger, event_blocker_halted_dependents
from loom.plan.contracts import IssueSpec, ProgramBrief, ProgramPlan
from loom.plan.edges import list_program_nodes
from loom.plan.executor import LaunchOutcome, execute_program, program_tick
from loom.plan.persist import persist_plan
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


def _make_env():
    engine = make_engine("sqlite:///:memory:")
    init_db(engine)
    plane = FakePlane()
    return engine, plane


def _node_status(engine, pid, issue_id):
    with Session(engine) as s:
        return next(
            (n.status for n in list_program_nodes(s, pid) if n.issue_id == issue_id),
            None,
        )


class RefusingLauncher:
    def __init__(self):
        self.calls: list[str] = []

    def __call__(self, issue_id: str, name: str, brief_html: str) -> LaunchOutcome:
        self.calls.append(issue_id)
        return LaunchOutcome(
            issue_id=issue_id,
            success=False,
            severity="LOW",
            detail="done-without-artifacts: gate refused",
        )


@pytest.mark.unit
def test_refused_done_without_artifacts_writes_no_plane_done_and_no_done_stamp():
    """SIMULATION scenario 5 (wave/DAG composition) + #240 satisfied-verdict probe gate.

    Pins the executor mirror invariant: executor.py:180-187 is reachable only under
    `if outcome.success:`, so a refused run (success=False) must never write 'Done'
    to Plane or stamp RunStatus.done in the local DB.
    """
    engine, plane = _make_env()
    plan = ProgramPlan(
        brief=ProgramBrief(goal="g", config_answers={"program": "g"}),
        issues=[_issue("A"), _issue("B")],
        edges=[(0, 1)],
    )
    res_p = persist_plan(plan, plane, engine)
    pid, (a, _) = res_p.program_id, res_p.issue_ids
    done_id = next(s.id for s in plane.list_states(pid).results if s.name == "Done")

    L = RefusingLauncher()
    res = execute_program(engine, plane, pid, launch=L, escalate=lambda o: None)

    assert plane.get_issue(pid, a).state != done_id
    assert not any(
        e.get("event") == "issue.state_changed" and e.get("to") == done_id
        for e in plane.events
    )
    assert _node_status(engine, pid, a) == RunStatus.failed.value
    assert _node_status(engine, pid, a) != RunStatus.done.value
    assert res.success is False
    assert a in res.failed


@pytest.mark.unit
def test_plane_done_and_done_stamp_mirror_only_a_done_run():
    """SIMULATION scenario 5 (wave/DAG composition) + #240 satisfied-verdict probe gate.

    Mirror fires for the done run and is withheld for the refused run:
    executor.py:180-187 (the `if outcome.success:` branch) must write 'Done' +
    stamp RunStatus.done for X and must NOT do so for Y (success=False).
    """
    engine, plane = _make_env()
    plan = ProgramPlan(
        brief=ProgramBrief(goal="g", config_answers={"program": "g"}),
        issues=[_issue("X"), _issue("Y")],
        edges=[(0, 1)],
    )
    res_p = persist_plan(plan, plane, engine)
    pid, (x, y) = res_p.program_id, res_p.issue_ids
    done_id = next(s.id for s in plane.list_states(pid).results if s.name == "Done")

    class MixedLauncher:
        def __call__(self, issue_id: str, name: str, brief_html: str) -> LaunchOutcome:
            return LaunchOutcome(issue_id=issue_id, success=(issue_id == x))

    execute_program(engine, plane, pid, launch=MixedLauncher(), escalate=lambda o: None)

    assert plane.get_issue(pid, x).state == done_id
    assert _node_status(engine, pid, x) == RunStatus.done.value
    assert plane.get_issue(pid, y).state != done_id
    assert _node_status(engine, pid, y) != RunStatus.done.value


@pytest.mark.unit
def test_failed_blocker_halts_transitive_dependents_loud(tmp_path):
    """A failed blocker halts transitive dependents and emits a loud typed event.

    SIMULATION.md blocker-halt scenario: A fails -> B and C (transitive dependents)
    are returned in the tick result's blocked list and a blocker_halted_dependents
    event is emitted on the EventLedger; D (no edge to A) is unaffected.
    """
    engine, plane = _make_env()
    plan = ProgramPlan(
        brief=ProgramBrief(goal="g", config_answers={"program": "g"}),
        issues=[_issue("A"), _issue("B"), _issue("C"), _issue("D")],
        edges=[(0, 1), (1, 2)],  # A->B->C; D is isolated
    )
    res_p = persist_plan(plan, plane, engine)
    pid, (a, b, c, d) = res_p.program_id, res_p.issue_ids

    # Drive A to terminal failure so RunStatus.failed is stamped in the DB.
    L = RefusingLauncher()
    execute_program(engine, plane, pid, launch=L, escalate=lambda o: None)
    assert _node_status(engine, pid, a) == RunStatus.failed.value

    ledger = EventLedger(tmp_path / "events.jsonl")
    result = program_tick(engine, plane, pid, ledger=ledger)

    # Transitive dependents of the failed A must appear in blocked.
    assert b in result["blocked"]
    assert c in result["blocked"]
    # Independent isolated node D must not be blocked.
    assert d not in result["blocked"]

    # Exactly one blocker_halted_dependents event must be emitted.
    events = ledger.read()
    halt_events = [e for e in events if e["kind"] == event_blocker_halted_dependents]
    assert len(halt_events) == 1
    ev = halt_events[0]
    assert ev["detail"]["blocker_run_id"] == a
    assert ev["detail"]["halted_dependent_ids"] == sorted([b, c])


@pytest.mark.unit
def test_blocker_halt_holds_dependent_from_launch_and_names_failure(tmp_path):
    """blocker-halt-holds-failed-dependents: a failed node's direct dependent is held
    (blocked and absent from the tick launch/advance-ready set) and the halt event names
    the failed node plus its recorded failure disposition. SIMULATION.md blocker-halt."""
    engine, plane = _make_env()
    plan = ProgramPlan(
        brief=ProgramBrief(goal="g", config_answers={"program": "g"}),
        issues=[_issue("A"), _issue("B")],
        edges=[(0, 1)],  # A blocks B
    )
    res_p = persist_plan(plan, plane, engine)
    pid, (a, b) = res_p.program_id, res_p.issue_ids

    execute_program(engine, plane, pid, launch=RefusingLauncher(), escalate=lambda o: None)
    assert _node_status(engine, pid, a) == RunStatus.failed.value

    ledger = EventLedger(tmp_path / "events.jsonl")
    result = program_tick(engine, plane, pid, ledger=ledger)

    # Dependent B is held: blocked AND not launched (not advance-ready).
    assert b in result["blocked"]
    assert b not in result["launched"]

    # The halt event names the failed node and its recorded failure disposition.
    halt_events = [
        e for e in ledger.read() if e["kind"] == event_blocker_halted_dependents
    ]
    assert len(halt_events) == 1
    ev = halt_events[0]
    assert ev["detail"]["blocker_run_id"] == a
    assert ev["detail"]["blocker_status"] == RunStatus.failed.value
    assert ev["detail"]["halted_dependent_ids"] == [b]
