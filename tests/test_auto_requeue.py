"""Hermetic B35 bounded auto-requeue tests.

Covers reconciler.tick pass (g): failed runs with a transient/environment
failure_class are re-submitted through the CAS path, bounded by a per-run
attempts ceiling and a wall-clock cooldown.  All timing is driven through the
injected wall_now seam — no real sleeps.
"""

import pytest
from sqlalchemy import text
from sqlmodel import Session

from loom.config import reset_config
from loom.core import reconciler
from loom.runner import Runner
from loom.runner.runner import RunStatus as RRunStatus
from loom.server.runs import GRAPH_RUN_ARGV
from loom.storage import Run, RunStatus, init_db, make_engine
from tests.conftest import FakeClock
from tests.fakes.plane import FakePlane

pytestmark = pytest.mark.unit


# ── local fakes ───────────────────────────────────────────────────────────────


class FakeProc:
    def __init__(self, pid=4242):
        self.pid = pid

    def poll(self):
        return None


class FakeSpawn:
    def __init__(self):
        self.calls = []

    def __call__(self, argv):
        self.calls.append(argv)
        return FakeProc()


# ── harness helpers ───────────────────────────────────────────────────────────


def _make_engine(tmp_path, name="loom.db"):
    engine = make_engine(f"sqlite:///{tmp_path / name}")
    init_db(engine)
    return engine


def _make_runner(spawn, clock):
    return Runner(
        per_user_max_parallel=4,
        max_parallel_agents=8,
        spawn=spawn,
        killpg=lambda pgid, sig: None,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
    )


def _insert(engine, run_id, status, *, user_id="u", **fields):
    with Session(engine) as session:
        session.add(Run(run_id=run_id, user_id=user_id, status=status, **fields))
        session.commit()


def _get(engine, run_id):
    with Session(engine) as session:
        return session.get(Run, run_id)


def _tick(engine, runner, clock_t):
    """Drive a single tick with wall_now returning clock_t."""
    reconciler.tick(
        engine, runner, FakePlane(),
        now=lambda: clock_t,
        wall_now=lambda: clock_t,
        refs_for=lambda rid: [],
    )


# ── tests ─────────────────────────────────────────────────────────────────────


def test_transient_run_is_requeued(tmp_path, monkeypatch):
    """SIMULATION E13: failure_class='transient', cooldown elapsed, attempts=0
    → tick flips status failed→queued, attempts→1, submit called with
    GRAPH_RUN_ARGV."""
    monkeypatch.setenv("REQUEUE_COOLDOWN_SEC", "600")
    monkeypatch.setenv("REQUEUE_MAX_ATTEMPTS", "2")
    reset_config()
    engine = _make_engine(tmp_path)
    _insert(engine, "r1", RunStatus.failed,
            failure_class="transient", attempts=0, updated_ts=0.0)
    spawn = FakeSpawn()
    clock = FakeClock()
    runner = _make_runner(spawn, clock)

    _tick(engine, runner, 700.0)  # 700 - 0 = 700 >= 600

    assert spawn.calls == [GRAPH_RUN_ARGV("r1")]
    row = _get(engine, "r1")
    assert row.status == RunStatus.queued
    assert row.attempts == 1
    reset_config()


def test_environment_run_is_requeued(tmp_path, monkeypatch):
    """SIMULATION E14: failure_class='environment', cooldown elapsed, attempts=0
    → tick requeues identically to the transient path."""
    monkeypatch.setenv("REQUEUE_COOLDOWN_SEC", "600")
    monkeypatch.setenv("REQUEUE_MAX_ATTEMPTS", "2")
    reset_config()
    engine = _make_engine(tmp_path)
    _insert(engine, "r2", RunStatus.failed,
            failure_class="environment", attempts=0, updated_ts=0.0)
    spawn = FakeSpawn()
    clock = FakeClock()
    runner = _make_runner(spawn, clock)

    _tick(engine, runner, 700.0)

    assert spawn.calls == [GRAPH_RUN_ARGV("r2")]
    row = _get(engine, "r2")
    assert row.status == RunStatus.queued
    assert row.attempts == 1
    reset_config()


def test_work_run_is_not_requeued(tmp_path, monkeypatch):
    """SIMULATION E13: failure_class='work' → fail-closed; no submit, status
    stays failed.  work-class failures are never eligible for auto-requeue."""
    monkeypatch.setenv("REQUEUE_COOLDOWN_SEC", "600")
    monkeypatch.setenv("REQUEUE_MAX_ATTEMPTS", "2")
    reset_config()
    engine = _make_engine(tmp_path)
    _insert(engine, "r3", RunStatus.failed,
            failure_class="work", attempts=0, updated_ts=0.0)
    spawn = FakeSpawn()
    clock = FakeClock()
    runner = _make_runner(spawn, clock)

    _tick(engine, runner, 700.0)

    assert spawn.calls == []
    assert _get(engine, "r3").status == RunStatus.failed
    reset_config()


