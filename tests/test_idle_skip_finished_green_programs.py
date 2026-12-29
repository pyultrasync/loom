"""Hermetic tests for program-skip-finished-green (default-on, PROGRAM_SKIP_FINISHED_GREEN): the
idle-advance pass skips a program that is all-done AND whose completion attempt recorded
proof_written with the proof file present, before any Plane read, dispatch or per-pass
event; ONE typed program_finished_green per program. A program that stops qualifying is
driven as today; with the knob off the pass is unchanged.

SIMULATION program-execution matrix: P-EXEC."""
from __future__ import annotations

from pathlib import Path

import pytest
from sqlmodel import Session as DBSession

import loom.plan.idle_advance as idle
from loom.config import config, reset_config
from loom.core.events import (
    EventLedger,
    event_program_advance_dispatched,
    event_program_finished_green,
    event_program_idle_tick,
)
from loom.plan.contracts import ProgramBrief
from loom.plan.edges import set_program_source, upsert_program_node
from loom.plan.executor import ExecutionResult
from loom.programs.completion_on_idle import PROOF_WRITTEN, RED, _write_attempt
from loom.storage import RunStatus, init_db, make_engine
from tests.fakes.plane import FakePlane

pytestmark = pytest.mark.unit

_REPO = "https://github.com/o/r"


@pytest.fixture(autouse=True)
def _hermetic(monkeypatch):
    monkeypatch.delenv("PROGRAM_SKIP_FINISHED_GREEN", raising=False)
    idle._HANDOFF_INFLIGHT.clear()
    yield
    idle._HANDOFF_INFLIGHT.clear()
    reset_config()


class _CountingPlane:
    """Call-counting proxy over THE Plane fake: every attribute access is recorded."""

    def __init__(self) -> None:
        self._inner = FakePlane()
        self.accesses: list[str] = []

    def __getattr__(self, name):
        self.accesses.append(name)
        return getattr(self._inner, name)


class _Spies:
    def __init__(self) -> None:
        self.drive: list[str] = []
        self.launch: list[str] = []
        self.completion: list[str] = []
        self.spawn: list[str] = []
        self.plane = _CountingPlane()

    def launch_factory(self, pid, *_a, **_k):
        self.launch.append(pid)

        def _launch(*_a2, **_k2):
            return None
        return _launch

    def completion_step(self, _engine, source, **_k):
        self.completion.append(source.program_id)

    def spawn_fn(self, name, fn):
        self.spawn.append(name)
        fn()  # run the handed-off worker inline: deterministic, no threads


def _setup(root: Path, monkeypatch, *, knob: bool, spies: _Spies):
    """Env of tests/test_program_stalled.py rooted at `root`, plus the nonblocking hand-off
    and completion-on-idle knobs so the dispatch and completion spies are reachable."""
    monkeypatch.setenv("LOOM_HOME", str(root / "home"))
    monkeypatch.setenv("LOOM_PROGRAM_LEASE_DIR", str(root / "leases"))
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(root / "state" / "checkpoints.sqlite"))
    monkeypatch.setenv("PROGRAM_ADVANCE_NONBLOCKING", "true")
    monkeypatch.setenv("COMPLETION_BATTERY_ON_IDLE", "true")
    monkeypatch.setenv("PROGRAM_SKIP_FINISHED_GREEN", "true" if knob else "false")
    monkeypatch.setattr("loom.programs.program_evidence.default_battery_root",
                        lambda: root / "battery")
    reset_config()
    root.mkdir(parents=True, exist_ok=True)
    engine = make_engine(f"sqlite:///{root}/loom.db")
    init_db(engine)

    def _drive(_engine, _plane, pid, **_k):
        spies.drive.append(pid)
        return ExecutionResult(program_id=pid, launched=[])

    monkeypatch.setattr(idle, "program_tick_drive", _drive)
    return engine, EventLedger(root / "events.jsonl")


def _seed(engine, pid, statuses=(RunStatus.done.value, RunStatus.done.value)):
    brief = ProgramBrief(goal="g", config_answers={"program": "p", "user_id": "u", "repo": _REPO})
    with DBSession(engine) as s:
        set_program_source(s, program_id=pid, repo=_REPO, brief_json=brief.model_dump_json())
        for i, status in enumerate(statuses):
            upsert_program_node(s, program_id=pid, issue_id=f"I{i + 1}", need="n",
                                status=status, pr_url="")


def _state_dir() -> Path:
    return Path(config().graph_checkpoint_path).parent


def _proof_name(pid: str) -> str:
    return f"PROOF-{pid}-2026-10-22.md"


def _mark(pid, outcome, *, proof_file: bool):
    _write_attempt(_state_dir(), pid, outcome, battery=f"bat-{pid}", proof=_proof_name(pid),
                   sha="abc123", green=2, total=2)
    if proof_file:
        proof_dir = _state_dir() / "integration"
        proof_dir.mkdir(parents=True, exist_ok=True)
        (proof_dir / _proof_name(pid)).write_text("green", encoding="utf-8")


def _pass(engine, ledger, spies):
    idle.advance_idle_programs(engine, runner=None, plane=spies.plane, ledger=ledger,
                               launch_factory=spies.launch_factory,
                               completion_step=spies.completion_step, spawn=spies.spawn_fn)


def _events(ledger, kind, pid=None):
    return [e for e in ledger.read() if e["kind"] == kind
            and (pid is None or e.get("detail", {}).get("program_id") == pid)]


