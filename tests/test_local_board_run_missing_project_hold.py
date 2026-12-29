"""Hermetic local-board missing-project hold tests — SIMULATION E14 (environment
failure → typed hold, never driven) + B48 (loud typed pause, one event per hold).

Under BOARD_BACKEND=local, an unfinished run whose checkpoint plane_refs name a
project the local board does not hold is parked as resource_paused with
pending_gate.kind == LOCAL_BOARD_PROJECT_MISSING_HOLD_KIND and refused by every
resume path.
"""

import json
from pathlib import Path

import pytest
from sqlmodel import Session

from loom.config import config, reset_config
from loom.core import graph_main, reconciler
from loom.core.events import (
    LOCAL_BOARD_PROJECT_MISSING_HOLD_KIND,
    event_run_held_local_board_project_missing,
)
from loom.core.graph import GraphDeps
from loom.local_board import LocalBoard
from loom.plane.schemas import ProjectCreate
from loom.runner import Runner
from loom.runner.local_board_hold import HOLD_REASON
from loom.runner.resume import (
    GRAPH_RESUME_ARGV,
    ResumeOutcome,
    reap_then_claim,
    reclaim_stale_resuming,
)
from loom.server.runs import boot_pass, claim_running_and_resume
from loom.storage import Run, RunStatus, init_db, make_engine
from tests.conftest import FakeClock

pytestmark = pytest.mark.unit

GHOST_REFS = [("ghost-proj", "iss-1")]


# ── local fakes (test_reconciler.py shapes — no conftest edits) ───────────────


class FakeProc:
    def __init__(self, pid=1, returncode=None):
        self.pid = pid
        self._returncode = returncode

    def poll(self):
        return self._returncode


class FakeSpawn:
    def __init__(self, proc=None):
        self._proc = proc or FakeProc()
        self.calls = []

    def __call__(self, argv):
        self.calls.append(argv)
        return self._proc


# ── harness ───────────────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _hermetic_env(tmp_path: Path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(state / "ck.sqlite"))
    monkeypatch.delenv("BOARD_BACKEND", raising=False)
    reset_config()
    yield
    reset_config()


def _local(monkeypatch) -> None:
    monkeypatch.setenv("BOARD_BACKEND", "local")
    reset_config()


def _make_engine(tmp_path: Path, name: str = "loom.db"):
    engine = make_engine(f"sqlite:///{tmp_path / name}")
    init_db(engine)
    return engine


def _make_runner(spawn: FakeSpawn, clock: FakeClock):
    return Runner(
        per_user_max_parallel=4,
        max_parallel_agents=8,
        spawn=spawn,
        killpg=lambda _pgid, _sig: None,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
    )


def _insert_run(engine, run_id: str, status: RunStatus, *, user_id: str = "u", **fields):
    with Session(engine) as session:
        session.add(Run(run_id=run_id, user_id=user_id, status=status, **fields))
        session.commit()


def _get_run(engine, run_id: str) -> Run:
    with Session(engine) as session:
        return session.get(Run, run_id)


def _events(tmp_path: Path) -> list[dict]:
    path = tmp_path / "state" / "events.jsonl"
    if not path.exists():
        return []
    rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    return [r for r in rows if r["kind"] == event_run_held_local_board_project_missing]


def _assert_held(engine, run_id: str) -> None:
    run = _get_run(engine, run_id)
    assert run.status == RunStatus.resource_paused
    assert run.pending_gate["kind"] == LOCAL_BOARD_PROJECT_MISSING_HOLD_KIND
    assert run.pending_gate["missing_project_ids"] == ["ghost-proj"]


# ── tests ─────────────────────────────────────────────────────────────────────


def test_boot_pass_holds_running_run_missing_local_project(tmp_path: Path, monkeypatch) -> None:
    """SIMULATION E14: boot_pass meets a running row whose checkpoint project is
    absent from the local board — it is held (resource_paused, typed kind),
    never resubmitted, with exactly one typed hold event."""
    _local(monkeypatch)
    monkeypatch.setattr(reconciler, "_checkpoint_refs", lambda _rid: GHOST_REFS)
    engine = _make_engine(tmp_path)
    clock = FakeClock()
    spawn = FakeSpawn()
    runner = _make_runner(spawn, clock)
    _insert_run(engine, "r1", RunStatus.running)

    reconciler.boot(engine, runner, now=clock.monotonic)

    assert spawn.calls == []
    _assert_held(engine, "r1")
    events = _events(tmp_path)
    assert len(events) == 1
    assert events[0]["run_id"] == "r1"
    assert events[0]["detail"]["reason"] == HOLD_REASON
    assert events[0]["detail"]["resume_path"] == "claim_running_and_resume"
    assert events[0]["detail"]["prior_status"] == "running"


