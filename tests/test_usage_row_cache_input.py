"""Cache-input figures on quota_ledger rows (SIMULATION row 7 / E10 / E14).

Row 7: every agent call appends one quota_ledger row, which now carries the input read
from and written to the cache beside input_tokens. E10: caps, pauses and spend totals
never count those figures. E14: a ledger created before the columns existed is migrated
additively; its rows read None (not recorded), which differs from a reported 0.
"""
from __future__ import annotations

import json
import subprocess
import tempfile
from types import SimpleNamespace

import pytest
from sqlalchemy import text
from sqlmodel import Session, select

from loom.budget import RunBudgetExceeded
from loom.config import Config, reset_config
from loom.core.graph import _agent, _budget_guarded
from loom.core.transports import TokenUsage, run_agent
from loom.ledger_summary import TokenSpend
from loom.ledger_summary_report import read_spend
from loom.plan.__main__ import _planning_transports
from loom.plan.contracts import ProgramBrief
from loom.plan.status_cmd import ProgramTokensPerPR, tokens_per_shipped_pr
from loom.runner import DBQuotaLedger
from loom.runner import QuotaLedger as MemoryQuotaLedger
from loom.storage import (
    BATTERY_AUTHOR_ROLE,
    PROGRAM_PLANNER_ROLE,
    QuotaLedger,
    Run,
    init_db,
    make_engine,
    quota_since,
    record_quota,
    run_spend,
)

pytestmark = pytest.mark.unit

USAGE = {
    "input_tokens": 11,
    "output_tokens": 7,
    "cache_read_input_tokens": 5001,
    "cache_creation_input_tokens": 702,
}
HUGE = 10**9


def _no_sleep(_seconds: float) -> None:
    raise AssertionError("a successful call must not sleep")


def _agent_through_fake_cli(usage: dict):
    """The real run_agent over a fake subprocess run that replies with `usage`."""

    def _fake_run(cmd, **_kwargs):
        reply = json.dumps({"result": "ok", "is_error": False, "usage": usage})
        return subprocess.CompletedProcess(cmd, 0, stdout=reply, stderr="")

    def _run_agent(workspace, prompt, *, model, sleep=_no_sleep):
        return run_agent(workspace, prompt, model=model, cfg=Config(), run=_fake_run, sleep=sleep)

    return _run_agent


def _engine(tmp_path, name: str = "t.db"):
    engine = make_engine(f"sqlite:///{tmp_path / name}")
    init_db(engine)
    return engine


def _only_row(engine) -> QuotaLedger:
    with Session(engine) as session:
        return session.exec(select(QuotaLedger)).one()


def _build_call(engine, tmp_path, usage: dict) -> None:
    deps = SimpleNamespace(engine=engine, run_agent=_agent_through_fake_cli(usage),
                           sleep=_no_sleep, now=lambda: 1.0)
    _agent(deps, {"user_id": "u", "run_id": "r"}, SimpleNamespace(path=tmp_path), "p",
           model="m", role="implementer")


def test_build_call_stores_three_input_figures(tmp_path):
    """SIMULATION row 7 / E10 / E14: a build call stores each input figure in its own field."""
    engine = _engine(tmp_path)
    _build_call(engine, tmp_path, USAGE)
    row = _only_row(engine)
    assert row.input_tokens == 11
    assert row.cache_read_input_tokens == 5001
    assert row.cache_creation_input_tokens == 702
    assert row.output_tokens == 7


@pytest.mark.parametrize(
    ("index", "role"), [(0, PROGRAM_PLANNER_ROLE), (1, BATTERY_AUTHOR_ROLE)],
    ids=["planning", "battery"])
