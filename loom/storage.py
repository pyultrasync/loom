"""Storage layer — SQLite + WAL via SQLModel (DESIGN §8; Postgres-ready).

Tables cover tenancy only for now (users/sessions/secrets); runs/quota/mirrors
land with the runner. Session tokens are stored HASHED — a DB read never
yields a usable session credential.
"""

from __future__ import annotations

import enum
import importlib
import time
import uuid
from collections.abc import Callable
from typing import Any

from sqlalchemy import JSON, Column, UniqueConstraint
from sqlmodel import Field, Session, SQLModel, create_engine, select


class User(SQLModel, table=True):
    # Identity is (provider, provider_user_id) — NEVER provider_user_id alone.
    # A bare unique index on the id lets a second provider's user with the same
    # numeric id take over an existing account (red-review Phase C #1).
    __table_args__ = (UniqueConstraint("provider", "provider_user_id", name="uq_user_provider_identity"),)

    id: str = Field(default_factory=lambda: uuid.uuid4().hex, primary_key=True)
    provider: str = Field(default="github", index=True)
    provider_user_id: str = Field(index=True)
    login: str
    email: str = ""
    created_ts: float = 0.0


class AuthSession(SQLModel, table=True):
    token_hash: str = Field(primary_key=True)  # sha256 hex of the cookie token
    user_id: str = Field(index=True)
    expires_ts: float


class UserSecret(SQLModel, table=True):
    user_id: str = Field(primary_key=True)
    name: str = Field(primary_key=True)
    ciphertext: str
    key_id: str = Field(default="")  # B54: "" == legacy raw-sha256; "pbkdf2-sha256/<iters>" == KDF
    updated_ts: float = 0.0


def make_engine(database_url: str):
    """One engine per process. SQLite gets WAL + a sane busy timeout so
    multi-request write bursts don't 'database is locked'."""
    connect_args = {}
    if database_url.startswith("sqlite"):
        connect_args = {"check_same_thread": False, "timeout": 30}
    engine = create_engine(database_url, connect_args=connect_args)
    if database_url.startswith("sqlite"):
        from sqlalchemy import event

        @event.listens_for(engine, "connect")
        def _wal(dbapi_conn, _):  # pragma: no cover — one-liner pragma
            dbapi_conn.execute("PRAGMA journal_mode=WAL")

    return engine


def _migrate_add_run_columns(engine) -> None:
    """Additive runtime migration (B35): create_all never ALTERs an existing
    table, so a `runs` table created before B35 lacks failure_class/attempts.
    Add each MISSING column with its default via ALTER TABLE ADD COLUMN (legal
    on both SQLite and Postgres); a column already present is skipped, so this
    is idempotent and a no-op for a fresh DB create_all just made."""
    from sqlalchemy import inspect as _inspect
    from sqlalchemy import text

    inspector = _inspect(engine)
    if "runs" not in inspector.get_table_names():
        return
    existing = {c["name"] for c in inspector.get_columns("runs")}
    stmts = []
    if "failure_class" not in existing:
        stmts.append("ALTER TABLE runs ADD COLUMN failure_class VARCHAR")
    if "attempts" not in existing:
        stmts.append("ALTER TABLE runs ADD COLUMN attempts INTEGER DEFAULT 0 NOT NULL")
    if "plane_issue_id" not in existing:
        stmts.append("ALTER TABLE runs ADD COLUMN plane_issue_id VARCHAR")
    if "program_id" not in existing:
        stmts.append("ALTER TABLE runs ADD COLUMN program_id VARCHAR")
    if "brief" not in existing:
        stmts.append("ALTER TABLE runs ADD COLUMN brief JSON")
    if "delivery_ref" not in existing:
        stmts.append("ALTER TABLE runs ADD COLUMN delivery_ref VARCHAR DEFAULT '' NOT NULL")
    if not stmts:
        return
    with engine.begin() as conn:
        for stmt in stmts:
            conn.execute(text(stmt))


def _migrate_add_secret_key_id(engine) -> None:
    """Additive B54 migration: create_all never ALTERs an existing table, so a
    usersecret table created before B54 lacks key_id. Add it with the legacy default
    ('' == raw-sha256 read path); a column already present is skipped, so idempotent
    and a no-op for a fresh create_all just made."""
    from sqlalchemy import inspect as _inspect
    from sqlalchemy import text

    inspector = _inspect(engine)
    if "usersecret" not in inspector.get_table_names():
        return
    existing = {c["name"] for c in inspector.get_columns("usersecret")}
    if "key_id" in existing:
        return
    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE usersecret ADD COLUMN key_id VARCHAR DEFAULT '' NOT NULL"))


