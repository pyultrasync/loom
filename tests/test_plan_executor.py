import pytest

from loom.config import reset_config
from loom.core.events import EventLedger
from loom.plan.contracts import IssueSpec, ProgramBrief, ProgramPlan
from loom.plan.executor import LaunchOutcome, execute_program, ledger_escalate
from loom.plan.persist import persist_plan
from loom.storage import init_db, make_engine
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


def _diamond(engine, plane):
    plan = ProgramPlan(
        brief=ProgramBrief(goal="g", config_answers={"program": "g"}),
        issues=[_issue("A"), _issue("B"), _issue("C"), _issue("D")],
        edges=[(0, 1), (0, 2), (1, 3), (2, 3)],
    )
    res = persist_plan(plan, plane, engine)
    return res.program_id, res.issue_ids  # a, b, c, d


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


class PausingLauncher:
    """Launch seam whose `paused` set is mutable between drive passes — models a run
    hitting the budget (quota) cap, then the operator raising it (B2 quota_paused ->
    resumed)."""

    def __init__(self, paused: set[str]):
        self.paused = paused
        self.calls: list[str] = []

    def __call__(self, issue_id: str, name: str, brief_html: str) -> LaunchOutcome:
        self.calls.append(issue_id)
        if issue_id in self.paused:
            return LaunchOutcome(issue_id=issue_id, success=False, paused=True)
        return LaunchOutcome(issue_id=issue_id, success=True)


def _two_chains(engine, plane):
    # Two independent chains A->C and B->D (edges give the scheduler its universe).
    plan = ProgramPlan(
        brief=ProgramBrief(goal="g", config_answers={"program": "g"}),
        issues=[_issue("A"), _issue("B"), _issue("C"), _issue("D")],
        edges=[(0, 2), (1, 3)],
    )
    res = persist_plan(plan, plane, engine)
    return res.program_id, res.issue_ids  # a, b, c, d


def _make_env():
    engine = make_engine("sqlite:///:memory:")
    init_db(engine)
    plane = FakePlane()
    return engine, plane


@pytest.mark.unit
def test_diamond_executes_in_dependency_order():
    """SIMULATION nearest matrix row: scenario 5 (wave/DAG composition)."""
    engine, plane = _make_env()
    pid, (a, b, c, d) = _diamond(engine, plane)
    L = FakeLauncher({})
    res = execute_program(engine, plane, pid, launch=L, escalate=lambda o: None)

    assert L.calls[0] == a
    assert L.calls.index(d) > L.calls.index(b)
    assert L.calls.index(d) > L.calls.index(c)
    assert res.success is True
    assert set(res.succeeded) == {a, b, c, d}

    done_id = next(
        s.id for s in plane.list_states(pid).results if s.name == "Done"
    )
    for issue_id in (a, b, c, d):
        assert plane.get_issue(pid, issue_id).state == done_id


@pytest.mark.unit
def test_deps_require_success_blocks_dependents():
    """SIMULATION nearest matrix row: scenario 5 (wave/DAG composition)."""
    engine, plane = _make_env()
    plan = ProgramPlan(
        brief=ProgramBrief(goal="g", config_answers={"program": "g"}),
        issues=[_issue("A"), _issue("B")],
        edges=[(0, 1)],
    )
    res_p = persist_plan(plan, plane, engine)
    pid, (a, b) = res_p.program_id, res_p.issue_ids

    L = FakeLauncher({a: (False, "LOW")})
    res = execute_program(engine, plane, pid, launch=L, escalate=lambda o: None)

    assert b not in L.calls
    cancelled_id = next(
        s.id for s in plane.list_states(pid).results if s.name == "Cancelled"
    )
    assert plane.get_issue(pid, a).state == cancelled_id
    assert res.failed == [a]
    assert res.success is False


@pytest.mark.unit
def test_reask_idempotent_no_double_launch():
    """SIMULATION nearest matrix row: scenario 5 (wave/DAG composition)."""
    engine, plane = _make_env()
    pid, _ = _diamond(engine, plane)

    L = FakeLauncher({})
    execute_program(engine, plane, pid, launch=L, escalate=lambda o: None)
    assert len(L.calls) == len(set(L.calls)) == 4

    L2 = FakeLauncher({})
    res2 = execute_program(engine, plane, pid, launch=L2, escalate=lambda o: None)
    assert res2.launched == []


@pytest.mark.unit
def test_high_failure_halts_and_escalates():
    """SIMULATION nearest matrix row: scenario 5 (wave/DAG composition).

    Uses a->b, b->c, b->d (fan-out from b) so b is always the sole issue in
    layer 1 — admitted before c and d regardless of UUID ordering within the
    same topological layer.
    """
    engine, plane = _make_env()
    plan = ProgramPlan(
        brief=ProgramBrief(goal="g", config_answers={"program": "g"}),
        issues=[_issue("A"), _issue("B"), _issue("C"), _issue("D")],
        edges=[(0, 1), (1, 2), (1, 3)],  # a->b, b->c, b->d
    )
    res_p = persist_plan(plan, plane, engine)
    pid, (_a, b, c, d) = res_p.program_id, res_p.issue_ids

    L = FakeLauncher({b: (False, "HIGH")})
    escal = []
    res = execute_program(engine, plane, pid, launch=L, escalate=escal.append)

    assert len(escal) == 1
    assert escal[0].issue_id == b
    assert res.halted is True
    assert res.halt_issue == b
    assert res.escalated is True
    assert c not in L.calls
    assert d not in L.calls


