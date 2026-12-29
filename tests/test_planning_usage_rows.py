"""Program-planning usage rows on quota_ledger (SIMULATION row 7 / E14).

Row 7: every agent call appends ONE quota_ledger row — that now covers the
`python -m loom.plan run` program-planning and battery-authoring calls, keyed run_id ==
brief program name with their own roles. E14: a failed write (no program on the brief, or
a DB error) is a typed planning_usage_record_failed event and never fails the planning
call.
"""
from __future__ import annotations

import tempfile

import pytest
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session, select

import loom.plan.__main__ as plan_main
from loom.core import events
from loom.core.transports import AgentResult, TokenUsage
from loom.plan.__main__ import (
    BATTERY_AUTHOR_ROLE,
    PROGRAM_PLANNER_ROLE,
    _cli_transport,
    _planning_transports,
)
from loom.plan.contracts import ProgramBrief
from loom.plan.edges import set_program_source
from loom.plan.status_cmd import render_status, tokens_per_shipped_pr
from loom.storage import QuotaLedger, init_db, make_engine

pytestmark = pytest.mark.unit

PROMPT = {"system_brief": "s", "user_payload": "p"}


class _SpyLedger:
    def __init__(self):
        self.events: list[tuple] = []

    def append(self, *, kind, run_id, plan_slug=None, detail=None):
        self.events.append((kind, run_id, plan_slug, detail))

    def kinds(self, kind):
        return [e for e in self.events if e[0] == kind]


class _FakeRun:
    def __init__(self):
        self.calls: list[tuple[str, str]] = []

    def __call__(self, _ws, prompt, *, model):
        self.calls.append((prompt, model))
        return AgentResult(text="{}", usage=TokenUsage(
            input_tokens=11, output_tokens=7,
            cache_read_input_tokens=5001, cache_creation_input_tokens=702))


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    # Throwaway planning workspaces land under tmp_path, never the system temp dir.
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "t.db"


@pytest.fixture
def engine(db_path):
    eng = make_engine(f"sqlite:///{db_path}")
    init_db(eng)
    return eng


def _brief(**answers):
    answers = answers or {"program": "prog-x", "user_id": "u1"}
    return ProgramBrief(goal="g", config_answers=answers)


def _rows(engine):
    with Session(engine) as session:
        return session.exec(select(QuotaLedger)).all()


def test_planning_call_writes_one_row(engine):
    """SIMULATION row 7 / E14: one planning call writes exactly one attributed row."""
    spy = _SpyLedger()
    planning, _ = _planning_transports(_brief(), "m", engine=engine, ledger=spy, run=_FakeRun())
    assert planning(PROMPT) == "{}"
    rows = _rows(engine)
    assert len(rows) == 1
    row = rows[0]
    assert (row.run_id, row.user_id, row.input_tokens, row.output_tokens) == (
        "prog-x", "u1", 11, 7)
    assert (row.cache_read_input_tokens, row.cache_creation_input_tokens) == (5001, 702)
    assert row.role == PROGRAM_PLANNER_ROLE
    assert row.model == "m"
    assert len(spy.kinds(events.event_planning_usage_recorded)) == 1


def test_battery_call_writes_one_row(engine):
    """SIMULATION row 7 / E14: one battery-authoring call writes one battery-role row."""
    spy = _SpyLedger()
    _, battery = _planning_transports(_brief(), "m", engine=engine, ledger=spy, run=_FakeRun())
    assert battery(PROMPT) == "{}"
    rows = _rows(engine)
    assert len(rows) == 1
    assert rows[0].run_id == "prog-x"
    assert rows[0].role == BATTERY_AUTHOR_ROLE
    assert (rows[0].cache_read_input_tokens, rows[0].cache_creation_input_tokens) == (5001, 702)
    assert len(spy.kinds(events.event_planning_usage_recorded)) == 1


