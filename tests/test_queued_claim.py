"""Hermetic B42 stale-queued claim tests — reconciler.tick claims a QUEUED run
whose creator died at the parallel cap, without a server restart.

SIMULATION R1 (server-restart recovery — here the restart-free complement):
a queued run older than QUEUED_CLAIM_AGE_SEC is fresh-submitted by the periodic
tick; a just-created run is left for create_run's own in-flight submit; a run
that left `queued` under the tick (CAS rowcount 0) is never submitted.
"""

import pytest
from sqlalchemy import update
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


def _make_engine(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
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


def _insert(engine, run_id, status, *, created_ts, user_id="u"):
    with Session(engine) as session:
        session.add(Run(run_id=run_id, user_id=user_id, status=status, created_ts=created_ts))
        session.commit()


def _get(engine, run_id):
    with Session(engine) as session:
        return session.get(Run, run_id)


def test_stale_queued_run_is_claimed(tmp_path):
    """SIMULATION R1: a QUEUED run older than the age guard is fresh-submitted by
    the tick with EXACTLY the GRAPH_RUN_ARGV fresh-run argv (never a resume argv)."""
    reset_config()
    engine = _make_engine(tmp_path)
    clock = FakeClock()
    clock.t = 10_000.0
    _insert(engine, "stale", RunStatus.queued, created_ts=clock.t - 200)  # age 200s > 120
    spawn = FakeSpawn()
    runner = _make_runner(spawn, clock)

    reconciler.tick(engine, runner, FakePlane(), now=clock.monotonic,
                    wall_now=clock.monotonic, refs_for=lambda rid: [])

    assert spawn.calls == [GRAPH_RUN_ARGV("stale")]  # fresh argv, exactly once — drift to resume fails loud
    assert runner._runs["stale"].status == RRunStatus.RUNNING


def test_fresh_queued_run_is_not_claimed(tmp_path):
    """SIMULATION R1: a QUEUED run younger than the age guard is left alone so the
    tick never races create_run's own in-flight submit."""
    reset_config()
    engine = _make_engine(tmp_path)
    clock = FakeClock()
    clock.t = 10_000.0
    _insert(engine, "fresh", RunStatus.queued, created_ts=clock.t - 5)  # age 5s < 120
    spawn = FakeSpawn()
    runner = _make_runner(spawn, clock)

    reconciler.tick(engine, runner, FakePlane(), now=clock.monotonic,
                    wall_now=clock.monotonic, refs_for=lambda rid: [])

    assert spawn.calls == []
    assert "fresh" not in runner._runs
    assert _get(engine, "fresh").status == RunStatus.queued


def test_running_run_is_untouched(tmp_path):
    """SIMULATION R1: a RUNNING run is never a claim candidate (status != queued)."""
    reset_config()
    engine = _make_engine(tmp_path)
    clock = FakeClock()
    clock.t = 10_000.0
    _insert(engine, "run1", RunStatus.running, created_ts=clock.t - 500)  # old but running
    spawn = FakeSpawn()
    runner = _make_runner(spawn, clock)

    reconciler.tick(engine, runner, FakePlane(), now=clock.monotonic,
                    wall_now=clock.monotonic, refs_for=lambda rid: [])

    assert spawn.calls == []
    assert "run1" not in runner._runs
    assert _get(engine, "run1").status == RunStatus.running


def test_cas_loser_is_not_submitted(tmp_path):
    """SIMULATION R1: a row that leaves `queued` after being listed as a candidate
    loses the WHERE status==queued CAS (rowcount 0) and is NEVER submitted."""
    reset_config()
    engine = _make_engine(tmp_path)
    clock = FakeClock()
    clock.t = 10_000.0
    _insert(engine, "loser", RunStatus.queued, created_ts=clock.t - 200)
    spawn = FakeSpawn()
    runner = _make_runner(spawn, clock)

    # wall_now() is called once for the threshold, then again to stamp updated_ts on
    # the claim UPDATE; on that second call flip the row out of `queued` (row changed
    # underneath) so the CAS matches 0 rows and the runner is never submitted to.
    seen = {"n": 0}

    def racing_wall_now():
        seen["n"] += 1
        if seen["n"] >= 2:
            with Session(engine) as session:
                session.exec(
                    update(Run).where(Run.run_id == "loser").values(status=RunStatus.cancelled)
                )
                session.commit()
        return clock.t

    reconciler.tick(engine, runner, FakePlane(), now=clock.monotonic,
                    wall_now=racing_wall_now, refs_for=lambda rid: [])

    assert spawn.calls == []  # rowcount-0 loser produces zero runner submits
    assert "loser" not in runner._runs
    assert _get(engine, "loser").status == RunStatus.cancelled


@pytest.fixture(autouse=True)
def _hermetic_events(tmp_path, monkeypatch):
    """Point graph_checkpoint_path into tmp so the reconciler's stale-queued-claim
    event ledger (checkpoint dir / events.jsonl) never writes into the repo."""
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "checkpoints.sqlite"))
    reset_config()
    yield
    reset_config()


def _read_events(tmp_path):
    from loom.core.events import EventLedger

    return EventLedger(tmp_path / "state" / "events.jsonl").read()


def test_stale_queued_claim_emits_typed_event(tmp_path):
    """SIMULATION R1: claiming an orphaned queued run emits EXACTLY one
    stale_queued_run_claimed event carrying the reconciliation reason
    (No-silent-seams); a fresh (unclaimed) run emits none."""
    reset_config()
    engine = _make_engine(tmp_path)
    clock = FakeClock()
    clock.t = 10_000.0
    _insert(engine, "orphan", RunStatus.queued, created_ts=clock.t - 200)  # > 120
    _insert(engine, "young", RunStatus.queued, created_ts=clock.t - 5)  # < 120
    spawn = FakeSpawn()
    runner = _make_runner(spawn, clock)

    reconciler.tick(engine, runner, FakePlane(), now=clock.monotonic,
                    wall_now=clock.monotonic, refs_for=lambda rid: [])

    claimed = [e for e in _read_events(tmp_path)
               if e["kind"] == "stale_queued_run_claimed"]
    assert [e["run_id"] for e in claimed] == ["orphan"]  # young never claimed → no event
    assert "QUEUED_CLAIM_AGE_SEC" in claimed[0]["detail"]["reason"]
