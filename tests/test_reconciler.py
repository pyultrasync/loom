"""Hermetic §7 reconciler tests (e2c) — GRAPH-SPEC §9 test_reconciler row:
R4 divergence → Blocked [RR11], deferred-mirror write + scoping, consumed-
approval resume (C4 single winner), boot-pass delegation (R1), resume-at expiry.
"""

import json
from pathlib import Path

import pytest
from sqlmodel import Session

from loom.config import config, reset_config
from loom.core import reconciler
from loom.plane.mapping import GATE_STATES, SEEDED_STATES
from loom.plane.schemas import IssueCreate, ProjectCreate, StateCreate
from loom.runner import Runner
from loom.runner.resume import GRAPH_RESUME_ARGV
from loom.server.runs import GRAPH_RUN_ARGV
from loom.storage import Run, RunStatus, init_db, make_engine
from tests.conftest import FakeClock
from tests.fakes.plane import FakePlane

pytestmark = pytest.mark.unit


# ── local fakes (test_runner_integration.py shapes — no conftest edits) ───────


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


@pytest.fixture
def checkpoint_dir(tmp_path: Path, monkeypatch) -> Path:
    """Point graph_checkpoint_path into the tmpdir so the events ledger
    (checkpoint dir / events.jsonl, graph_main.py wiring) stays hermetic."""
    state = tmp_path / "state"
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(state / "checkpoints.sqlite"))
    monkeypatch.setenv("RECONCILER_PAUSED_REFS_REPORT", "false")
    reset_config()
    yield state
    reset_config()


def _make_engine(tmp_path: Path, name: str = "loom.db"):
    engine = make_engine(f"sqlite:///{tmp_path / name}")
    init_db(engine)
    return engine


