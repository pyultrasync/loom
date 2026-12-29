"""Quota-ledger schema-drift migration + honest classification (SIMULATION E13/E14).

The input_chars column (loom/storage.py QuotaLedger, graph.py:390) landed on the
model without a migration, so a quota_ledger table created earlier lacks it: every
record_quota INSERT fails 'table quota_ledger has no column named input_chars' and
every model-mapped read fails 'no such column: quota_ledger.input_chars'. That
sqlite drift — misclassified work-class — burned runs 488d6e8e/13348fdd/c9b82934.
These pin the additive migration and the environment classification of both shapes.
"""
from __future__ import annotations

import sqlite3

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.exc import OperationalError as SAOperationalError
from sqlmodel import Session

from loom.core.failures import classify_failure
from loom.storage import init_db, make_engine, record_quota, run_spend


def _legacy_quota_ledger(engine) -> None:
    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE quota_ledger ("
            "id INTEGER PRIMARY KEY, user_id VARCHAR NOT NULL, run_id VARCHAR NOT NULL, "
            "input_tokens INTEGER NOT NULL DEFAULT 0, "
            "output_tokens INTEGER NOT NULL DEFAULT 0, ts FLOAT NOT NULL DEFAULT 0.0)"
        ))


@pytest.mark.unit
def test_init_db_adds_input_chars_to_legacy_quota_ledger(tmp_path):
    """E14: init_db ALTERs a pre-input_chars quota_ledger so writes/reads recover."""
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    _legacy_quota_ledger(engine)
    init_db(engine)
    cols = {c["name"] for c in inspect(engine).get_columns("quota_ledger")}
    assert "input_chars" in cols
    with Session(engine) as s:
        record_quota(
            s, user_id="u", run_id="r", input_tokens=3, output_tokens=5,
            input_chars=11, now=lambda: 1.0,
        )
    with Session(engine) as s:
        assert run_spend(s, "r") == 8


@pytest.mark.unit
def test_migration_idempotent_and_fresh_db_noop(tmp_path):
    """E14: fresh create_all already has the column; a second init_db is a no-op."""
    engine = make_engine(f"sqlite:///{tmp_path / 'fresh.db'}")
    init_db(engine)
    init_db(engine)
    cols = {c["name"] for c in inspect(engine).get_columns("quota_ledger")}
    assert "input_chars" in cols


@pytest.mark.unit
@pytest.mark.parametrize("exc", [
    sqlite3.OperationalError("no such column: quota_ledger.input_chars"),
    sqlite3.OperationalError("table quota_ledger has no column named input_chars"),
    SAOperationalError(
        "INSERT INTO quota_ledger (input_chars) VALUES (?)", {},
        sqlite3.OperationalError("table quota_ledger has no column named input_chars"),
    ),
])
def test_quota_schema_drift_classifies_environment(exc):
    """E13: a schema-drift sqlite error during quota write/read is ENVIRONMENT
    (pause/escalate-to-operator), never work-class — the taxonomy fix."""
    assert classify_failure(exc) == "environment"


@pytest.mark.unit
def test_non_schema_operational_error_unchanged():
    """Scope boundary: only schema-drift shapes move; other OperationalErrors
    keep the existing default and are out of scope for this fix."""
    assert classify_failure(sqlite3.OperationalError("database is locked")) == "work"


def _legacy_program_halts(engine, *, columns: str) -> None:
    """A program_halts table as an EARLIER build created it — the column set is the
    parameter, because the table grew acknowledged_at, evidence_run_id and
    skip_reported in separate steps."""
    with engine.begin() as conn:
        conn.execute(text(
            f"CREATE TABLE program_halts (program_id VARCHAR NOT NULL, "
            f"halt_issue VARCHAR NOT NULL, {columns} "
            "PRIMARY KEY (program_id, halt_issue))"
        ))


_FIRST_GENERATION = "halted BOOLEAN NOT NULL DEFAULT 0, reason VARCHAR NOT NULL DEFAULT '',"
_SECOND_GENERATION = (
    "halted BOOLEAN NOT NULL DEFAULT 0, reason VARCHAR NOT NULL DEFAULT '', "
    "halted_at FLOAT NOT NULL DEFAULT 0.0, acknowledged_at FLOAT NOT NULL DEFAULT 0.0, "
    "evidence_run_id VARCHAR NOT NULL DEFAULT '',"
)


@pytest.mark.unit
@pytest.mark.parametrize("columns", [_FIRST_GENERATION, _SECOND_GENERATION])
def test_init_db_repairs_every_legacy_program_halts_shape(tmp_path, columns):
    """program-durable-halt: create_all never ALTERs an existing table, so a
    program_halts table created before a column landed would break every
    get_halt/list_halts read — bricking `loom.plan status` and `resume` (the documented
    un-halt). EVERY model column is repaired, not just the newest."""
    from loom.plan.edges import list_halts

    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    _legacy_program_halts(engine, columns=columns)
    init_db(engine)
    init_db(engine)  # idempotent
    with Session(engine) as session:
        assert list_halts(session, "p1") == []  # the read that would have raised


@pytest.mark.unit
def test_program_halt_migration_covers_every_model_column(tmp_path):
    """A column added to ProgramHalt must be added to the migration table too — this
    pins the two together so the next one cannot drift."""
    from loom.plan.edges import ProgramHalt
    from loom.storage import _HALT_COLUMN_SQL

    declared = {c.name for c in ProgramHalt.__table__.columns}
    keys = {c.name for c in ProgramHalt.__table__.primary_key.columns}
    assert declared - keys == set(_HALT_COLUMN_SQL)
