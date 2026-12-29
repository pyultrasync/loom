"""B61 — execute_program writes program_nodes rows at every node transition.

SIMULATION nearest matrix row: scenario 5 (wave/DAG composition) — the program
DAG read-side snapshot is populated by the executor, so /ui/dag renders real node
states instead of an empty backlog.
"""
from __future__ import annotations

import pytest
from sqlmodel import Session

from loom.core.events import EventLedger
from loom.plan.contracts import IssueSpec, ProgramBrief, ProgramPlan
from loom.plan.edges import list_program_nodes
from loom.plan.executor import (
    BLOCKED,
    FAILED,
    LaunchOutcome,
    execute_program,
    ledger_escalate,
    program_tick,
)
from loom.plan.persist import persist_plan
from loom.storage import RunStatus, init_db, make_engine
from loom.ui.dag_panel import read_dag
from tests.fakes.plane import FakePlane

pytestmark = pytest.mark.unit


def _issue(title: str) -> IssueSpec:
    return IssueSpec(
        title=title, need=f"need-{title}", complexity="standard",
        model_hint="haiku", priority="none", acceptance=[f"acc-{title}"],
        estimate_pts=1, scope_tag="s",
    )


class _Launcher:
    def __init__(self, outcomes=None):
        self.outcomes = outcomes or {}
        self.calls: list[str] = []

    def __call__(self, issue_id, name, brief_html):
        self.calls.append(issue_id)
        success, severity = self.outcomes.get(issue_id, (True, "LOW"))
        return LaunchOutcome(
            issue_id=issue_id, success=success, severity=severity,
            run_id=f"run-{issue_id}", detail="" if success else "boom",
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


def test_diamond_completion_one_row_per_issue_all_done():
    engine, plane = _env()
    pid, ids = _diamond(engine, plane)
    execute_program(engine, plane, pid, launch=_Launcher(), escalate=lambda o: None)

    with Session(engine) as s:
        rows = list_program_nodes(s, pid)
    assert sorted(r.issue_id for r in rows) == sorted(ids)               # no missing row
    assert len(rows) == len({r.issue_id for r in rows}) == 4             # no dup, no extra
    assert all(r.status == RunStatus.done.value for r in rows)          # terminal done


def test_failed_blocker_row_failed_dependents_render_blocked():
    engine, plane = _env()
    plan = ProgramPlan(
        brief=ProgramBrief(goal="g", config_answers={"program": "g"}),
        issues=[_issue("A"), _issue("B")], edges=[(0, 1)],
    )
    res = persist_plan(plan, plane, engine)
    pid, (a, b) = res.program_id, res.issue_ids
    execute_program(engine, plane, pid, launch=_Launcher({a: (False, "LOW")}),
                    escalate=lambda o: None)

    with Session(engine) as s:
        rows = {r.issue_id: r for r in list_program_nodes(s, pid)}
    assert rows[a].status == RunStatus.failed.value                     # failing node = failed
    nodes = read_dag(engine)["programs"][0]["nodes"]
    assert nodes[a]["status_class"] == FAILED
    assert nodes[b]["status_class"] == BLOCKED                          # dependent derived blocked


def test_transition_is_idempotent_single_row_per_issue():
    engine, plane = _env()
    plan = ProgramPlan(brief=ProgramBrief(goal="g", config_answers={"program": "g"}),
                       issues=[_issue("X"), _issue("Y")], edges=[(0, 1)])
    res = persist_plan(plan, plane, engine)
    pid, (x, _y) = res.program_id, res.issue_ids
    # X passes queued->running->done — three transitions collapse to ONE row (PK upsert).
    execute_program(engine, plane, pid, launch=_Launcher(), escalate=lambda o: None)
    with Session(engine) as s:
        rows = [r for r in list_program_nodes(s, pid) if r.issue_id == x]
    assert len(rows) == 1
    assert rows[0].status == RunStatus.done.value


def test_halt_stamps_remaining_edge_nodes_render_blocked():
    engine, plane = _env()
    plan = ProgramPlan(brief=ProgramBrief(goal="g", config_answers={"program": "g"}),
                       issues=[_issue("A"), _issue("B"), _issue("C"), _issue("D")],
                       edges=[(0, 1), (1, 2), (1, 3)])  # a->b, b->c, b->d
    res = persist_plan(plan, plane, engine)
    pid, (a, b, c, d) = res.program_id, res.issue_ids
    execute_program(engine, plane, pid, launch=_Launcher({b: (False, "HIGH")}),
                    escalate=lambda o: None)

    with Session(engine) as s:
        rows = {r.issue_id: r.status for r in list_program_nodes(s, pid)}
    assert rows[a] == RunStatus.done.value
    assert rows[b] == RunStatus.failed.value
    assert rows[c] == RunStatus.queued.value      # un-launched -> stamped queued on halt
    assert rows[d] == RunStatus.queued.value
    nodes = read_dag(engine)["programs"][0]["nodes"]
    assert nodes[c]["status_class"] == BLOCKED    # failed-ancestor derived at render
    assert nodes[d]["status_class"] == BLOCKED


def test_run_id_traceability_threaded_into_ledger(tmp_path):
    ledger = EventLedger(tmp_path / "events.jsonl")
    esc = ledger_escalate(ledger, "prog-x")
    esc(LaunchOutcome(issue_id="i1", success=False, severity="HIGH",
                      run_id="run-i1", detail="d"))
    assert ledger.read()[-1]["run_id"] == "run-i1"


def test_program_tick_reads_ready_set_and_records_launch():
    """SIM B62: program_tick returns ready issue-IDs via the sanctioned seam."""
    engine, plane = _env()
    pid, _ids = _diamond(engine, plane)
    result = program_tick(engine, plane, pid)
    assert len(result["launched"]) > 0
    assert all(isinstance(i, str) for i in result["launched"])


def test_program_tick_launches_each_ready_issue_exactly_once():
    """SIM B62: each ready issue appears at most once in the tick launch list."""
    engine, plane = _env()
    pid, _ids = _diamond(engine, plane)
    result = program_tick(engine, plane, pid)
    ids = result["launched"]
    assert len(ids) == len(set(ids))
    assert len(ids) == 1  # diamond root is the sole ready node at tick-0