def test_tick_holds_claimable_run_and_never_calls_plane(tmp_path: Path, monkeypatch) -> None:
    """SIMULATION E14: tick (a) holds a claimable run before _reconcile_run touches
    the board; a second tick keeps it held and emits no repeat event (B48)."""
    _local(monkeypatch)
    engine = _make_engine(tmp_path)
    clock = FakeClock()
    spawn = FakeSpawn()
    runner = _make_runner(spawn, clock)
    _insert_run(engine, "r2", RunStatus.resource_paused, pending_gate={"resume_after": 0})

    reconciler.tick(engine, runner, LocalBoard(engine),
                    refs_for=lambda _r: GHOST_REFS, now=clock.monotonic)

    assert spawn.calls == []
    _assert_held(engine, "r2")
    assert len(_events(tmp_path)) == 1
    assert _events(tmp_path)[0]["detail"]["resume_path"] == "reconciler_tick"

    reconciler.tick(engine, runner, LocalBoard(engine),
                    refs_for=lambda _r: GHOST_REFS, now=clock.monotonic)

    assert spawn.calls == []
    _assert_held(engine, "r2")
    assert len(_events(tmp_path)) == 1


def test_every_resume_path_refuses_held_run(tmp_path: Path, monkeypatch) -> None:
    """SIMULATION E14: once held, reap_then_claim, claim_running_and_resume, a
    further boot pass and a tick all refuse the run — nothing is spawned."""
    _local(monkeypatch)
    monkeypatch.setattr(reconciler, "_checkpoint_refs", lambda _rid: GHOST_REFS)
    engine = _make_engine(tmp_path)
    clock = FakeClock()
    spawn = FakeSpawn()
    runner = _make_runner(spawn, clock)
    _insert_run(engine, "r3", RunStatus.running)
    reconciler.boot(engine, runner, now=clock.monotonic)
    _assert_held(engine, "r3")

    assert reap_then_claim(runner, engine, "r3", now=clock.monotonic) == ResumeOutcome.NOT_CLAIMED
    assert claim_running_and_resume(engine, runner, "r3", "u", now=clock.monotonic) is False
    reconciler.boot(engine, runner, now=clock.monotonic)
    reconciler.tick(engine, runner, LocalBoard(engine),
                    refs_for=lambda _r: GHOST_REFS, now=clock.monotonic)

    assert spawn.calls == []
    _assert_held(engine, "r3")
    assert len(_events(tmp_path)) == 1


def test_stale_resuming_reclaim_holds(tmp_path: Path, monkeypatch) -> None:
    """SIMULATION E14: a lease-expired resuming row whose checkpoint project is
    absent from the local board is held by reclaim_stale_resuming, never re-claimed."""
    _local(monkeypatch)
    monkeypatch.setattr(reconciler, "_checkpoint_refs", lambda _rid: GHOST_REFS)
    engine = _make_engine(tmp_path)
    clock = FakeClock()
    lease = config().claim_lease_sec
    clock.t = float(lease) * 10 + 1000.0
    spawn = FakeSpawn()
    runner = _make_runner(spawn, clock)
    _insert_run(engine, "r4", RunStatus.resuming, resuming_ts=0.0)

    outcome = reclaim_stale_resuming(runner, engine, "r4", now=clock.monotonic,
                                     claim_lease_sec=lease)

    assert outcome == ResumeOutcome.NOT_CLAIMED
    assert spawn.calls == []
    _assert_held(engine, "r4")
    events = _events(tmp_path)
    assert len(events) == 1
    assert events[0]["detail"]["resume_path"] == "reclaim_stale_resuming"
    assert events[0]["detail"]["prior_status"] == "resuming"