def _make_runner(spawn: FakeSpawn, clock: FakeClock, killpg_calls: list | None = None):
    calls = killpg_calls if killpg_calls is not None else []
    return Runner(
        per_user_max_parallel=4,
        max_parallel_agents=8,
        spawn=spawn,
        killpg=lambda pgid, sig: calls.append((pgid, sig)),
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


def _make_plane():
    """FakePlane project with the full gate-state set; returns name→id map."""
    plane = FakePlane()
    project = plane.create_project(ProjectCreate(name="proj", identifier="LOOM"))
    for name, group in GATE_STATES:
        if name not in SEEDED_STATES:
            plane.create_state(project.id, StateCreate(name=name, group=group, color="#888888"))
    ids = {s.name: s.id for s in plane.list_states(project.id).results}
    return plane, project, ids


def _issue(plane, project, ids, state_name: str):
    return plane.create_issue(project.id, IssueCreate(name="work", state=ids[state_name]))


# ── tests ─────────────────────────────────────────────────────────────────────


@pytest.mark.usefixtures("plane_board")
def test_divergence_blocks_and_records(tmp_path: Path, checkpoint_dir: Path) -> None:
    """GRAPH-SPEC §7(d)/§9 R4 [RR11], SIMULATION R4: a paused run's issue found
    outside {Blocked, Shipped, Approved, return_state} is irreconcilable —
    loud PL Blocked + comment + events record, never a silent repair.
    """
    engine = _make_engine(tmp_path)
    clock = FakeClock()
    clock.t = 100.0
    plane, project, ids = _make_plane()
    issue = _issue(plane, project, ids, "Scoped")  # §5.2 pinned Implementing/Blocked
    _insert_run(
        engine, "d1", RunStatus.resource_paused,
        pause_state={issue.id: {"return_state": "Implementing", "reason": "quota", "ts": 1.0}},
    )
    runner = _make_runner(FakeSpawn(), clock)

    reconciler.tick(engine, runner, plane, now=clock.monotonic,
                    refs_for=lambda rid: [(project.id, issue.id)])

    # Blocked, loudly commented — and NOT healed to the recorded return_state.
    assert plane.get_issue(project.id, issue.id).state == ids["Blocked"]
    assert any("divergence" in c.comment_html for c in plane.comments[issue.id])
    assert _get_run(engine, "d1").status == RunStatus.resource_paused
    records = [
        json.loads(line)
        for line in (checkpoint_dir / "events.jsonl").read_text().splitlines()
    ]
    assert [r["kind"] for r in records] == ["divergence"]
    assert records[0]["run_id"] == "d1"
    assert records[0]["detail"]["issue_id"] == issue.id
    assert records[0]["detail"]["observed_state"] == "Scoped"


@pytest.mark.usefixtures("plane_board")
def test_deferred_mirror_written_and_scoped(tmp_path: Path, checkpoint_dir: Path) -> None:
    """GRAPH-SPEC §7(b)/§9 deferred-mirror write, SIMULATION E13/[F14]/[F5]:
    a paused run's non-Approved issue gets the Blocked mirror + comment; an
    Approved issue is (a)'s resume signal — never mirrored; a zero-issue run
    (pre-issue DB-only pause) is skipped.
    """
    engine = _make_engine(tmp_path)
    clock = FakeClock()
    plane, project, ids = _make_plane()
    issue_mid = _issue(plane, project, ids, "Implementing")  # mirror never landed
    issue_ok = _issue(plane, project, ids, "Approved")
    _insert_run(engine, "m1", RunStatus.quota_paused, user_id="a")
    _insert_run(engine, "m2", RunStatus.resource_paused, user_id="b")
    _insert_run(engine, "m3", RunStatus.resource_paused, user_id="c")
    refs = {"m1": [(project.id, issue_mid.id)], "m2": [(project.id, issue_ok.id)], "m3": []}
    spawn = FakeSpawn()
    runner = _make_runner(spawn, clock)

    reconciler.tick(engine, runner, plane, now=clock.monotonic,
                    refs_for=lambda rid: refs[rid])

    # m1: deferred Blocked mirror + comment landed.
    assert plane.get_issue(project.id, issue_mid.id).state == ids["Blocked"]
    assert len(plane.comments[issue_mid.id]) == 1
    # m2: Approved is a resume signal — issue untouched (run resumed via (a)).
    assert plane.get_issue(project.id, issue_ok.id).state == ids["Approved"]
    assert issue_ok.id not in plane.comments
    assert _get_run(engine, "m2").status == RunStatus.resuming
    # m3: zero-issue run skipped — status untouched, nothing spawned for it.
    assert _get_run(engine, "m3").status == RunStatus.resource_paused
    assert spawn.calls == [GRAPH_RESUME_ARGV("m2")]


@pytest.mark.usefixtures("plane_board")
def test_consumed_approval_resume_single_winner(tmp_path: Path, checkpoint_dir: Path) -> None:
    """GRAPH-SPEC §7(a)+§5.3/§9 consumed-approval resume, SIMULATION C4 [RR13]:
    DB awaiting_approval + PL Approved with NO webhook resumes on the tick, and
    a second tick over the same DB yields no second submit (CAS single winner).
    """
    engine = _make_engine(tmp_path)
    clock = FakeClock()
    plane, project, ids = _make_plane()
    issue = _issue(plane, project, ids, "Approved")
    _insert_run(engine, "c4", RunStatus.awaiting_approval,
                pending_gate={"kind": "ship_gate", "issue_id": issue.id})
    spawn = FakeSpawn()
    runner = _make_runner(spawn, clock)
    def refs_for(rid):
        return [(project.id, issue.id)]

    reconciler.tick(engine, runner, plane, now=clock.monotonic, refs_for=refs_for)
    reconciler.tick(engine, runner, plane, now=clock.monotonic, refs_for=refs_for)

    assert _get_run(engine, "c4").status == RunStatus.resuming
    assert spawn.calls == [GRAPH_RESUME_ARGV("c4")]  # exactly ONE resume submit
    # The Approved resume signal was consumed by (a), never mirrored over [F5].
    assert plane.get_issue(project.id, issue.id).state == ids["Approved"]


@pytest.mark.usefixtures("plane_board")
def test_boot_pass_delegates(tmp_path: Path, checkpoint_dir: Path) -> None:
    """GRAPH-SPEC §5.4/§9 boot pass (R1), SIMULATION R1: reconciler.boot IS
    loom.server.runs.boot_pass — fresh-submits queued, treats an identity-
    mismatched running row as dead (resume, NEVER killpg [F7]), and re-claims
    a stale resuming row with a fresh lease.
    """
    engine = _make_engine(tmp_path)
    clock = FakeClock()
    clock.t = 1000.0
    lease = config().claim_lease_sec
    _insert_run(engine, "q1", RunStatus.queued, user_id="a")
    _insert_run(engine, "r1", RunStatus.running, user_id="b",
                pgid=5001, proc_start_ts=100.0)
    _insert_run(engine, "s1", RunStatus.resuming, user_id="c",
                resuming_ts=clock.monotonic() - lease - 1)
    spawn = FakeSpawn()
    killpg_calls: list[tuple[int, int]] = []
    runner = _make_runner(spawn, clock, killpg_calls)

    reconciler.boot(
        engine, runner, now=clock.monotonic, claim_lease_sec=lease,
        proc_alive=lambda pid: True, proc_start_time=lambda pid: 999.0,
    )

    assert sorted(spawn.calls) == sorted(
        [GRAPH_RUN_ARGV("q1"), GRAPH_RESUME_ARGV("r1"), GRAPH_RESUME_ARGV("s1")]
    )  # one submit each; DB row order is not part of the contract
    assert killpg_calls == []  # recycled pgid must never be signalled [F7]
    assert _get_run(engine, "r1").status == RunStatus.resuming
    assert _get_run(engine, "s1").resuming_ts == clock.t  # fresh lease taken


@pytest.mark.usefixtures("plane_board")
def test_resume_after_expiry(tmp_path: Path, checkpoint_dir: Path) -> None:
    """GRAPH-SPEC §7(a)/§9 resume-at expiry, SIMULATION E13: a resource_paused
    run whose stored resume_after has passed resumes under the injected clock;
    one still inside its window does not.
    """
    engine = _make_engine(tmp_path)
    clock = FakeClock()
    clock.t = 1000.0
    plane, _project, _ids = _make_plane()
    _insert_run(engine, "past", RunStatus.resource_paused, user_id="a",
                pending_gate={"resume_after": 500.0})
    _insert_run(engine, "future", RunStatus.resource_paused, user_id="b",
                pending_gate={"resume_after": 2000.0})
    spawn = FakeSpawn()
    runner = _make_runner(spawn, clock)

    reconciler.tick(engine, runner, plane, now=clock.monotonic, refs_for=lambda rid: [])

    assert _get_run(engine, "past").status == RunStatus.resuming
    assert _get_run(engine, "future").status == RunStatus.resource_paused
    assert spawn.calls == [GRAPH_RESUME_ARGV("past")]


# ── B48 resource-hold auto-resume ─────────────────────────────────────────────


def _set_b48_knobs(monkeypatch, cooldown: int = 100, max_hold: int = 300) -> None:
    """Small knobs so the clamp fires at attempts >= max_hold/cooldown (3)."""
    monkeypatch.setenv("RESOURCE_RETRY_COOLDOWN_SEC", str(cooldown))
    monkeypatch.setenv("RESOURCE_MAX_HOLD_SEC", str(max_hold))
    reset_config()


def _events(checkpoint_dir: Path) -> list[dict]:
    path = checkpoint_dir / "events.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines()]


@pytest.mark.usefixtures("plane_board")
def test_resource_hold_auto_resumes_after_cooldown_at_expiry(
    tmp_path: Path, checkpoint_dir: Path, monkeypatch
) -> None:
    """SIMULATION E13/E14: a resource_paused run with a passed resume_after,
    outside the retry cooldown and under the hold clamp, auto-resumes and the
    reconciler-owned attempts counter advances.
    """
    _set_b48_knobs(monkeypatch)
    engine = _make_engine(tmp_path)
    clock = FakeClock()
    clock.t = 1000.0
    plane, _project, _ids = _make_plane()
    _insert_run(engine, "h1", RunStatus.resource_paused,
                pending_gate={"resume_after": 500.0}, attempts=0, updated_ts=0.0)
    spawn = FakeSpawn()
    runner = _make_runner(spawn, clock)

    reconciler.tick(engine, runner, plane, now=clock.monotonic,
                    wall_now=lambda: 1000.0, refs_for=lambda rid: [])

    run = _get_run(engine, "h1")
    assert run.status == RunStatus.resuming
    assert run.attempts == 1
    assert spawn.calls == [GRAPH_RESUME_ARGV("h1")]


@pytest.mark.usefixtures("plane_board")
def test_resource_hold_waits_within_cooldown(
    tmp_path: Path, checkpoint_dir: Path, monkeypatch
) -> None:
    """SIMULATION E13/E14: a resource_paused run whose last attempt is still
    inside RESOURCE_RETRY_COOLDOWN_SEC waits — no resume, attempts unchanged.
    """
    _set_b48_knobs(monkeypatch)
    engine = _make_engine(tmp_path)
    clock = FakeClock()
    clock.t = 1000.0
    plane, _project, _ids = _make_plane()
    _insert_run(engine, "h2", RunStatus.resource_paused,
                pending_gate={"resume_after": 500.0}, attempts=1, updated_ts=950.0)
    spawn = FakeSpawn()
    runner = _make_runner(spawn, clock)

    reconciler.tick(engine, runner, plane, now=clock.monotonic,
                    wall_now=lambda: 1000.0, refs_for=lambda rid: [])

    run = _get_run(engine, "h2")
    assert run.status == RunStatus.resource_paused
    assert run.attempts == 1
    assert spawn.calls == []


@pytest.mark.usefixtures("plane_board")
def test_resource_hold_cooldown_then_retry_no_failure_record(
    tmp_path: Path, checkpoint_dir: Path, monkeypatch
) -> None:
    """SIMULATION E13/E14: repeated resource holds resume across ticks with
    cooldown spacing — attempts 0→1→2, the run never enters failed, and no
    'run_failure' event is recorded (a hold is never a work failure).
    """
    _set_b48_knobs(monkeypatch)
    engine = _make_engine(tmp_path)
    clock = FakeClock()
    clock.t = 1000.0
    plane, _project, _ids = _make_plane()
    _insert_run(engine, "h3", RunStatus.resource_paused,
                pending_gate={"resume_after": 500.0}, attempts=0, updated_ts=0.0)

    spawn1 = FakeSpawn()
    reconciler.tick(engine, _make_runner(spawn1, clock), plane, now=clock.monotonic,
                    wall_now=lambda: 1000.0, refs_for=lambda rid: [])
    assert _get_run(engine, "h3").status == RunStatus.resuming
    assert _get_run(engine, "h3").attempts == 1

    # The substrate limit re-pauses the run (graph_main path — simulated here);
    # updated_ts advances wall-clock on the re-pause.
    with Session(engine) as session:
        run = session.get(Run, "h3")
        run.status = RunStatus.resource_paused
        run.pending_gate = {"resume_after": 500.0}
        run.updated_ts = 1000.0
        session.add(run)
        session.commit()

    spawn2 = FakeSpawn()
    reconciler.tick(engine, _make_runner(spawn2, clock), plane, now=clock.monotonic,
                    wall_now=lambda: 1150.0, refs_for=lambda rid: [])

    run = _get_run(engine, "h3")
    assert run.status == RunStatus.resuming
    assert run.attempts == 2
    assert run.status != RunStatus.failed
    assert spawn2.calls == [GRAPH_RESUME_ARGV("h3")]
    assert all(r["kind"] != "run_failure" for r in _events(checkpoint_dir))


@pytest.mark.usefixtures("plane_board")
def test_resource_hold_max_hold_clamp_escalates_operator(
    tmp_path: Path, checkpoint_dir: Path, monkeypatch
) -> None:
    """SIMULATION E13/E14: attempts*cooldown >= RESOURCE_MAX_HOLD_SEC stops
    auto-resume — the run stays resource_paused, a resource_hold_exhausted
    event is recorded, the issue gets a loud operator comment, and the run is
    marked escalated.
    """
    _set_b48_knobs(monkeypatch)
    engine = _make_engine(tmp_path)
    clock = FakeClock()
    clock.t = 1000.0
    plane, project, ids = _make_plane()
    issue = _issue(plane, project, ids, "Implementing")
    _insert_run(engine, "h4", RunStatus.resource_paused,
                pending_gate={"resume_after": 500.0}, attempts=3, updated_ts=0.0)
    spawn = FakeSpawn()
    runner = _make_runner(spawn, clock)

    reconciler.tick(engine, runner, plane, now=clock.monotonic,
                    wall_now=lambda: 1000.0,
                    refs_for=lambda rid: [(project.id, issue.id)])

    run = _get_run(engine, "h4")
    assert run.status == RunStatus.resource_paused
    assert run.pending_gate["resource_hold_escalated"] is True
    records = _events(checkpoint_dir)
    assert [r["kind"] for r in records] == ["resource_hold_exhausted"]
    assert records[0]["run_id"] == "h4"
    assert any("resource hold exhausted" in c.comment_html
               for c in plane.comments[issue.id])


@pytest.mark.usefixtures("plane_board")
def test_resource_hold_escalation_never_invokes_model_agent(
    tmp_path: Path, checkpoint_dir: Path, monkeypatch
) -> None:
    """SIMULATION E13/E14, DESIGN §15: exhaustion escalates to the OPERATOR
    only — no spawn, no GRAPH_RESUME_ARGV, status never 'resuming' (a model
    agent is unreachable by construction when the substrate is down).
    """
    _set_b48_knobs(monkeypatch)
    engine = _make_engine(tmp_path)
    clock = FakeClock()
    clock.t = 1000.0
    plane, _project, _ids = _make_plane()
    _insert_run(engine, "h5", RunStatus.resource_paused,
                pending_gate={"resume_after": 500.0}, attempts=3, updated_ts=0.0)
    spawn = FakeSpawn()
    runner = _make_runner(spawn, clock)

    reconciler.tick(engine, runner, plane, now=clock.monotonic,
                    wall_now=lambda: 1000.0, refs_for=lambda rid: [])

    assert spawn.calls == []
    assert GRAPH_RESUME_ARGV("h5") not in spawn.calls
    assert _get_run(engine, "h5").status == RunStatus.resource_paused


@pytest.mark.usefixtures("plane_board")
def test_resource_hold_parked_after_escalation_is_idempotent(
    tmp_path: Path, checkpoint_dir: Path, monkeypatch
) -> None:
    """SIMULATION E13/E14: an already-escalated run is parked — a further tick
    adds no new comment, no new event, and never resumes (operator owns it).
    """
    _set_b48_knobs(monkeypatch)
    engine = _make_engine(tmp_path)
    clock = FakeClock()
    clock.t = 1000.0
    plane, project, ids = _make_plane()
    issue = _issue(plane, project, ids, "Blocked")  # escalation mirror landed
    _insert_run(engine, "h6", RunStatus.resource_paused,
                pending_gate={"resume_after": 500.0, "resource_hold_escalated": True},
                attempts=3, updated_ts=0.0)
    spawn = FakeSpawn()
    runner = _make_runner(spawn, clock)

    reconciler.tick(engine, runner, plane, now=clock.monotonic,
                    wall_now=lambda: 1000.0,
                    refs_for=lambda rid: [(project.id, issue.id)])

    assert issue.id not in plane.comments
    assert _events(checkpoint_dir) == []
    assert spawn.calls == []
    assert _get_run(engine, "h6").status == RunStatus.resource_paused


@pytest.mark.usefixtures("plane_board")
def test_resource_hold_unknown_resume_after_waits_for_operator(
    tmp_path: Path, checkpoint_dir: Path, monkeypatch
) -> None:
    """SIMULATION E13/E14: a resource pause with NO resume_after (unknown reset
    time) is the operator-probe case — never auto-resumed regardless of
    cooldown (preserves pre-B48 behavior).
    """
    _set_b48_knobs(monkeypatch)
    engine = _make_engine(tmp_path)
    clock = FakeClock()
    clock.t = 1000.0
    plane, _project, _ids = _make_plane()
    _insert_run(engine, "h7", RunStatus.resource_paused,
                pending_gate={}, attempts=0, updated_ts=0.0)
    spawn = FakeSpawn()
    runner = _make_runner(spawn, clock)

    reconciler.tick(engine, runner, plane, now=clock.monotonic,
                    wall_now=lambda: 1000.0, refs_for=lambda rid: [])

    assert _get_run(engine, "h7").status == RunStatus.resource_paused
    assert spawn.calls == []
    # B48 loud-skip (2026-08-21, the 18-day f8a27947 strand): the unknown-shape
    # pause emits exactly ONE resume_shape_uninterpretable event and marks the
    # row so subsequent ticks stay quiet — silent-forever is a defect.
    records = [
        json.loads(line)
        for line in (checkpoint_dir / "events.jsonl").read_text().splitlines()
        if line.strip()
    ]
    loud = [r for r in records if r.get("kind") == "resume_shape_uninterpretable"]
    assert len(loud) == 1 and loud[0]["run_id"] == "h7"
    assert _get_run(engine, "h7").pending_gate.get("resume_shape_uninterpretable_flagged") is True
    # second tick: flagged -> no duplicate event
    reconciler.tick(engine, runner, plane, now=clock.monotonic,
                    wall_now=lambda: 1000.0, refs_for=lambda rid: [])
    records2 = [
        json.loads(line)
        for line in (checkpoint_dir / "events.jsonl").read_text().splitlines()
        if line.strip()
    ]
    assert len([r for r in records2 if r.get("kind") == "resume_shape_uninterpretable"]) == 1


@pytest.mark.usefixtures("plane_board")
def test_legacy_f8a27947_shape_row_is_flagged_loud(
    tmp_path: Path, checkpoint_dir: Path, monkeypatch
) -> None:
    """Pinned captured fixture (run f8a27947, stranded 2026-08-03 -> 08-21):
    pending_gate carries NO resume_after while pause_state holds a legacy
    approval-gate map — must flag loudly, never crash, never silently skip."""
    _set_b48_knobs(monkeypatch)
    engine = _make_engine(tmp_path)
    clock = FakeClock()
    clock.t = 1000.0
    plane, _project, _ids = _make_plane()
    _insert_run(
        engine, "legacy1", RunStatus.resource_paused,
        pending_gate={},
        pause_state={"59bd492b-7487-4ac1-ba76-6a4f96b1540f": {
            "return_state": "Approved",
            "reason": "environment failure at ship: github api 422: A pull "
                      "request already exists",
            "ts": 1785771694.54}},
        attempts=0, updated_ts=0.0)
    runner = _make_runner(FakeSpawn(), clock)
    reconciler.tick(engine, runner, plane, now=clock.monotonic,
                    wall_now=lambda: 1000.0, refs_for=lambda rid: [])
    records = [
        json.loads(line)
        for line in (checkpoint_dir / "events.jsonl").read_text().splitlines()
        if line.strip()
    ]
    loud = [r for r in records if r.get("kind") == "resume_shape_uninterpretable"]
    assert len(loud) == 1
    assert "pause_state_keys" in loud[0]["detail"]
    assert _get_run(engine, "legacy1").status == RunStatus.resource_paused


def test_resource_retry_knobs_env_overridable(monkeypatch) -> None:
    """SIMULATION E13/E14, config doctrine: the B48 knobs are .env-overridable
    through config() with defaults 600 / 43200.
    """
    monkeypatch.setenv("RESOURCE_RETRY_COOLDOWN_SEC", "123")
    monkeypatch.setenv("RESOURCE_MAX_HOLD_SEC", "456")
    reset_config()
    cfg = config()
    assert cfg.resource_retry_cooldown_sec == 123
    assert cfg.resource_max_hold_sec == 456
    monkeypatch.delenv("RESOURCE_RETRY_COOLDOWN_SEC")
    monkeypatch.delenv("RESOURCE_MAX_HOLD_SEC")
    reset_config()
    cfg = config()
    assert cfg.resource_retry_cooldown_sec == 600
    assert cfg.resource_max_hold_sec == 43200
    reset_config()
