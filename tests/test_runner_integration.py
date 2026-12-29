"""Hermetic §5.3 race tests: reap-then-claim / C4 / stale-resuming re-claim.

GRAPH-SPEC §5.3 reap-then-claim / C4 single-winner / stale-resuming re-claim.
Matrix rows: live-process defer, C4 double-resume race, stale-resuming re-claim.
"""
import signal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from loom.config import config
from loom.core.ship import ShipError
from loom.core.transports import TokenUsage
from loom.plane.schemas import IssueCreate, ProjectCreate, StateCreate
from loom.runner import DBQuotaLedger, RunAlreadyLiveError, Runner
from loom.runner import RunStatus as RRunStatus
from loom.runner.resume import (
    GRAPH_RESUME_ARGV,
    ResumeOutcome,
    reap_then_claim,
    reclaim_stale_resuming,
)
from loom.server.app import create_app
from loom.server.runs import GRAPH_RUN_ARGV, boot_pass, cancel_run, create_run
from loom.storage import Run, RunStatus, init_db, make_engine
from tests.conftest import FakeClock
from tests.fakes.oauth import FakeOAuthProvider
from tests.fakes.plane import FakePlane

pytestmark = pytest.mark.unit


# ── local fakes ───────────────────────────────────────────────────────────────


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


# ── helpers ───────────────────────────────────────────────────────────────────


def _make_engine(tmp_path: Path, name: str = "loom.db"):
    engine = make_engine(f"sqlite:///{tmp_path / name}")
    init_db(engine)
    return engine


def _make_runner(spawn: FakeSpawn, clock: FakeClock):
    return Runner(
        per_user_max_parallel=4,
        max_parallel_agents=8,
        spawn=spawn,
        killpg=lambda pgid, sig: None,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
    )


def _insert_run(engine, run_id: str, user_id: str, status: RunStatus, resuming_ts=None):
    with Session(engine) as session:
        run = Run(run_id=run_id, user_id=user_id, status=status, resuming_ts=resuming_ts)
        session.add(run)
        session.commit()


def _get_status(engine, run_id: str) -> RunStatus:
    with Session(engine) as session:
        return session.get(Run, run_id).status


# ── tests ─────────────────────────────────────────────────────────────────────


def test_live_process_defers_claim(tmp_path: Path) -> None:
    """GRAPH-SPEC §5.3 reap-then-claim: a live process must DEFER, not claim.

    Matrix: live-process defer.
    """
    engine = _make_engine(tmp_path)
    run_id = "run-live"
    user_id = "alice"
    clock = FakeClock()

    proc = FakeProc(pid=1001, returncode=None)
    spawn = FakeSpawn(proc)
    runner = _make_runner(spawn, clock)

    # Puts run into runner._runs with RUNNING status
    runner.submit(user_id, run_id, ["dummy"])
    assert runner._runs[run_id].status == RRunStatus.RUNNING

    _insert_run(engine, run_id, user_id, RunStatus.awaiting_approval)

    outcome = reap_then_claim(runner, engine, run_id, now=clock.monotonic)

    assert outcome == ResumeOutcome.DEFERRED
    assert _get_status(engine, run_id) == RunStatus.awaiting_approval
    # reap_then_claim must not have emitted a resume argv
    assert GRAPH_RESUME_ARGV(run_id) not in spawn.calls


@pytest.mark.usefixtures("plane_board")
def test_double_resume_exactly_one_winner(tmp_path: Path) -> None:
    """GRAPH-SPEC §5.3 C4: concurrent claim attempts must yield exactly one CLAIMED and one NOT_CLAIMED.

    Matrix: C4 double-resume race.
    """
    engine = _make_engine(tmp_path)
    run_id = "run-race"
    user_id = "bob"
    clock = FakeClock()

    _insert_run(engine, run_id, user_id, RunStatus.awaiting_approval)

    # Two independent runners — neither has a live entry for run_id
    spawn_a = FakeSpawn(FakeProc(pid=2001))
    spawn_b = FakeSpawn(FakeProc(pid=2002))
    runner_a = _make_runner(spawn_a, clock)
    runner_b = _make_runner(spawn_b, clock)

    outcome_a = reap_then_claim(runner_a, engine, run_id, now=clock.monotonic)
    outcome_b = reap_then_claim(runner_b, engine, run_id, now=clock.monotonic)

    outcomes = {outcome_a, outcome_b}
    assert ResumeOutcome.CLAIMED in outcomes
    assert ResumeOutcome.NOT_CLAIMED in outcomes

    assert _get_status(engine, run_id) == RunStatus.resuming

    # Exactly one spawn received the resume argv
    all_calls = spawn_a.calls + spawn_b.calls
    resume_calls = [c for c in all_calls if c == GRAPH_RESUME_ARGV(run_id)]
    assert len(resume_calls) == 1