@pytest.mark.unit
def test_terminal_written_back_via_planeclient(monkeypatch):
    """SIMULATION nearest matrix row: scenario 5 (wave/DAG composition)."""
    monkeypatch.setenv("PROGRAM_SAVE_RETRY_ADOPT", "false")
    reset_config()
    # Failure scenario: A->B, A fails -> Cancelled written for A
    engine, plane = _make_env()
    plan = ProgramPlan(
        brief=ProgramBrief(goal="g", config_answers={"program": "g"}),
        issues=[_issue("A"), _issue("B")],
        edges=[(0, 1)],
    )
    res_p = persist_plan(plan, plane, engine)
    pid, (a, _b) = res_p.program_id, res_p.issue_ids
    cancelled_id = next(
        s.id for s in plane.list_states(pid).results if s.name == "Cancelled"
    )

    L = FakeLauncher({a: (False, "LOW")})
    execute_program(engine, plane, pid, launch=L, escalate=lambda o: None)

    assert any(
        e.get("event") == "issue.state_changed"
        and e.get("issue") == a
        and e.get("to") == cancelled_id
        for e in plane.events
    )

    # Success scenario: 2-issue chain X->Y (needs at least one edge so the
    # scheduler's universe is non-empty and issues are actually launched).
    engine2, plane2 = _make_env()
    plan2 = ProgramPlan(
        brief=ProgramBrief(goal="g", config_answers={"program": "g"}),
        issues=[_issue("X"), _issue("Y")],
        edges=[(0, 1)],
    )
    res_p2 = persist_plan(plan2, plane2, engine2)
    pid2, (x, _y) = res_p2.program_id, res_p2.issue_ids
    done_id = next(
        s.id for s in plane2.list_states(pid2).results if s.name == "Done"
    )

    L2 = FakeLauncher({})
    execute_program(engine2, plane2, pid2, launch=L2, escalate=lambda o: None)

    assert any(
        e.get("event") == "issue.state_changed"
        and e.get("issue") == x
        and e.get("to") == done_id
        for e in plane2.events
    )


@pytest.mark.unit
def test_missing_terminal_state_fails_loud():
    """SIMULATION nearest matrix row: scenario 5 (wave/DAG composition)."""
    engine, plane = _make_env()
    pid, (a, _b, _c, _d) = _diamond(engine, plane)

    cancelled_id = next(
        s.id for s in plane.list_states(pid).results if s.name == "Cancelled"
    )
    del plane._states[pid][cancelled_id]

    L = FakeLauncher({a: (False, "LOW")})
    with pytest.raises(ValueError):
        execute_program(engine, plane, pid, launch=L, escalate=lambda o: None)


@pytest.mark.unit
def test_budget_paused_holds_node_and_dependents_others_scheduled():
    """SIMULATION E13/E14: a budget (quota) pause is a hold, never a failure — the
    paused node + its dependent wait while the independent chain still launches."""
    engine, plane = _make_env()
    pid, (a, b, c, d) = _two_chains(engine, plane)
    L = PausingLauncher({a})
    # max_parallel=2: with A's Plane state unchanged (paused branch skips Plane
    # writeback), slots=1 would let the scheduler return only [A], making pending
    # empty and breaking the loop before D is reached. Two slots let [A, D] both
    # surface so D (the independent chain's dependent) is admitted after B is Done.
    res = execute_program(engine, plane, pid, launch=L, escalate=lambda o: None,
                          max_parallel=2)

    assert res.paused == [a]               # affected node -> blocked-pending-operator
    assert c not in L.calls                # dependent of the paused node is held
    assert b in L.calls and d in L.calls   # independent chain still scheduled
    assert res.failed == []                # nothing marked failed
    assert a not in res.succeeded          # not succeeded either — held
    assert res.success is False            # a held node -> program not succeeded


@pytest.mark.unit
def test_budget_pause_clears_and_executor_resumes_node():
    """SIMULATION E13/E14: operator raises the cap -> the previously paused node is
    picked back up on the executor's NEXT scheduling pass and drives to done."""
    engine, plane = _make_env()
    pid, (a, _b, c, _d) = _two_chains(engine, plane)
    paused = {a}
    L = PausingLauncher(paused)
    res1 = execute_program(engine, plane, pid, launch=L, escalate=lambda o: None)
    assert res1.paused == [a]
    assert a not in res1.succeeded
    assert c not in L.calls                # dependent held while a is paused

    paused.discard(a)                      # operator raises the cap; the run resumes
    res2 = execute_program(engine, plane, pid, launch=L, escalate=lambda o: None)
    assert a in res2.succeeded             # next pass re-admits the held node
    assert c in L.calls                    # and its dependent now launches
    assert res2.paused == []


@pytest.mark.unit
def test_ledger_escalate_records_program_halt(tmp_path):
    """SIMULATION nearest matrix row: scenario 5 (wave/DAG composition)."""
    ledger = EventLedger(tmp_path / "events.jsonl")
    esc = ledger_escalate(ledger, "prog-x")
    esc(LaunchOutcome(issue_id="i1", success=False, severity="HIGH", detail="d"))
    rows = ledger.read()
    assert rows[-1]["kind"] == "program_halt"
    assert rows[-1]["run_id"] == "i1"
    assert rows[-1]["plan_slug"] == "prog-x"
    assert rows[-1]["detail"]["severity"] == "HIGH"