_QUOTA_COLUMN_SQL = {  # model column -> its ALTER type + default (sqlite affinity)
    "input_chars": "INTEGER DEFAULT 0 NOT NULL",
    "role": "VARCHAR",
    "model": "VARCHAR",
    "cache_read_input_tokens": "INTEGER",
    "cache_creation_input_tokens": "INTEGER",
}


def _migrate_add_quota_columns(engine) -> None:
    """Additive B23 migration: create_all never ALTERs an existing table, so a
    quota_ledger table created before input_chars landed on the model (§6.2,
    graph.py:390) lacks it — every record_quota INSERT then fails 'table
    quota_ledger has no column named input_chars' and every model-mapped read
    fails 'no such column: quota_ledger.input_chars', a schema drift that burned
    runs 488d6e8e/13348fdd/c9b82934. Add it with the model default; a column
    already present is skipped, so idempotent and a no-op for a fresh create_all.
    role/model (usage-row-role-and-model) are nullable additive columns; legacy rows
    read None. The two cache columns are nullable and legacy rows read None."""
    from sqlalchemy import inspect as _inspect
    from sqlalchemy import text

    inspector = _inspect(engine)
    if "quota_ledger" not in inspector.get_table_names():
        return
    existing = {c["name"] for c in inspector.get_columns("quota_ledger")}
    missing = [c for c in _QUOTA_COLUMN_SQL if c not in existing]
    if not missing:
        return
    with engine.begin() as conn:
        for column in missing:
            conn.execute(text(f"ALTER TABLE quota_ledger ADD COLUMN {column} {_QUOTA_COLUMN_SQL[column]}"))


_HALT_COLUMN_SQL = {  # model column -> its ALTER type + default (sqlite affinity)
    "halted": "BOOLEAN DEFAULT 0 NOT NULL",
    "reason": "VARCHAR DEFAULT '' NOT NULL",
    "halted_at": "FLOAT DEFAULT 0.0 NOT NULL",
    "acknowledged_at": "FLOAT DEFAULT 0.0 NOT NULL",
    "evidence_run_id": "VARCHAR DEFAULT '' NOT NULL",
    "skip_reported": "BOOLEAN DEFAULT 0 NOT NULL",
}


def _migrate_add_program_halt_columns(engine) -> None:
    """Additive program-durable-halt migration: create_all never ALTERs an existing
    table, so a program_halts table created before a column landed on the ProgramHalt
    model lacks it — every list_halts/get_halt read then fails 'no such column:
    program_halts.<col>', bricking `loom.plan status` and `resume` (the documented
    un-halt). Covers EVERY non-key column the model declares, not just the newest one:
    the table grew acknowledged_at, evidence_run_id and skip_reported in separate
    steps, so a one-column migration leaves the earliest tables just as bricked.
    Columns already present are skipped, so it is idempotent and a no-op after a fresh
    create_all. A column added to the model must be added here — pinned by
    tests/test_quota_schema_drift.py::test_program_halt_migration_covers_every_model_column."""
    from sqlalchemy import inspect as _inspect
    from sqlalchemy import text

    inspector = _inspect(engine)
    if "program_halts" not in inspector.get_table_names():
        return
    existing = {c["name"] for c in inspector.get_columns("program_halts")}
    missing = [c for c in _HALT_COLUMN_SQL if c not in existing]
    if not missing:
        return
    with engine.begin() as conn:
        for column in missing:
            conn.execute(text(
                f"ALTER TABLE program_halts ADD COLUMN {column} {_HALT_COLUMN_SQL[column]}"))


def init_db(engine) -> None:
    importlib.import_module("loom.plan.edges")  # register issue_edges in SQLModel.metadata
    importlib.import_module("loom.local_board")  # register local_board_* tables (BOARD_BACKEND=local)

    SQLModel.metadata.create_all(engine)
    _migrate_add_run_columns(engine)
    _migrate_add_secret_key_id(engine)
    _migrate_add_quota_columns(engine)
    _migrate_add_program_halt_columns(engine)


class RunStatus(str, enum.Enum):
	"""GRAPH-SPEC §5.1 run lifecycle — exactly these nine values."""

	queued = "queued"
	running = "running"
	awaiting_approval = "awaiting_approval"
	resuming = "resuming"
	quota_paused = "quota_paused"
	resource_paused = "resource_paused"
	done = "done"
	failed = "failed"
	cancelled = "cancelled"