def test_switch_default_on(monkeypatch):
    """SIMULATION program-execution matrix: P-EXEC — default-on: unset or blank reads on;
    an explicit off word (false/0/no/off, any case, padded) reads off."""
    monkeypatch.delenv("PROGRAM_SKIP_FINISHED_GREEN", raising=False)
    reset_config()
    assert config().program_skip_finished_green is True
    monkeypatch.setenv("PROGRAM_SKIP_FINISHED_GREEN", "")
    reset_config()
    assert config().program_skip_finished_green is True
    for off in ("false", "0", "no", "off", " OFF "):
        monkeypatch.setenv("PROGRAM_SKIP_FINISHED_GREEN", off)
        reset_config()
        assert config().program_skip_finished_green is False, off


def test_switch_unset_finished_green_is_skipped(tmp_path, monkeypatch):
    """SIMULATION program-execution matrix: P-EXEC — knob UNSET (default-on): a finished
    program with a green proof is skipped: one program_finished_green, never driven."""
    spies = _Spies()
    engine, ledger = _setup(tmp_path, monkeypatch, knob=True, spies=spies)
    monkeypatch.delenv("PROGRAM_SKIP_FINISHED_GREEN", raising=False)
    reset_config()
    pid = "prog-default"
    _seed(engine, pid)
    _mark(pid, PROOF_WRITTEN, proof_file=True)

    for _ in range(2):
        _pass(engine, ledger, spies)

    assert spies.drive == []
    assert len(_events(ledger, event_program_finished_green, pid)) == 1


def test_finished_green_skipped_one_event_over_passes(tmp_path, monkeypatch):
    """SIMULATION program-execution matrix: P-EXEC — knob on, all-done + PROOF_WRITTEN +
    proof file: three passes emit exactly ONE program_finished_green and never touch Plane,
    the drive, launch construction, completion or the hand-off spawn."""
    spies = _Spies()
    engine, ledger = _setup(tmp_path, monkeypatch, knob=True, spies=spies)
    pid = "prog-green"
    _seed(engine, pid)
    _mark(pid, PROOF_WRITTEN, proof_file=True)

    for _ in range(3):
        _pass(engine, ledger, spies)

    finished = _events(ledger, event_program_finished_green, pid)
    assert len(finished) == 1
    assert finished[0]["detail"]["proof"] == _proof_name(pid)
    assert finished[0]["detail"]["reason"] == "all-done-green-proof"
    assert spies.plane.accesses == []
    assert spies.drive == [] and spies.launch == []
    assert spies.completion == [] and spies.spawn == []
    assert _events(ledger, event_program_idle_tick, pid) == []
    assert _events(ledger, event_program_advance_dispatched, pid) == []


def _non_qualifying_run(root, monkeypatch, *, knob: bool):
    spies = _Spies()
    engine, ledger = _setup(root, monkeypatch, knob=knob, spies=spies)
    _seed(engine, "prog-a-red")
    _mark("prog-a-red", RED, proof_file=True)
    _seed(engine, "prog-b-noproof")
    _mark("prog-b-noproof", PROOF_WRITTEN, proof_file=False)
    _seed(engine, "prog-c-running", statuses=(RunStatus.done.value, RunStatus.running.value))
    _mark("prog-c-running", PROOF_WRITTEN, proof_file=True)
    _pass(engine, ledger, spies)
    reasons = [(e["detail"]["program_id"], e["detail"]["reason"])
               for e in _events(ledger, event_program_idle_tick)]
    return spies.drive, reasons, _events(ledger, event_program_finished_green)


def test_non_qualifying_programs_follow_today_path(tmp_path, monkeypatch):
    """SIMULATION program-execution matrix: P-EXEC — red marker, PROOF_WRITTEN without its
    proof file, and a node still running: knob on drives exactly as knob off."""
    drive_on, reasons_on, finished_on = _non_qualifying_run(tmp_path / "on", monkeypatch,
                                                            knob=True)
    drive_off, reasons_off, finished_off = _non_qualifying_run(tmp_path / "off", monkeypatch,
                                                               knob=False)
    assert drive_on == drive_off == ["prog-a-red", "prog-b-noproof", "prog-c-running"]
    assert reasons_on == reasons_off
    assert finished_on == [] and finished_off == []


@pytest.mark.parametrize("change", ["marker-red", "node-running"])
def test_skipped_program_requalifies_when_it_stops_qualifying(tmp_path, monkeypatch, change):
    """SIMULATION program-execution matrix: P-EXEC — a skipped program whose marker turns
    RED or whose node goes back to running is driven again on the next pass."""
    spies = _Spies()
    engine, ledger = _setup(tmp_path, monkeypatch, knob=True, spies=spies)
    pid = "prog-requal"
    _seed(engine, pid)
    _mark(pid, PROOF_WRITTEN, proof_file=True)

    _pass(engine, ledger, spies)
    assert spies.drive == []

    if change == "marker-red":
        _mark(pid, RED, proof_file=True)
    else:
        with DBSession(engine) as s:
            upsert_program_node(s, program_id=pid, issue_id="I1", need="n",
                                status=RunStatus.running.value, pr_url="")
    _pass(engine, ledger, spies)

    assert spies.drive == [pid]
    assert len(_events(ledger, event_program_finished_green, pid)) == 1


def test_switch_off_finished_program_is_driven_as_today(tmp_path, monkeypatch):
    """SIMULATION program-execution matrix: P-EXEC — knob off: a qualifying program is
    driven every pass and no program_finished_green is emitted."""
    spies = _Spies()
    engine, ledger = _setup(tmp_path, monkeypatch, knob=False, spies=spies)
    pid = "prog-off"
    _seed(engine, pid)
    _mark(pid, PROOF_WRITTEN, proof_file=True)

    for _ in range(3):
        _pass(engine, ledger, spies)

    assert spies.drive == [pid, pid, pid]
    assert _events(ledger, event_program_finished_green) == []