def test_planning_call_stores_three_input_figures(tmp_path, monkeypatch, index, role):
    """SIMULATION row 7 / E10 / E14: planning and battery calls store the same three figures."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    engine = _engine(tmp_path)
    brief = ProgramBrief(goal="g", config_answers={"program": "prog-x", "user_id": "u"})
    transports = _planning_transports(
        brief, "m", engine=engine, ledger=SimpleNamespace(append=lambda **_kw: None),
        run=_agent_through_fake_cli(USAGE))
    assert transports[index]({"system_brief": "s", "user_payload": "p"}) == "ok"
    row = _only_row(engine)
    assert row.role == role
    assert row.input_tokens == 11
    assert row.cache_read_input_tokens == 5001
    assert row.cache_creation_input_tokens == 702
    assert row.output_tokens == 7


@pytest.mark.parametrize(
    ("cache_usage", "stored"),
    [({}, None), ({"cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}, 0)],
    ids=["unreported", "reported-zero"])
def test_unreported_cache_figures_stored_as_none(tmp_path, cache_usage, stored):
    """SIMULATION row 7 / E10 / E14: an absent figure is None; a reported 0 stays 0."""
    engine = _engine(tmp_path)
    _build_call(engine, tmp_path, {"input_tokens": 11, "output_tokens": 7, **cache_usage})
    row = _only_row(engine)
    assert row.cache_read_input_tokens == stored
    assert row.cache_creation_input_tokens == stored
    assert (row.input_tokens, row.output_tokens) == (11, 7)


def test_pre_change_rows_read_as_not_recorded(tmp_path):
    """SIMULATION row 7 / E10 / E14: a pre-change row keeps its fields and reads None for both."""
    engine = make_engine(f"sqlite:///{tmp_path / 'legacy.db'}")
    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE quota_ledger ("
            "id INTEGER PRIMARY KEY, user_id VARCHAR NOT NULL, run_id VARCHAR NOT NULL, "
            "input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL, "
            "input_chars INTEGER NOT NULL, role VARCHAR, model VARCHAR, ts FLOAT NOT NULL)"))
        conn.execute(text(
            "INSERT INTO quota_ledger VALUES (4, 'u', 'r', 3, 5, 9, 'reviewer', 'm', 1.5)"))
    init_db(engine)
    init_db(engine)
    assert _only_row(engine).model_dump() == {
        "id": 4, "user_id": "u", "run_id": "r", "input_tokens": 3, "output_tokens": 5,
        "input_chars": 9, "role": "reviewer", "model": "m", "ts": 1.5,
        "cache_read_input_tokens": None, "cache_creation_input_tokens": None,
    }


@pytest.fixture
def set_budget(monkeypatch):
    def _set(tokens: int) -> None:
        monkeypatch.setenv("RUN_BUDGET_TOKENS", str(tokens))
        reset_config()

    yield _set
    monkeypatch.delenv("RUN_BUDGET_TOKENS", raising=False)
    reset_config()


def test_caps_and_pauses_ignore_cache_figures(tmp_path, set_budget):
    """SIMULATION row 7 / E10 / E14: every total, cap and pause is the same with huge figures."""
    window = {"window_start": 0.0, "window_end": 100.0}
    for name, cache in (("plain.db", None), ("cached.db", HUGE)):
        engine = _engine(tmp_path, name)
        with Session(engine) as session:
            session.add(Run(run_id="r", user_id="u", program_id="p", delivery_ref="o/r#1"))
            record_quota(session, user_id="u", run_id="r", input_tokens=300, output_tokens=200,
                         cache_read_input_tokens=cache, cache_creation_input_tokens=cache,
                         now=lambda: 10.0)
        row = _only_row(engine)
        assert (row.cache_read_input_tokens, row.cache_creation_input_tokens) == (cache, cache)

        # Both engines are held to the same exact figures, so they also equal each other.
        with Session(engine) as session:
            assert run_spend(session, "r") == 500
            assert quota_since(session, "u", 0.0) == (300, 200)
            assert tokens_per_shipped_pr(session, "p") == ProgramTokensPerPR(
                output_tokens=200, shipped_prs=1, per_pr=200)
        assert read_spend(engine, period_start=0.0, period_end=100.0) == [
            TokenSpend(ts=10.0, input_tokens=300, output_tokens=200)]

        memory = MemoryQuotaLedger()
        memory.record("u", "r", TokenUsage(
            input_tokens=300, output_tokens=200,
            cache_read_input_tokens=cache, cache_creation_input_tokens=cache), timestamp=10.0)
        for ledger in (DBQuotaLedger(engine), memory):
            assert ledger.tokens_in_window("u", **window) == 500
            assert ledger.soft_limited("u", budget=500, **window) is True
            assert ledger.soft_limited("u", budget=501, **window) is False

        node_calls: list[str] = []

        def _node(state, calls=node_calls):
            calls.append(state["run_id"])
            return {"ran": True}

        guarded = _budget_guarded("vp", _node, SimpleNamespace(engine=engine))
        set_budget(501)
        assert guarded({"run_id": "r"}) == {"ran": True}
        set_budget(500)
        with pytest.raises(RunBudgetExceeded) as exc:
            guarded({"run_id": "r"})
        assert (exc.value.spend_tokens, exc.value.cap) == (500, 500)
        assert node_calls == ["r"]


def test_db_ledger_record_carries_cache_figures(tmp_path):
    """SIMULATION row 7 / E10 / E14: DBQuotaLedger.record stores both cache figures."""
    engine = _engine(tmp_path)
    DBQuotaLedger(engine).record("u", "r", TokenUsage(**USAGE), timestamp=1.0)
    row = _only_row(engine)
    assert row.input_tokens == 11
    assert row.cache_read_input_tokens == 5001
    assert row.cache_creation_input_tokens == 702
