"""Runner admission/cancel/quota core. Matrix: S1-3 (spawn as group leader),
R2 (cancel kills group), C2 (per-user cap before global), E10 (quota soft-limit
pause + window rollover). All spawn/kill/clock seams faked — no real processes."""
import signal

import pytest

from loom.core.transports import TokenUsage
from loom.runner import Runner, RunStatus
from tests.conftest import FakeClock

pytestmark = pytest.mark.unit


class FakeProc:
    """Stands in for a Popen group leader: pid + settable returncode."""

    def __init__(self, pid: int) -> None:
        self.pid = pid
        self.returncode: int | None = None

    def poll(self) -> int | None:
        return self.returncode


class FakeSpawn:
    """Records each spawned body and hands out queued FakeProcs in order."""

    def __init__(self, procs: list[FakeProc]) -> None:
        self.procs = list(procs)
        self.bodies: list[object] = []

    def __call__(self, body: object) -> FakeProc:
        self.bodies.append(body)
        return self.procs.pop(0)


def make_runner(per_user: int, global_cap: int, procs: list[FakeProc]):
    clock = FakeClock()
    kills: list[tuple[int, int]] = []
    spawn = FakeSpawn(procs)
    runner = Runner(
        per_user_max_parallel=per_user,
        max_parallel_agents=global_cap,
        spawn=spawn,
        killpg=lambda pgid, sig: kills.append((pgid, sig)),
        sleep=clock.sleep,
        monotonic=clock.monotonic,
    )
    return runner, spawn, kills, clock


def test_submit_registers_running_and_group_tag():
    """Matrix S1-3: submitted run spawns immediately under free caps, records the
    proc's pid as the group pgid, and carries the user:run group tag."""
    proc = FakeProc(pid=4242)
    runner, spawn, _, _ = make_runner(per_user=1, global_cap=2, procs=[proc])

    state = runner.submit("alice", "run-1", ["echo", "body"])

    assert state.status == RunStatus.RUNNING
    assert spawn.bodies == [["echo", "body"]]
    assert state.pgid == proc.pid
    assert state.tag == "alice:run-1"


def test_cancel_kills_group_and_closes_state():
    """Matrix R2: cancel sends SIGTERM to the recorded pgid via the injected
    killpg seam and flips status to CANCELLED — keyed only on signal constants
    and status, never on process output (FakeProc exposes none)."""
    proc = FakeProc(pid=99)
    runner, _, kills, _ = make_runner(per_user=1, global_cap=2, procs=[proc])
    state = runner.submit("alice", "run-1", ["body"])
    assert state.status == RunStatus.RUNNING

    runner.cancel("run-1")

    assert kills == [(99, signal.SIGTERM)]
    assert state.status == RunStatus.CANCELLED


def test_cancel_running_emits_typed_run_cancelled_event():
    """Matrix R2 (cancel-stops-work-frees-slot): cancelling a RUNNING run emits
    exactly one typed run_cancelled event carrying its reason via the injected
    emit seam, colocated with the killpg (no silent seam)."""
    from tests.conftest import FakeClock
    clock = FakeClock()
    events = []
    runner = Runner(
        per_user_max_parallel=1, max_parallel_agents=2,
        spawn=FakeSpawn([FakeProc(pid=77)]),
        killpg=lambda pgid, sig: None,
        sleep=clock.sleep, monotonic=clock.monotonic,
        emit=lambda **kw: events.append(kw),
    )
    runner.submit("alice", "run-1", ["body"])
    runner.cancel("run-1")
    assert events == [{"run_id": "run-1", "reason": "operator_cancel"}]


def test_cancel_not_running_is_noop_no_kill_no_event():
    """Matrix R2 (cancel-stops-work-frees-slot): cancelling a NOT-running (QUEUED)
    run terminates nothing, emits no event, leaves the running slot untouched, and
    raises nothing."""
    from tests.conftest import FakeClock
    clock = FakeClock()
    kills, events = [], []
    runner = Runner(
        per_user_max_parallel=1, max_parallel_agents=2,
        spawn=FakeSpawn([FakeProc(pid=1), FakeProc(pid=2)]),
        killpg=lambda pgid, sig: kills.append((pgid, sig)),
        sleep=clock.sleep, monotonic=clock.monotonic,
        emit=lambda **kw: events.append(kw),
    )
    a = runner.submit("alice", "run-a", ["a"])   # RUNNING — holds alice's only slot
    b = runner.submit("alice", "run-b", ["b"])   # QUEUED — not running
    assert (a.status, b.status) == (RunStatus.RUNNING, RunStatus.QUEUED)

    runner.cancel("run-b")

    assert kills == []                      # no terminate
    assert events == []                     # no typed event
    assert a.status == RunStatus.RUNNING    # running slot accounting unchanged
    assert b.status == RunStatus.CANCELLED  # dequeued, no error raised


def test_cancel_frees_slot_for_queued_run():
    """Matrix R2 + C2: cancelling a running run frees its slot; the queued
    same-user run is admitted in the same pass."""
    procs = [FakeProc(pid=1), FakeProc(pid=2)]
    runner, _, kills, _ = make_runner(per_user=1, global_cap=2, procs=procs)
    a = runner.submit("alice", "run-a", ["a"])
    b = runner.submit("alice", "run-b", ["b"])
    assert (a.status, b.status) == (RunStatus.RUNNING, RunStatus.QUEUED)

    runner.cancel("run-a")

    assert kills == [(1, signal.SIGTERM)]
    assert b.status == RunStatus.RUNNING