@pytest.mark.usefixtures("plane_board")
def test_stale_resuming_reclaim(tmp_path: Path) -> None:
    """GRAPH-SPEC §5.3 stale-resuming: expired lease must be re-claimed; non-expired must not.

    Matrix: stale-resuming re-claim.
    """
    engine = _make_engine(tmp_path)
    run_id = "run-stale"
    user_id = "carol"
    claim_lease_sec = 120
    clock = FakeClock()
    clock.t = 1000.0

    stale_ts = clock.monotonic() - claim_lease_sec - 1  # 879.0 — expired
    _insert_run(engine, run_id, user_id, RunStatus.resuming, resuming_ts=stale_ts)

    spawn = FakeSpawn(FakeProc(pid=3001))
    runner = _make_runner(spawn, clock)

    outcome = reclaim_stale_resuming(
        runner, engine, run_id, now=clock.monotonic, claim_lease_sec=claim_lease_sec
    )

    assert outcome == ResumeOutcome.CLAIMED
    assert spawn.calls == [GRAPH_RESUME_ARGV(run_id)]

    with Session(engine) as session:
        run = session.get(Run, run_id)
        assert run.resuming_ts == clock.t

    # ── control: within lease → NOT_CLAIMED, no submit ───────────────────────
    engine2 = _make_engine(tmp_path, "loom2.db")
    fresh_ts = clock.monotonic() - claim_lease_sec + 10  # 890.0 — not yet expired
    _insert_run(engine2, run_id, user_id, RunStatus.resuming, resuming_ts=fresh_ts)

    spawn2 = FakeSpawn(FakeProc(pid=3002))
    runner2 = _make_runner(spawn2, clock)
    outcome2 = reclaim_stale_resuming(
        runner2, engine2, run_id, now=clock.monotonic, claim_lease_sec=claim_lease_sec
    )

    assert outcome2 == ResumeOutcome.NOT_CLAIMED
    assert spawn2.calls == []


def test_submit_on_live_run_id_raises(tmp_path: Path) -> None:
    """GRAPH-SPEC §5.3: submitting a run_id whose entry is live is a loud error.

    Matrix: submit-on-live-run_id error.
    """
    clock = FakeClock()
    spawn = FakeSpawn(FakeProc(pid=4001))
    runner = _make_runner(spawn, clock)

    runner.submit("erin", "run-dup", ["body"])
    assert runner._runs["run-dup"].status == RRunStatus.RUNNING

    with pytest.raises(RunAlreadyLiveError):
        runner.submit("erin", "run-dup", ["body-2"])

    # No silent overwrite: exactly one spawn, original body intact.
    assert spawn.calls == [["body"]]


def test_cancel_queued_dequeues_before_spawn(tmp_path: Path) -> None:
    """GRAPH-SPEC §5.5: cancel of a QUEUED entry dequeues it — it never spawns.

    Matrix: cancel teardown (R2) — queued dequeue.
    """
    clock = FakeClock()
    spawn = FakeSpawn(FakeProc(pid=4101))
    runner = Runner(
        per_user_max_parallel=1,
        max_parallel_agents=8,
        spawn=spawn,
        killpg=lambda pgid, sig: None,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
    )
    # First run for frank takes his only slot → RUNNING.
    runner.submit("frank", "run-a", ["a"])
    assert runner._runs["run-a"].status == RRunStatus.RUNNING
    # Second run for frank is held QUEUED by the per-user cap.
    runner.submit("frank", "run-b", ["b"])
    assert runner._runs["run-b"].status == RRunStatus.QUEUED

    runner.cancel("run-b")
    assert runner._runs["run-b"].status == RRunStatus.CANCELLED
    assert "run-b" not in runner._queue

    # Finish run-a and re-admit: the cancelled run-b must NOT spawn.
    runner._runs["run-a"].proc = FakeProc(pid=4101, returncode=0)
    runner.reap()
    assert ["b"] not in spawn.calls
    assert spawn.calls == [["a"]]