def test_n_calls_write_n_rows(engine):
    """SIMULATION row 7 / E14: N calls write exactly N rows, split by role."""
    planning, battery = _planning_transports(
        _brief(), "m", engine=engine, ledger=_SpyLedger(), run=_FakeRun())
    for _ in range(3):
        planning(PROMPT)
    for _ in range(2):
        battery(PROMPT)
    rows = _rows(engine)
    assert len(rows) == 5
    assert sum(r.role == PROGRAM_PLANNER_ROLE for r in rows) == 3
    assert sum(r.role == BATTERY_AUTHOR_ROLE for r in rows) == 2
    assert len({r.id for r in rows}) == 5


def test_roles_distinct_from_run_roles():
    """SIMULATION row 7 / E14: planning roles never collide with node-run roles."""
    run_roles = {"vp", "pm", "planner", "implementer", "reviewer"}
    assert PROGRAM_PLANNER_ROLE not in run_roles
    assert BATTERY_AUTHOR_ROLE not in run_roles
    assert PROGRAM_PLANNER_ROLE != BATTERY_AUTHOR_ROLE


def test_missing_program_emits_failed_not_raises(engine):
    """SIMULATION row 7 / E14: a brief naming no program emits a typed failure, no row."""
    spy = _SpyLedger()
    planning, _ = _planning_transports(
        _brief(user_id="u1"), "m", engine=engine, ledger=spy, run=_FakeRun())
    assert planning(PROMPT) == "{}"
    assert _rows(engine) == []
    failed = spy.kinds(events.event_planning_usage_record_failed)
    assert len(failed) == 1
    assert failed[0][3]["reason"]
    assert spy.kinds(events.event_planning_usage_recorded) == []


def test_db_failure_emits_failed_not_raises(engine, monkeypatch):
    """SIMULATION row 7 / E14: a DB write error emits a typed failure; planning proceeds."""

    def _raise(*_a, **_k):
        raise SQLAlchemyError("boom")

    monkeypatch.setattr(plan_main, "record_quota", _raise)
    spy = _SpyLedger()
    planning, _ = _planning_transports(_brief(), "m", engine=engine, ledger=spy, run=_FakeRun())
    assert planning(PROMPT) == "{}"
    failed = spy.kinds(events.event_planning_usage_record_failed)
    assert len(failed) == 1
    assert "boom" in failed[0][3]["reason"]
    assert spy.kinds(events.event_planning_usage_recorded) == []


def test_planning_rows_excluded_from_tokens_per_pr(engine):
    """SIMULATION row 7 / E14: planning rows carry no Run row, so tokens-per-PR excludes them."""
    planning, _ = _planning_transports(
        _brief(), "m", engine=engine, ledger=_SpyLedger(), run=_FakeRun())
    planning(PROMPT)
    assert len(_rows(engine)) == 1
    with Session(engine) as session:
        assert tokens_per_shipped_pr(session, "prog-x").output_tokens == 0


class _FakePlaneClient:
    def get_issue(self, project_id, issue_id):
        return type("_I", (), {"state": "done"})()


def test_default_on_planning_call_recorded_and_counted_by_status(engine, tmp_path):
    """SIMULATION row 7 / E14 + scenario 5: by default, one planning call
    writes exactly one row and plan status counts it in its spend figure."""
    brief = _brief()
    planning, _ = _planning_transports(
        brief, "m", engine=engine, ledger=_SpyLedger(), run=_FakeRun())
    assert planning(PROMPT) == "{}"
    rows = _rows(engine)
    assert len(rows) == 1
    assert (rows[0].role, rows[0].model, rows[0].run_id) == (PROGRAM_PLANNER_ROLE, "m", "prog-x")
    with Session(engine) as session:
        set_program_source(
            session, program_id="p-1", repo="owner/repo",
            brief_json=brief.model_dump_json(), now=lambda: 0.0)
    out = render_status(
        "p-1", engine=engine, plane_client=_FakePlaneClient(),
        battery_root=tmp_path, proof_dir=tmp_path)
    assert out.splitlines()[-1] == (
        "tokens_per_shipped_pr=not-available node_run_output_tokens=0 "
        "planning_output_tokens=7 shipped_prs=0")


def test_cli_transport_plain_path_unchanged():
    """SIMULATION row 7 / E14: the plain transport sends the same prompt/model as before."""
    fake = _FakeRun()
    assert _cli_transport("m", run=fake)(PROMPT) == "{}"
    assert fake.calls == [("s\n\np", "m")]
