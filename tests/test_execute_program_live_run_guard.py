"""Hermetic unit tests for execute_program's live-run guard (no double-launch).
SIMULATION nearest matrix row: scenario 5 (wave/DAG composition).
"""
from __future__ import annotations

import pytest
from sqlmodel import Session

from loom.core.events import EventLedger, event_program_tick_skip_live_run
from loom.plan.contracts import IssueSpec, ProgramBrief, ProgramPlan
from loom.plan.edges import list_program_nodes
from loom.plan.executor import LaunchOutcome, execute_program
from loom.plan.persist import persist_plan
from loom.storage import Run, RunStatus, init_db, make_engine
from tests.fakes.plane import FakePlane

pytestmark = pytest.mark.unit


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


def _add_run(engine, *, run_id, program_id, issue_id, status, pgid=None):
    with Session(engine) as s:
        s.add(Run(run_id=run_id, user_id="u", need="n", repo_url="r", status=status,
                  pgid=pgid, program_id=program_id, plane_issue_id=issue_id))
        s.commit()


class _Recorder:
    def __init__(self):
        self.calls: list[str] = []

    def __call__(self, issue_id, name, brief_html):
        self.calls.append(issue_id)
        return LaunchOutcome(issue_id=issue_id, success=True, run_id=f"run-{issue_id}")


def test_execute_program_refuses_launch_when_live_run_owns_node(tmp_path):
    """2026-09-07 19:42 double-launch: the root A's owning run is RESUMING with a live
    pgid. A concurrent hand execute must NOT launch a second run for A; it emits
    event_program_tick_skip_live_run naming the owning run and launches nothing."""
    engine, plane = _env()
    pid, ids = _diamond(engine, plane)
    a = ids[0]
    _add_run(engine, run_id="owner", program_id=pid, issue_id=a,
             status=RunStatus.resuming, pgid=4242)
    ledger = EventLedger(tmp_path / "events.jsonl")
    L = _Recorder()

    res = execute_program(engine, plane, pid, launch=L, escalate=lambda o: None,
                          ledger=ledger)

    assert a not in L.calls
    assert res.launched == []
    skips = [e for e in ledger.read() if e["kind"] == event_program_tick_skip_live_run]
    assert len(skips) == 1
    assert skips[0]["run_id"] == "owner"
    assert skips[0]["detail"] == {"program_id": pid, "issue_id": a, "run_id": "owner",
                                  "run_status": "resuming", "pgid": 4242}


def test_execute_program_launches_when_no_live_run(tmp_path):
    """A run in a terminal (non-live) state does not own the node: execute_program still
    launches A. Proves the guard blocks only LIVE_RUN_STATUSES, not any prior run."""
    engine, plane = _env()
    pid, ids = _diamond(engine, plane)
    a = ids[0]
    _add_run(engine, run_id="old", program_id=pid, issue_id=a,
             status=RunStatus.cancelled)
    ledger = EventLedger(tmp_path / "events.jsonl")
    L = _Recorder()

    res = execute_program(engine, plane, pid, launch=L, escalate=lambda o: None,
                          ledger=ledger)

    assert a in L.calls
    assert a in res.launched
    assert not [e for e in ledger.read() if e["kind"] == event_program_tick_skip_live_run]
    with Session(engine) as s:
        statuses = {n.issue_id: n.status for n in list_program_nodes(s, pid)}
    assert statuses[a] == RunStatus.done.value