def test_db_quota_ledger_aggregates_cross_process(tmp_path: Path) -> None:
    """GRAPH-SPEC §6.2: DB quota adapter aggregates across processes; E10 fires cross-process.

    Matrix: DB-backed quota adapter (E10 across processes).
    """
    url = f"sqlite:///{tmp_path / 'loom.db'}"
    engine1 = make_engine(url)
    init_db(engine1)
    engine2 = make_engine(url)  # a second 'process' over the same DB file, no re-init

    usage = TokenUsage(input_tokens=40, output_tokens=40)
    DBQuotaLedger(engine1, now=lambda: 1000.0).record("gwen", "r1", usage, timestamp=1000.0)
    DBQuotaLedger(engine2, now=lambda: 1001.0).record("gwen", "r2", usage, timestamp=1001.0)

    # A reader over either engine sees the AGGREGATE across both processes.
    reader = DBQuotaLedger(engine2, now=lambda: 2000.0)
    assert reader.tokens_in_window("gwen", window_start=0.0, window_end=5000.0) == 160
    assert reader.soft_limited("gwen", budget=150, window_start=0.0, window_end=5000.0) is True
    assert reader.soft_limited("gwen", budget=200, window_start=0.0, window_end=5000.0) is False

    # E10 soft-limit fires through the existing Runner.apply_quota code path.
    clock = FakeClock()
    runner = Runner(
        per_user_max_parallel=4,
        max_parallel_agents=8,
        spawn=FakeSpawn(FakeProc(pid=4201)),
        killpg=lambda pgid, sig: None,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
        ledger=reader,
    )
    runner.submit("gwen", "r-live", ["body"])
    runner.apply_quota("gwen", budget=150, window_start=0.0, window_end=5000.0)
    assert "gwen" in runner._quota_paused_users


def test_fleet_hold_freezes_admission(tmp_path: Path) -> None:
    """GRAPH-SPEC §6.1: a per-resource-class fleet hold freezes admission until released.

    Matrix: per-class holds.
    """
    clock = FakeClock()
    spawn = FakeSpawn(FakeProc(pid=4301))
    runner = _make_runner(spawn, clock)

    runner.hold("plane")
    runner.submit("hank", "run-h", ["h"])
    # Held: not admitted — stays QUEUED, no spawn.
    assert runner._runs["run-h"].status == RRunStatus.QUEUED
    assert spawn.calls == []
    assert runner.held_classes() == frozenset({"plane"})

    runner.release("plane")
    # Released: admission proceeds, the run spawns.
    assert runner._runs["run-h"].status == RRunStatus.RUNNING
    assert spawn.calls == [["h"]]


@pytest.mark.usefixtures("plane_board")
def test_create_run_persists_queued_pgid_null_and_submits(tmp_path: Path) -> None:
    """GRAPH-SPEC §1 enqueue: QUEUED row with pgid/proc_start_ts NULL, then fresh-run argv.

    Matrix: §1 enqueue.
    """
    engine = _make_engine(tmp_path)
    spawn = FakeSpawn(FakeProc(pid=5101))
    runner = _make_runner(spawn, FakeClock())

    run_id = create_run(
        engine, runner, user_id="u", repo_url="/tmp/repo", need="x", now=lambda: 10.0
    )

    with Session(engine) as session:
        run = session.get(Run, run_id)
        assert run.status == RunStatus.queued
        assert run.pgid is None
        assert run.proc_start_ts is None
    assert spawn.calls == [GRAPH_RUN_ARGV(run_id)]