class Run(SQLModel, table=True):
	"""GRAPH-SPEC §8 — additive; runs carry repo_url directly (no projects in E2)."""

	__tablename__ = "runs"

	run_id: str = Field(default_factory=lambda: uuid.uuid4().hex, primary_key=True)
	user_id: str = Field(index=True)
	need: str = ""
	repo_url: str = ""
	status: RunStatus = Field(default=RunStatus.queued, index=True)
	pgid: int | None = None
	proc_start_ts: float | None = None
	resuming_ts: float | None = None
	pause_state: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
	pending_gate: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON))
	failure_class: str | None = None
	attempts: int = 0
	plane_issue_id: str | None = Field(default=None, index=True)
	program_id: str | None = Field(default=None, index=True)
	brief: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON))
	delivery_ref: str = ""  # merged PR reference (e.g. "owner/repo#7") recorded at ship; "" == nothing delivered
	created_ts: float = 0.0
	updated_ts: float = 0.0


class SubmissionStatus(str, enum.Enum):
	"""Where a submitted program brief stands; everything but planning is final."""

	planning = "planning"
	planned = "planned"
	refused = "refused"
	failed = "failed"


class BriefSubmission(SQLModel, table=True):
	"""One program brief submitted over the server API, written before planning starts."""

	__tablename__ = "brief_submissions"

	submission_id: str = Field(default_factory=lambda: uuid.uuid4().hex, primary_key=True)
	user_id: str = Field(index=True)
	brief: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
	status: SubmissionStatus = Field(default=SubmissionStatus.planning, index=True)
	reason: str = ""  # the planner's refusal text or the failure; "" while planning or planned
	program_id: str = ""  # "" == no program was saved
	created_ts: float = 0.0
	updated_ts: float = 0.0


class WebhookEvent(SQLModel, table=True):
	"""GRAPH-SPEC §7 idempotency ledger (E5) — dedup by event id."""

	__tablename__ = "webhook_events"

	event_id: str = Field(primary_key=True)
	received_ts: float = 0.0


class QuotaLedger(SQLModel, table=True):
	"""GRAPH-SPEC §6.2 — wall-clock quota rows; the graph inserts one per run_agent."""

	__tablename__ = "quota_ledger"

	id: int | None = Field(default=None, primary_key=True)
	user_id: str = Field(index=True)
	run_id: str = Field(index=True)
	input_tokens: int = 0
	output_tokens: int = 0
	input_chars: int = 0
	role: str | None = None  # emitting role (vp/pm/planner/implementer/reviewer); None == unattributed/legacy
	model: str | None = None  # model the caller requested for this call; None == unattributed/legacy
	cache_read_input_tokens: int | None = None  # input read from cache; None == not recorded; never part of a cap or spend total
	cache_creation_input_tokens: int | None = None  # input written to cache; None == not recorded; never part of a cap or spend total
	ts: float = 0.0


# quota_ledger.role values for program-planning model calls (written by loom.plan.__main__
# _usage_recorder with run_id == the brief's config_answers['program']; read by the
# `loom.plan status` planning-spend figure). One definition, shared by writer and reader.
PROGRAM_PLANNER_ROLE = "program_planner"
BATTERY_AUTHOR_ROLE = "program_battery_author"


def record_quota(
	session: Session,
	*,
	user_id: str,
	run_id: str,
	input_tokens: int,
	output_tokens: int,
	input_chars: int = 0,
	role: str | None = None,
	model: str | None = None,
	cache_read_input_tokens: int | None = None,
	cache_creation_input_tokens: int | None = None,
	now: Callable[[], float] = time.time,
) -> QuotaLedger:
	"""Append a wall-clock quota row (§6.2). ``now=`` is the injectable seam —
	no bare time reachable from tests.
	role/model are explicit caller context; omitted == None, never inferred.
	Omitted cache figures == None (not recorded)."""
	entry = QuotaLedger(
		user_id=user_id,
		run_id=run_id,
		input_tokens=input_tokens,
		output_tokens=output_tokens,
		input_chars=input_chars,
		role=role,
		model=model,
		cache_read_input_tokens=cache_read_input_tokens,
		cache_creation_input_tokens=cache_creation_input_tokens,
		ts=now(),
	)
	session.add(entry)
	session.commit()
	session.refresh(entry)
	return entry


def quota_since(session: Session, user_id: str, since_ts: float) -> tuple[int, int]:
	"""Aggregate (input_tokens, output_tokens) for user_id over the wall-clock
	window ts >= since_ts (§6.2 window boundary is wall-clock)."""
	rows = session.exec(
		select(QuotaLedger).where(
			QuotaLedger.user_id == user_id, QuotaLedger.ts >= since_ts
		)
	).all()
	return sum(r.input_tokens for r in rows), sum(r.output_tokens for r in rows)


def run_spend(session: Session, run_id: str) -> int:
	"""Cumulative recorded token spend for ONE run — sum of every quota_ledger
	row's input+output (§6.2). The between-node budget guard's ledger read;
	run-scoped, never user/window-scoped like quota_since."""
	rows = session.exec(select(QuotaLedger).where(QuotaLedger.run_id == run_id)).all()
	return sum(r.input_tokens + r.output_tokens for r in rows)