def test_null_failure_class_not_requeued(tmp_path, monkeypatch):
    """SIMULATION E13: failure_class=None (NULL — pre-B35 legacy row or missing
    class) → fail-closed; never requeued.  None is not in _REQUEUE_ELIGIBLE."""
    monkeypatch.setenv("REQUEUE_COOLDOWN_SEC", "600")
    monkeypatch.setenv("REQUEUE_MAX_ATTEMPTS", "2")
    reset_config()
    engine = _make_engine(tmp_path)
    _insert(engine, "r4", RunStatus.failed,
            failure_class=None, attempts=0, updated_ts=0.0)
    spawn = FakeSpawn()
    clock = FakeClock()
    runner = _make_runner(spawn, clock)

    _tick(engine, runner, 700.0)

    assert spawn.calls == []
    assert _get(engine, "r4").status == RunStatus.failed
    reset_config()


def test_attempts_ceiling_blocks_requeue(tmp_path, monkeypatch):
    """SIMULATION E13: attempts ceiling (REQUEUE_MAX_ATTEMPTS=2) — a run already
    at the ceiling is not requeued; a two-tick sequence proves the counter
    persists and stops at the ceiling."""
    monkeypatch.setenv("REQUEUE_MAX_ATTEMPTS", "2")
    monkeypatch.setenv("REQUEUE_COOLDOWN_SEC", "10")
    reset_config()
    engine = _make_engine(tmp_path)
    clock = FakeClock()

    # Already AT the ceiling: attempts=2 → not requeued.
    _insert(engine, "ceil", RunStatus.failed,
            failure_class="transient", attempts=2, updated_ts=0.0)
    spawn = FakeSpawn()
    runner = _make_runner(spawn, clock)
    _tick(engine, runner, 100.0)
    assert spawn.calls == []
    assert _get(engine, "ceil").status == RunStatus.failed

    # Two-tick sequence: attempts=0 → tick 1 requeues (→queued, attempts=1)
    # Simulate run re-failing with attempts=1 → tick 2 requeues (attempts→2)
    # Then attempts=2 → tick 3: ceiling hit, no submit.
    _insert(engine, "seq", RunStatus.failed,
            failure_class="transient", attempts=0, updated_ts=0.0)
    spawn2 = FakeSpawn()
    runner2 = _make_runner(spawn2, clock)

    # Tick 1: attempts 0 → queued (attempts→1)
    _tick(engine, runner2, 100.0)
    assert GRAPH_RUN_ARGV("seq") in spawn2.calls
    assert _get(engine, "seq").attempts == 1

    # Re-insert as failed with attempts=1 (simulating the run failing again)
    with Session(engine) as s:
        row = s.get(Run, "seq")
        row.status = RunStatus.failed
        row.updated_ts = 0.0
        s.add(row)
        s.commit()
    spawn3 = FakeSpawn()
    runner3 = _make_runner(spawn3, clock)
    _tick(engine, runner3, 200.0)
    assert GRAPH_RUN_ARGV("seq") in spawn3.calls
    assert _get(engine, "seq").attempts == 2

    # Re-insert as failed with attempts=2 (ceiling)
    with Session(engine) as s:
        row = s.get(Run, "seq")
        row.status = RunStatus.failed
        row.updated_ts = 0.0
        s.add(row)
        s.commit()
    spawn4 = FakeSpawn()
    runner4 = _make_runner(spawn4, clock)
    _tick(engine, runner4, 300.0)
    assert spawn4.calls == []
    assert _get(engine, "seq").status == RunStatus.failed
    reset_config()


def test_cooldown_boundaries(tmp_path, monkeypatch):
    """SIMULATION E13: REQUEUE_COOLDOWN_SEC=600, updated_ts=1000.0.
    wall_now=1599 (599s elapsed) → not requeued; wall_now=1600 (600s elapsed)
    → requeued exactly at boundary.  All timing via injected wall_now."""
    monkeypatch.setenv("REQUEUE_COOLDOWN_SEC", "600")
    monkeypatch.setenv("REQUEUE_MAX_ATTEMPTS", "2")
    reset_config()
    engine = _make_engine(tmp_path)
    clock = FakeClock()

    # 599s < 600 cooldown → not requeued
    _insert(engine, "cool", RunStatus.failed,
            failure_class="transient", attempts=0, updated_ts=1000.0)
    spawn1 = FakeSpawn()
    runner1 = _make_runner(spawn1, clock)
    _tick(engine, runner1, 1599.0)
    assert spawn1.calls == []
    assert _get(engine, "cool").status == RunStatus.failed

    # 600s >= 600 cooldown → requeued
    spawn2 = FakeSpawn()
    runner2 = _make_runner(spawn2, clock)
    _tick(engine, runner2, 1600.0)
    assert spawn2.calls == [GRAPH_RUN_ARGV("cool")]
    assert _get(engine, "cool").status == RunStatus.queued
    reset_config()


