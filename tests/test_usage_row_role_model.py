"""Usage-row role/model attribution on quota_ledger (SIMULATION row 7 / E14).

Row 7: every agent call appends ONE quota_ledger row (`DB: quota_ledger+=`); the
row now carries the emitting role and the REQUESTED model as explicit caller
context from the call site (never ambient state). E14: a legacy quota_ledger
created before role/model existed is migrated additively by init_db; its rows
read None for both and keep their token counts.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy import inspect, text
from sqlmodel import Session, select

from loom.core.graph import _agent
from loom.core.transports import AgentResult, TokenUsage
from loom.storage import QuotaLedger, init_db, make_engine, record_quota, run_spend


def _engine(tmp_path):
    return make_engine(f"sqlite:///{tmp_path}/t.db")


def _legacy_quota_ledger(engine) -> None:
    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE quota_ledger ("
            "id INTEGER PRIMARY KEY, user_id VARCHAR NOT NULL, run_id VARCHAR NOT NULL, "
            "input_tokens INTEGER NOT NULL DEFAULT 0, "
            "output_tokens INTEGER NOT NULL DEFAULT 0, "
            "input_chars INTEGER NOT NULL DEFAULT 0, ts FLOAT NOT NULL DEFAULT 0.0)"
        ))
        conn.execute(text(
            "INSERT INTO quota_ledger (user_id, run_id, input_tokens, output_tokens, ts) "
            "VALUES ('u', 'r', 3, 5, 1.0)"
        ))


def _rows(engine) -> list[QuotaLedger]:
    with Session(engine) as s:
        return list(s.exec(select(QuotaLedger)).all())


@pytest.mark.unit
def test_quota_row_constructs_without_role_and_model():
    """Row 7: role/model are optional on the model; omitted == None."""
    row = QuotaLedger(user_id="u", run_id="r")
    assert row.role is None
    assert row.model is None


@pytest.mark.unit
def test_record_quota_round_trips_role_and_model(tmp_path):
    """Row 7: `DB: quota_ledger+=` carries the explicit role/model to the row."""
    engine = _engine(tmp_path)
    init_db(engine)
    with Session(engine) as s:
        record_quota(s, user_id="u", run_id="r", input_tokens=3, output_tokens=5,
                     role="implementer", model="claude-opus-5-5", now=lambda: 1.0)
    rows = _rows(engine)
    assert len(rows) == 1
    assert rows[0].role == "implementer"
    assert rows[0].model == "claude-opus-5-5"


@pytest.mark.unit
def test_record_quota_without_role_model_writes_none(tmp_path):
    """Row 7: a writer without role/model context writes None, never a guess."""
    engine = _engine(tmp_path)
    init_db(engine)
    with Session(engine) as s:
        record_quota(s, user_id="u", run_id="r", input_tokens=3, output_tokens=5,
                     now=lambda: 1.0)
    rows = _rows(engine)
    assert len(rows) == 1
    assert rows[0].role is None
    assert rows[0].model is None


@pytest.mark.unit
def test_legacy_quota_row_loads_with_null_role_and_model(tmp_path):
    """E14: a pre-role/model quota_ledger is migrated; legacy rows read None."""
    engine = _engine(tmp_path)
    _legacy_quota_ledger(engine)
    init_db(engine)
    rows = _rows(engine)
    assert len(rows) == 1
    assert rows[0].role is None
    assert rows[0].model is None
    assert rows[0].input_tokens == 3
    assert rows[0].output_tokens == 5
    with Session(engine) as s:
        assert run_spend(s, "r") == 8


@pytest.mark.unit
def test_quota_role_model_migration_idempotent(tmp_path):
    """E14: init_db twice on a legacy table is a no-op the second time."""
    engine = _engine(tmp_path)
    _legacy_quota_ledger(engine)
    init_db(engine)
    init_db(engine)
    cols = {c["name"] for c in inspect(engine).get_columns("quota_ledger")}
    assert {"role", "model", "input_chars"} <= cols


def _deps(engine):
    return SimpleNamespace(
        run_agent=lambda ws, prompt, *, model, sleep: AgentResult(
            text="ok", usage=TokenUsage(input_tokens=2, output_tokens=3)),
        sleep=lambda s: None,
        engine=engine,
        now=lambda: 1.0,
    )


@pytest.mark.unit
def test_agent_records_role_and_model_from_call_context(tmp_path):
    """Row 7: graph._agent writes the call-site role and the REQUESTED model."""
    engine = _engine(tmp_path)
    init_db(engine)
    state = {"user_id": "u", "run_id": "r"}
    _agent(_deps(engine), state, SimpleNamespace(path=tmp_path), "p",
           model="m-x", role="reviewer")
    rows = _rows(engine)
    assert len(rows) == 1
    assert rows[0].role == "reviewer"
    assert rows[0].model == "m-x"
    assert rows[0].input_tokens == 2
    assert rows[0].output_tokens == 3


@pytest.mark.unit
def test_agent_requires_role(tmp_path):
    """Row 7: role is a REQUIRED keyword on _agent; omission is a loud TypeError."""
    engine = _engine(tmp_path)
    init_db(engine)
    state = {"user_id": "u", "run_id": "r"}
    with pytest.raises(TypeError):
        _agent(_deps(engine), state, SimpleNamespace(path=tmp_path), "p", model="m-x")
