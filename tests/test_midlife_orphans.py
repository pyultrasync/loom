"""Hermetic B43 midlife-orphan reclaim tests — reconciler.tick identity-probes
each `running` row and reclaims dead ones through boot_pass's SHARED §5.4 probe +
CAS claim path, without a server restart.

SIMULATION R1 (server-restart recovery — here the restart-free, mid-life
complement): a `running` row whose process was hard-killed (2026-08-03 crash
probe) sits `running` forever; the periodic tick identity-probes it and resumes
the dead ones, while a live/identity-matching row, a still-resident healthy row,
a freshly-spawned row inside the age guard, and a row that never registered its
identity are all left untouched (no reclaim, no kill).
"""

import pytest
from sqlmodel import Session

from loom.config import reset_config
from loom.core import reconciler
from loom.runner import Runner
from loom.runner.resume import GRAPH_RESUME_ARGV
from loom.runner.runner import RunStatus as RRunStatus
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


def _make_runner(spawn, clock, killpg_calls=None):
    calls = killpg_calls if killpg_calls is not None else []
    return Runner(
        per_user_max_parallel=4,
        max_parallel_agents=8,
        spawn=spawn,
        killpg=lambda pgid, sig: calls.append((pgid, sig)),
        sleep=clock.sleep,
        monotonic=clock.monotonic,
    )


def _insert(engine, run_id, status, *, created_ts, user_id="u", pgid=None, proc_start_ts=None):
    with Session(engine) as session:
        session.add(Run(run_id=run_id, user_id=user_id, status=status, created_ts=created_ts,
                        pgid=pgid, proc_start_ts=proc_start_ts))
        session.commit()


def _get(engine, run_id):
    with Session(engine) as session:
        return session.get(Run, run_id)


def _tick(engine, runner, **kw):
    reconciler.tick(engine, runner, FakePlane(), refs_for=lambda rid: [], **kw)


@pytest.mark.usefixtures("plane_board")
def test_dead_running_row_is_reclaimed(tmp_path):
    """SIMULATION R1: a `running` row whose pgid is dead is boot-claimed via the
    shared CAS path (running->resuming) and resumed exactly once."""
    reset_config()
    engine = _make_engine(tmp_path)
    clock = FakeClock()
    clock.t = 10_000.0
    _insert(engine, "dead", RunStatus.running, created_ts=clock.t - 500,
            pgid=5001, proc_start_ts=100.0)
    spawn = FakeSpawn()
    runner = _make_runner(spawn, clock)

    _tick(engine, runner, now=clock.monotonic, wall_now=clock.monotonic,
          proc_alive=lambda pgid: False, proc_start_time=lambda pgid: None)

    assert spawn.calls == [GRAPH_RESUME_ARGV("dead")]
    row = _get(engine, "dead")
    assert row.status == RunStatus.resuming
    assert row.resuming_ts == clock.t
    assert runner._runs["dead"].status == RRunStatus.RUNNING


def test_live_matching_row_is_untouched(tmp_path):
    """SIMULATION R1: a `running` row whose pgid is alive AND whose recorded
    identity still matches is a genuine running orphan — never reclaimed, never killed."""
    reset_config()
    engine = _make_engine(tmp_path)
    clock = FakeClock()
    clock.t = 10_000.0
    _insert(engine, "live", RunStatus.running, created_ts=clock.t - 500,
            pgid=6001, proc_start_ts=200.0)
    spawn = FakeSpawn()
    killpg_calls = []
    runner = _make_runner(spawn, clock, killpg_calls)

    _tick(engine, runner, now=clock.monotonic, wall_now=clock.monotonic,
          proc_alive=lambda pgid: True, proc_start_time=lambda pgid: 200.0)

    assert spawn.calls == []
    assert killpg_calls == []
    assert _get(engine, "live").status == RunStatus.running


def test_fresh_running_row_within_age_guard_is_untouched(tmp_path):
    """SIMULATION R1: a `running` row younger than QUEUED_CLAIM_AGE_SEC is spared —
    a just-spawned row whose identity is still registering is never falsely reclaimed."""
    reset_config()
    engine = _make_engine(tmp_path)
    clock = FakeClock()
    clock.t = 10_000.0
    _insert(engine, "fresh", RunStatus.running, created_ts=clock.t - 5,
            pgid=7001, proc_start_ts=9_999.0)
    spawn = FakeSpawn()
    runner = _make_runner(spawn, clock)

    _tick(engine, runner, now=clock.monotonic, wall_now=clock.monotonic,
          proc_alive=lambda pgid: False, proc_start_time=lambda pgid: None)

    assert spawn.calls == []
    assert _get(engine, "fresh").status == RunStatus.running


def test_resident_running_row_is_untouched(tmp_path):
    """SIMULATION R1: a run this server still tracks as RUNNING is healthy — the
    midlife pass skips it even when the injected probe would call it dead."""
    reset_config()
    engine = _make_engine(tmp_path)
    clock = FakeClock()
    clock.t = 10_000.0
    _insert(engine, "res", RunStatus.running, created_ts=clock.t - 500,
            pgid=9001, proc_start_ts=300.0)
    spawn = FakeSpawn()
    runner = _make_runner(spawn, clock)
    runner.submit("u", "res", ["body"])  # resident + RUNNING in THIS server
    assert runner._runs["res"].status == RRunStatus.RUNNING

    _tick(engine, runner, now=clock.monotonic, wall_now=clock.monotonic,
          proc_alive=lambda pgid: False, proc_start_time=lambda pgid: None)

    assert spawn.calls == [["body"]]  # no resume submit added
    assert _get(engine, "res").status == RunStatus.running


@pytest.mark.usefixtures("plane_board")
def test_recycled_pgid_is_reclaimed_without_kill(tmp_path):
    """SIMULATION R1 [F7]: a `running` row whose pgid is alive but whose start time
    diverged (recycled pgid) is treated dead — reclaimed via resume, NEVER signalled."""
    reset_config()
    engine = _make_engine(tmp_path)
    clock = FakeClock()
    clock.t = 10_000.0
    _insert(engine, "recycled", RunStatus.running, created_ts=clock.t - 500,
            pgid=8001, proc_start_ts=300.0)
    spawn = FakeSpawn()
    killpg_calls = []
    runner = _make_runner(spawn, clock, killpg_calls)

    _tick(engine, runner, now=clock.monotonic, wall_now=clock.monotonic,
          proc_alive=lambda pgid: True, proc_start_time=lambda pgid: 999.0)

    assert spawn.calls == [GRAPH_RESUME_ARGV("recycled")]
    assert killpg_calls == []  # recycled pgid must never be signalled [F7]
    assert _get(engine, "recycled").status == RunStatus.resuming


def test_running_row_without_identity_is_untouched(tmp_path):
    """SIMULATION R1: a `running` row that never recorded pgid/proc_start_ts has not
    registered its identity — it is not a reclaim candidate, so it is left untouched."""
    reset_config()
    engine = _make_engine(tmp_path)
    clock = FakeClock()
    clock.t = 10_000.0
    _insert(engine, "noident", RunStatus.running, created_ts=clock.t - 500,
            pgid=None, proc_start_ts=None)
    spawn = FakeSpawn()
    runner = _make_runner(spawn, clock)

    _tick(engine, runner, now=clock.monotonic, wall_now=clock.monotonic,
          proc_alive=lambda pgid: False, proc_start_time=lambda pgid: None)

    assert spawn.calls == []
    assert _get(engine, "noident").status == RunStatus.running