def test_midlife_orphan_holds(tmp_path: Path, monkeypatch) -> None:
    """SIMULATION E14: tick (f) midlife reclaim of a dead running row whose
    checkpoint project is absent from the local board holds it, never resubmits."""
    _local(monkeypatch)
    monkeypatch.setattr(reconciler, "_checkpoint_refs", lambda _rid: GHOST_REFS)
    engine = _make_engine(tmp_path)
    clock = FakeClock()
    spawn = FakeSpawn()
    runner = _make_runner(spawn, clock)
    _insert_run(engine, "r5", RunStatus.running, pgid=4242, proc_start_ts=1.0,
                created_ts=0.0)

    reconciler.tick(engine, runner, LocalBoard(engine), refs_for=lambda _r: GHOST_REFS,
                    now=clock.monotonic, proc_alive=lambda _p: False)

    assert spawn.calls == []
    _assert_held(engine, "r5")
    events = _events(tmp_path)
    assert len(events) == 1
    assert events[0]["detail"]["resume_path"] == "claim_running_and_resume"


def _refuse_agent(*_args, **_kwargs):
    raise AssertionError("a held run must never drive an agent")


def test_graph_main_resume_holds_without_driving(tmp_path: Path, monkeypatch) -> None:
    """SIMULATION E14: `graph_main --resume` on a run whose checkpoint project is
    absent from the local board holds it and exits 0 without driving the graph."""
    _local(monkeypatch)
    monkeypatch.setattr(reconciler, "_checkpoint_refs", lambda _rid: GHOST_REFS)
    engine = _make_engine(tmp_path)
    _insert_run(engine, "r6", RunStatus.resuming)
    deps = GraphDeps(plane=LocalBoard(engine), engine=engine, run_agent=_refuse_agent)

    assert graph_main.main(["--resume", "r6"], deps=deps) == 0

    _assert_held(engine, "r6")
    events = _events(tmp_path)
    assert len(events) == 1
    assert events[0]["detail"]["resume_path"] == "graph_main_resume"


def test_present_local_project_resumes_unchanged(tmp_path: Path, monkeypatch) -> None:
    """SIMULATION E14: under BOARD_BACKEND=local a run whose checkpoint project IS
    on the local board is not held — boot_pass claims and resumes it as before."""
    _local(monkeypatch)
    engine = _make_engine(tmp_path)
    pid = LocalBoard(engine).create_project(ProjectCreate(name="Present", identifier="PRES")).id
    monkeypatch.setattr(reconciler, "_checkpoint_refs", lambda _rid: [(pid, "iss")])
    clock = FakeClock()
    spawn = FakeSpawn()
    runner = _make_runner(spawn, clock)
    _insert_run(engine, "r7", RunStatus.running)

    boot_pass(engine, runner, now=clock.monotonic)  # default proc_start_time → treated dead

    assert spawn.calls == [GRAPH_RESUME_ARGV("r7")]
    assert _get_run(engine, "r7").status == RunStatus.resuming
    assert _events(tmp_path) == []


def _refs_must_not_be_read(_rid):
    raise AssertionError("the Plane-default guard must not read checkpoint refs")


@pytest.mark.usefixtures("plane_board")
def test_plane_default_backend_unchanged(tmp_path: Path, monkeypatch) -> None:
    """SIMULATION E14 regression lock: with BOARD_BACKEND=plane the
    guard is inert — no checkpoint read, no hold, boot_pass resumes as before."""
    monkeypatch.setattr(reconciler, "_checkpoint_refs", _refs_must_not_be_read)
    engine = _make_engine(tmp_path)
    clock = FakeClock()
    spawn = FakeSpawn()
    runner = _make_runner(spawn, clock)
    _insert_run(engine, "r8", RunStatus.running)

    boot_pass(engine, runner, now=clock.monotonic)

    assert spawn.calls == [GRAPH_RESUME_ARGV("r8")]
    assert _get_run(engine, "r8").status == RunStatus.resuming
    assert _events(tmp_path) == []


def test_unset_backend_holds_like_local(tmp_path: Path, monkeypatch) -> None:
    """SIMULATION E14 (board-unset-means-local-everywhere): BOARD_BACKEND unset takes the
    local-board path, so a running row whose checkpoint project is absent is held."""
    monkeypatch.setattr(reconciler, "_checkpoint_refs", lambda _rid: GHOST_REFS)
    engine = _make_engine(tmp_path)
    clock = FakeClock()
    spawn = FakeSpawn()
    runner = _make_runner(spawn, clock)
    _insert_run(engine, "r1", RunStatus.running)

    reconciler.boot(engine, runner, now=clock.monotonic)

    assert spawn.calls == []
    _assert_held(engine, "r1")