def test_create_run_rejects_ssh_url(tmp_path: Path) -> None:
    """GRAPH-SPEC §1 [F2]: ssh repo_url rejected loudly BEFORE any DB write or spawn.

    Matrix: §1 F2 ssh rejection.
    """
    engine = _make_engine(tmp_path)
    spawn = FakeSpawn(FakeProc(pid=5102))
    runner = _make_runner(spawn, FakeClock())

    with pytest.raises(ShipError):
        create_run(
            engine, runner, user_id="u",
            repo_url="git@github.com:o/r.git", need="x", now=lambda: 0.0,
        )

    with Session(engine) as session:
        assert session.exec(select(Run)).all() == []
    assert spawn.calls == []


def test_boot_pass_queued_fresh_submit(tmp_path: Path) -> None:
    """GRAPH-SPEC §5.4 (R1): a queued row has no checkpoint — fresh submit, never resume.

    Matrix: boot pass (R1) — queued.
    """
    engine = _make_engine(tmp_path)
    clock = FakeClock()
    spawn = FakeSpawn(FakeProc(pid=5201))
    runner = _make_runner(spawn, clock)
    _insert_run(engine, "q1", "u", RunStatus.queued)

    boot_pass(engine, runner, now=clock.monotonic)

    assert spawn.calls == [GRAPH_RUN_ARGV("q1")]


@pytest.mark.usefixtures("plane_board")
def test_boot_pass_running_identity_mismatch_treated_dead_then_resume(tmp_path: Path) -> None:
    """GRAPH-SPEC §5.4 (R1) [F7]: start-time mismatch means a recycled pgid —
    treated dead, NEVER killed, boot-claimed to resuming and resumed.

    Matrix: boot pass (R1) — running dead → resume.
    """
    engine = _make_engine(tmp_path)
    clock = FakeClock()
    spawn = FakeSpawn(FakeProc(pid=5301))
    killpg_calls: list[tuple[int, int]] = []
    runner = Runner(
        per_user_max_parallel=4,
        max_parallel_agents=8,
        spawn=spawn,
        killpg=lambda pgid, sig: killpg_calls.append((pgid, sig)),
        sleep=clock.sleep,
        monotonic=clock.monotonic,
    )
    with Session(engine) as session:
        session.add(Run(run_id="r1", user_id="u", status=RunStatus.running,
                        pgid=5001, proc_start_ts=100.0))
        session.commit()

    boot_pass(
        engine, runner, now=clock.monotonic,
        proc_alive=lambda pid: True, proc_start_time=lambda pid: 999.0,
    )

    assert killpg_calls == []  # recycled pgid must never be signalled
    assert _get_status(engine, "r1") == RunStatus.resuming
    assert spawn.calls == [GRAPH_RESUME_ARGV("r1")]


@pytest.mark.usefixtures("plane_board")
def test_boot_pass_running_identity_match_kills_then_resume(tmp_path: Path) -> None:
    """GRAPH-SPEC §5.4 (R1): identity-matched orphan gets SIGTERM, then boot-claim → resume.

    Matrix: boot pass (R1) — matched orphan kill.
    """
    engine = _make_engine(tmp_path)
    clock = FakeClock()
    spawn = FakeSpawn(FakeProc(pid=5401))
    killpg_calls: list[tuple[int, int]] = []
    runner = Runner(
        per_user_max_parallel=4,
        max_parallel_agents=8,
        spawn=spawn,
        killpg=lambda pgid, sig: killpg_calls.append((pgid, sig)),
        sleep=clock.sleep,
        monotonic=clock.monotonic,
    )
    with Session(engine) as session:
        session.add(Run(run_id="r2", user_id="u", status=RunStatus.running,
                        pgid=6001, proc_start_ts=200.0))
        session.commit()

    alive = [True]  # True for the identity probe, False once SIGTERM lands

    def spy_alive(pid: int) -> bool:
        return alive.pop(0) if alive else False

    boot_pass(
        engine, runner, now=clock.monotonic,
        proc_alive=spy_alive, proc_start_time=lambda pid: 200.0,
    )

    assert killpg_calls == [(6001, signal.SIGTERM)]
    assert _get_status(engine, "r2") == RunStatus.resuming
    assert spawn.calls == [GRAPH_RESUME_ARGV("r2")]


