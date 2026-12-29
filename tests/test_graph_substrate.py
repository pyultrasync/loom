"""Substrate tests for the E2 graph foundation slice.

GRAPH-SPEC.md v4 §6.1/§6.2 (event ledger + work-failure records), §8 (runs/
webhook_events/quota_ledger tables), §1 (graph_checkpoint_path).
SIMULATION matrix: E10 (quota across the process boundary), E13/E14
(resource/environment pauses write NO failure record).
Hermetic: tmp-path DBs and JSONL, injected clocks, env reset — no ambient env.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlmodel import Session, select

from loom.config import config, reset_config
from loom.core.events import SCHEMA_VERSION, EventLedger
from loom.storage import (
	Run,
	RunStatus,
	WebhookEvent,
	init_db,
	make_engine,
	quota_since,
	record_quota,
)

pytestmark = pytest.mark.unit


def _engine(tmp_path: Path):
	engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
	init_db(engine)
	return engine


def test_ledger_round_trip_and_schema_stability(tmp_path: Path) -> None:
	"""§6.2: append+read round-trip; record keys are stable (E10 flywheel ancestry)."""
	ledger = EventLedger(tmp_path / "events.jsonl", now=lambda: 123.0)
	ledger.append(kind="wave_start", run_id="r1", plan_slug="p1", detail={"a": 1})
	ledger.append(kind="wave_done", run_id="r1")
	rows = ledger.read()
	assert len(rows) == 2
	assert set(rows[0]) == {"schema_version", "ts", "kind", "run_id", "plan_slug", "detail"}
	assert rows[0]["schema_version"] == SCHEMA_VERSION
	assert rows[0]["ts"] == 123.0
	assert rows[0]["kind"] == "wave_start"
	assert rows[0]["detail"] == {"a": 1}
	assert rows[1]["plan_slug"] is None


def test_work_failure_writes_record_pause_does_not(tmp_path: Path) -> None:
	"""§6.1 / E13-E14: WORK failure writes a record; resource/environment PAUSES write none."""
	ledger = EventLedger(tmp_path / "events.jsonl", now=lambda: 1.0)
	assert ledger.record_failure(failure_class="work", run_id="r1", plan_slug="p1") is not None
	assert ledger.record_failure(failure_class="resource", run_id="r1") is None
	assert ledger.record_failure(failure_class="environment", run_id="r1") is None
	rows = ledger.read()
	assert len(rows) == 1
	assert rows[0]["kind"] == "work_failure"
	assert rows[0]["detail"]["failure_class"] == "work"


def test_every_run_status_insertable_and_readable(tmp_path: Path) -> None:
	"""§8: each of the nine runs.status enum values round-trips."""
	assert {s.value for s in RunStatus} == {
		"queued", "running", "awaiting_approval", "resuming", "quota_paused",
		"resource_paused", "done", "failed", "cancelled",
	}
	engine = _engine(tmp_path)
	with Session(engine) as session:
		for st in RunStatus:
			session.add(Run(user_id="u", need="n", repo_url="https://x/y", status=st))
		session.commit()
		rows = session.exec(select(Run)).all()
		assert {r.status for r in rows} == set(RunStatus)


def test_run_json_columns_round_trip(tmp_path: Path) -> None:
	"""§8: pause_state/pending_gate JSON columns round-trip (DB is source of truth, §5.2)."""
	engine = _engine(tmp_path)
	with Session(engine) as session:
		session.add(Run(user_id="u", pause_state={"i1": {"return_state": "Approved"}}))
		session.commit()
		got = session.exec(select(Run)).one()
		assert got.pause_state == {"i1": {"return_state": "Approved"}}
		assert got.pending_gate is None


def test_quota_window_aggregates_with_injected_clock(tmp_path: Path) -> None:
	"""§6.2 / E10: aggregate rows over a wall-clock window using an injected clock."""
	engine = _engine(tmp_path)
	with Session(engine) as session:
		record_quota(session, user_id="u", run_id="r1", input_tokens=10,
					 output_tokens=1, now=lambda: 1000.0)
		record_quota(session, user_id="u", run_id="r1", input_tokens=20,
					 output_tokens=2, now=lambda: 2000.0)
		record_quota(session, user_id="other", run_id="r2", input_tokens=99,
					 output_tokens=9, now=lambda: 2000.0)
		# window [1500, inf) for user u excludes the first row and the other user.
		assert quota_since(session, "u", 1500.0) == (20, 2)
		assert quota_since(session, "u", 0.0) == (30, 3)


def test_webhook_event_keyed_by_event_id(tmp_path: Path) -> None:
	"""§7 (E5): webhook_events keyed by event_id for idempotency."""
	engine = _engine(tmp_path)
	with Session(engine) as session:
		session.add(WebhookEvent(event_id="e1", received_ts=1.0))
		session.commit()
		assert session.get(WebhookEvent, "e1").received_ts == 1.0


def test_graph_checkpoint_path_default(monkeypatch) -> None:
	"""§1: default checkpoint path, independent of ambient env."""
	monkeypatch.delenv("GRAPH_CHECKPOINT_PATH", raising=False)
	reset_config()
	try:
		assert config().graph_checkpoint_path == Path("work/state/checkpoints.sqlite")
	finally:
		reset_config()


def test_graph_checkpoint_path_env_override(monkeypatch) -> None:
	"""§1: env override of the checkpoint path."""
	monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", "/tmp/ckpt.sqlite")
	reset_config()
	try:
		assert config().graph_checkpoint_path == Path("/tmp/ckpt.sqlite")
	finally:
		reset_config()