def test_per_user_cap_queues_before_global():
    """Matrix C2: with per_user=1 and global=2, a second same-user run QUEUES
    (not rejected) despite spare global capacity, and starts only after the
    first reaches DONE via reap() — liveness read from poll() returncodes."""
    procs = [FakeProc(pid=10), FakeProc(pid=11)]
    runner, spawn, _, _ = make_runner(per_user=1, global_cap=2, procs=procs)

    a = runner.submit("alice", "run-a", ["a"])
    b = runner.submit("alice", "run-b", ["b"])
    assert a.status == RunStatus.RUNNING
    assert b.status == RunStatus.QUEUED
    assert spawn.bodies == [["a"]]  # per-user cap blocked B before global was consulted

    procs[0].returncode = 0
    runner.reap()

    assert "run-a" not in runner._runs  # rc==0: slot freed, no terminal written by reap
    assert b.status == RunStatus.RUNNING
    assert spawn.bodies == [["a"], ["b"]]


def test_global_cap_queues_across_users():
    """Matrix C2 ordering invariant: per-user cap passes (distinct users) but the
    global cap is checked second and queues the overflow run."""
    procs = [FakeProc(pid=1), FakeProc(pid=2), FakeProc(pid=3)]
    runner, _, _, _ = make_runner(per_user=1, global_cap=2, procs=procs)
    a = runner.submit("alice", "run-a", ["a"])
    b = runner.submit("bob", "run-b", ["b"])
    c = runner.submit("carol", "run-c", ["c"])

    assert a.status == RunStatus.RUNNING
    assert b.status == RunStatus.RUNNING
    assert c.status == RunStatus.QUEUED

    procs[1].returncode = 0
    runner.reap()
    assert c.status == RunStatus.RUNNING


def test_soft_limit_pauses_and_rolls_over():
    """Matrix E10: usage >= budget in the current window pauses the user's
    queued run (QUOTA_PAUSED, no spawn); after the injected clock rolls into
    the next window, apply_quota resumes it to RUNNING."""
    procs = [FakeProc(pid=1), FakeProc(pid=2)]
    runner, spawn, _, clock = make_runner(per_user=1, global_cap=2, procs=procs)

    runner.submit("alice", "run-a", ["a"])
    b = runner.submit("alice", "run-b", ["b"])
    assert b.status == RunStatus.QUEUED

    clock.t = 5.0
    runner.record_usage("alice", "run-a", TokenUsage(input_tokens=600, output_tokens=400))
    assert runner.ledger._entries[0].timestamp == 5.0  # stamped via injected monotonic

    runner.apply_quota("alice", budget=1000, window_start=0.0, window_end=100.0)
    assert b.status == RunStatus.QUOTA_PAUSED
    assert spawn.bodies == [["a"]]  # no new spawn while paused

    procs[0].returncode = 0
    runner.reap()
    assert "run-a" not in runner._runs  # rc==0: slot freed, no terminal written by reap
    assert b.status == RunStatus.QUOTA_PAUSED  # still paused: reap admits nothing

    clock.t = 150.0
    runner.apply_quota("alice", budget=1000, window_start=100.0, window_end=200.0)
    assert b.status == RunStatus.RUNNING  # prior tokens fall outside the new window
    assert spawn.bodies == [["a"], ["b"]]


def test_soft_limited_uses_only_injected_budget_and_window():
    """Matrix E10: soft_limited carries no subscription constant — the same
    ledger flips the boolean purely from the injected budget and window."""
    runner, _, _, _ = make_runner(per_user=1, global_cap=2, procs=[])
    runner.ledger.record(
        "alice", "run-a", TokenUsage(input_tokens=300, output_tokens=200), timestamp=10.0
    )

    assert runner.ledger.soft_limited("alice", budget=500, window_start=0.0, window_end=100.0)
    assert not runner.ledger.soft_limited("alice", budget=501, window_start=0.0, window_end=100.0)
    # window membership is window_start <= t < window_end
    assert not runner.ledger.soft_limited("alice", budget=500, window_start=10.5, window_end=100.0)
    assert not runner.ledger.soft_limited("bob", budget=1, window_start=0.0, window_end=100.0)


def test_reap_nonzero_exit_marks_failed_work_class():
    """Matrix C2 + SITE-1 fail-safe reap: a reaped process with a NONZERO exit
    code resolves to in-memory FAILED tagged with the taxonomy's documented
    default class 'work' — reap never writes DONE. Its slot frees so the queued
    same-user run is admitted."""
    procs = [FakeProc(pid=20), FakeProc(pid=21)]
    runner, spawn, _, _ = make_runner(per_user=1, global_cap=2, procs=procs)
    a = runner.submit("alice", "run-a", ["a"])
    b = runner.submit("alice", "run-b", ["b"])
    assert (a.status, b.status) == (RunStatus.RUNNING, RunStatus.QUEUED)

    procs[0].returncode = 1
    runner.reap()

    assert a.status == RunStatus.FAILED
    assert a.failure_class == "work"
    assert b.status == RunStatus.RUNNING  # failed run's slot freed for the queue
    assert spawn.bodies == [["a"], ["b"]]