def test_knob_override(tmp_path, monkeypatch):
    """SIMULATION E13: REQUEUE_MAX_ATTEMPTS=1 and REQUEUE_COOLDOWN_SEC=10
    override via monkeypatch+reset_config() — behavior tracks the override:
    attempts=1 → ceiling (not requeued); fresh run with short cooldown → requeued."""
    monkeypatch.setenv("REQUEUE_MAX_ATTEMPTS", "1")
    monkeypatch.setenv("REQUEUE_COOLDOWN_SEC", "10")
    reset_config()
    engine = _make_engine(tmp_path)
    clock = FakeClock()

    # At ceiling with the overridden knob (max=1)
    _insert(engine, "k1", RunStatus.failed,
            failure_class="transient", attempts=1, updated_ts=0.0)
    spawn1 = FakeSpawn()
    runner1 = _make_runner(spawn1, clock)
    _tick(engine, runner1, 100.0)
    assert spawn1.calls == []
    assert _get(engine, "k1").status == RunStatus.failed

    # Short cooldown (10s) — eligible after only 11s
    _insert(engine, "k2", RunStatus.failed,
            failure_class="environment", attempts=0, updated_ts=50.0)
    spawn2 = FakeSpawn()
    runner2 = _make_runner(spawn2, clock)
    _tick(engine, runner2, 61.0)  # 61 - 50 = 11 >= 10
    assert spawn2.calls == [GRAPH_RUN_ARGV("k2")]
    assert _get(engine, "k2").status == RunStatus.queued
    reset_config()


def test_migration_safety_and_null_fail_closed(tmp_path, monkeypatch):
    """SIMULATION E13: migration-safety end-to-end — build a pre-B35 runs table
    (without failure_class/attempts columns), insert a legacy failed row, run
    init_db (which calls _migrate_add_run_columns), then assert the migrated row
    reads attempts==0 and failure_class is None; and that a subsequent tick does
    NOT requeue it (fail-closed by construction)."""
    monkeypatch.setenv("REQUEUE_COOLDOWN_SEC", "600")
    monkeypatch.setenv("REQUEUE_MAX_ATTEMPTS", "2")
    reset_config()

    engine = make_engine(f"sqlite:///{tmp_path / 'legacy.db'}")

    # Create a minimal pre-B35 schema without failure_class/attempts columns.
    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE runs ("
            "  run_id VARCHAR NOT NULL PRIMARY KEY,"
            "  user_id VARCHAR NOT NULL,"
            "  need VARCHAR DEFAULT '',"
            "  repo_url VARCHAR DEFAULT '',"
            "  status VARCHAR NOT NULL,"
            "  pgid INTEGER,"
            "  proc_start_ts REAL,"
            "  resuming_ts REAL,"
            "  pause_state JSON,"
            "  pending_gate JSON,"
            "  created_ts REAL DEFAULT 0.0,"
            "  updated_ts REAL DEFAULT 0.0"
            ")"
        ))
        conn.execute(text(
            "INSERT INTO runs (run_id, user_id, status, updated_ts) "
            "VALUES ('leg1', 'u', 'failed', 0.0)"
        ))

    # Running init_db should apply _migrate_add_run_columns and add missing columns.
    init_db(engine)

    # The migrated row must have attempts==0 and failure_class is None.
    row = _get(engine, "leg1")
    assert row is not None
    assert row.attempts == 0
    assert row.failure_class is None

    # A subsequent tick must NOT requeue the NULL-class row (fail-closed).
    clock = FakeClock()
    spawn = FakeSpawn()
    runner = _make_runner(spawn, clock)
    _tick(engine, runner, 700.0)
    assert spawn.calls == []
    assert _get(engine, "leg1").status == RunStatus.failed
    reset_config()


def test_resident_guard(tmp_path, monkeypatch):
    """SIMULATION E13: run already resident in runner._runs → not re-submitted
    even when otherwise eligible (failure_class='transient', cooldown elapsed,
    attempts=0)."""
    monkeypatch.setenv("REQUEUE_COOLDOWN_SEC", "600")
    monkeypatch.setenv("REQUEUE_MAX_ATTEMPTS", "2")
    reset_config()
    engine = _make_engine(tmp_path)
    _insert(engine, "res1", RunStatus.failed,
            failure_class="transient", attempts=0, updated_ts=0.0)
    spawn = FakeSpawn()
    clock = FakeClock()
    runner = _make_runner(spawn, clock)

    # Pre-populate runner._runs with a fake entry so the resident check fires.
    from loom.runner.runner import RunState
    rs = RunState(user_id="u", run_id="res1", status=RRunStatus.RUNNING)
    rs.proc = FakeProc()  # reap() calls proc.poll() on RUNNING states
    runner._runs["res1"] = rs

    _tick(engine, runner, 700.0)

    assert spawn.calls == []
    assert _get(engine, "res1").status == RunStatus.failed
    reset_config()