@pytest.mark.usefixtures("plane_board")
def test_boot_pass_stale_resuming_reclaim(tmp_path: Path) -> None:
    """GRAPH-SPEC §5.4: a stale resuming row is re-claimed via §5.3 with a fresh lease.

    Matrix: boot pass (R1) — stale resuming re-claim.
    """
    engine = _make_engine(tmp_path)
    clock = FakeClock()
    clock.t = 1000.0
    lease = config().claim_lease_sec
    _insert_run(engine, "s1", "u", RunStatus.resuming,
                resuming_ts=clock.monotonic() - lease - 1)
    spawn = FakeSpawn(FakeProc(pid=5501))
    runner = _make_runner(spawn, clock)

    boot_pass(engine, runner, now=clock.monotonic, claim_lease_sec=lease)

    assert spawn.calls == [GRAPH_RESUME_ARGV("s1")]
    with Session(engine) as session:
        assert session.get(Run, "s1").resuming_ts == clock.t


def test_cancel_run_writes_cancelled_first_and_skips_shipped_issue(tmp_path: Path) -> None:
    """GRAPH-SPEC §5.5 cancel (R2) [F9]: DB cancelled is authoritative; a Shipped
    issue is skipped exactly, a blockable issue moves to Blocked with a comment.

    Matrix: cancel teardown (R2) — Shipped-skip.
    """
    engine = _make_engine(tmp_path)
    clock = FakeClock()
    spawn = FakeSpawn(FakeProc(pid=5601))
    runner = _make_runner(spawn, clock)

    plane = FakePlane()
    project = plane.create_project(ProjectCreate(name="p", identifier="ABC"))
    states = {}
    for name, group in [("Blocked", "backlog"), ("Approved", "started"),
                        ("Shipped", "completed")]:
        states[name] = plane.create_state(project.id, StateCreate(name=name, group=group, color="#888888"))
    issue_shipped = plane.create_issue(
        project.id, IssueCreate(name="done-one", state=states["Shipped"].id))
    issue_open = plane.create_issue(
        project.id, IssueCreate(name="live-one", state=states["Approved"].id))

    _insert_run(engine, "c1", "u", RunStatus.running)
    runner.submit("u", "c1", ["body"])  # resident, so cancel hits the runner too

    cancel_run(
        engine, runner, run_id="c1", now=lambda: 5.0, home=None, plane=plane,
        issue_refs=[(project.id, issue_shipped.id), (project.id, issue_open.id)],
    )

    assert _get_status(engine, "c1") == RunStatus.cancelled
    # Shipped: untouched — same state, no cancellation comment.
    assert plane.get_issue(project.id, issue_shipped.id).state == states["Shipped"].id
    assert issue_shipped.id not in plane.comments
    # Approved: legal Approved→Blocked edge taken, comment recorded.
    assert plane.get_issue(project.id, issue_open.id).state == states["Blocked"].id
    assert [c.comment_html for c in plane.comments[issue_open.id]] == ["<p>cancelled</p>"]


def test_create_app_lifespan_runs_boot_pass(tmp_path: Path) -> None:
    """GRAPH-SPEC §5.4: create_app's lifespan runs the boot pass before serving.

    Matrix: boot pass (R1) — lifespan wiring.
    """
    engine = _make_engine(tmp_path)
    _insert_run(engine, "l1", "u", RunStatus.queued)
    spawn = FakeSpawn(FakeProc(pid=5701))
    runner = _make_runner(spawn, FakeClock())

    app = create_app(
        provider=FakeOAuthProvider(),
        engine=engine,
        secret_key="test-secret-key-of-sufficient-entropy-length-0123456789",
        cookie_secure=False,
        runner=runner,
    )
    with TestClient(app):  # entering the context triggers lifespan startup
        pass

    assert spawn.calls == [GRAPH_RUN_ARGV("l1")]
