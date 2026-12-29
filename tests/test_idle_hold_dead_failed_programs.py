"""Hermetic tests for program-hold-dead-failed (default-on, PROGRAM_HOLD_DEAD_FAILED): the
idle-advance pass HOLDS a program whose every node is terminal with >=1 failed node the
reconciler's requeue rule (executor._reconciler_owns) will never retry — durable hold via
the dead-blocked writer, ONE typed program_dead_failed_held per hold write, later passes
skip it before any board read or dispatch, and `resume` re-evaluates it. A still-requeueable
failure is never held; with the knob off the pass is unchanged.

SIMULATION program-execution matrix: P-EXEC."""
from __future__ import annotations

from pathlib import Path

import pytest
from sqlmodel import Session as DBSession

import loom.plan.idle_advance as idle
from loom.config import config, reset_config
from loom.core.events import (
    EventLedger,
    event_program_dead_blocked,
    event_program_dead_failed_held,
    event_program_idle_tick,
    event_program_stalled,
)
from loom.plan.contracts import ProgramBrief
from loom.plan.edges import get_hold, set_program_source, upsert_program_node
from loom.plan.executor import ExecutionResult
from loom.storage import Run, RunStatus, init_db, make_engine
from tests.fakes.plane import FakePlane

pytestmark = pytest.mark.unit

_REPO = "https://github.com/o/r"


@pytest.fixture(autouse=True)
def _hermetic(monkeypatch):
    monkeypatch.delenv("PROGRAM_HOLD_DEAD_FAILED", raising=False)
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
        self.spawn: list[str] = []
        self.plane = _CountingPlane()

    def launch_factory(self, pid, *_a, **_k):
        self.launch.append(pid)

        def _launch(*_a2, **_k2):
            return None
        return _launch

    def spawn_fn(self, name, fn):
        self.spawn.append(name)
        fn()  # run the handed-off worker inline: deterministic, no threads

    def reset(self) -> None:
        self.drive.clear()
        self.launch.clear()
        self.spawn.clear()
        self.plane.accesses.clear()


def _setup(root: Path, monkeypatch, *, knob: bool, spies: _Spies):
    """Env of tests/test_idle_skip_finished_green_programs.py rooted at `root`, with the
    dead-failed hold knob instead of the finished-green one."""
    monkeypatch.setenv("LOOM_HOME", str(root / "home"))
    monkeypatch.setenv("LOOM_PROGRAM_LEASE_DIR", str(root / "leases"))
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(root / "state" / "checkpoints.sqlite"))
    monkeypatch.setenv("PROGRAM_ADVANCE_NONBLOCKING", "true")
    monkeypatch.setenv("PROGRAM_HOLD_DEAD_FAILED", "true" if knob else "false")
    monkeypatch.setattr("loom.programs.program_evidence.default_battery_root",
                        lambda: root / "battery")
    reset_config()
    root.mkdir(parents=True, exist_ok=True)
    engine = make_engine(f"sqlite:///{root}/loom.db")
    init_db(engine)

    def _drive(_engine, _plane, pid, **_k):
        spies.drive.append(pid)
        _ = _plane.list_states  # a recorded board access
        return ExecutionResult(program_id=pid, launched=[])

    monkeypatch.setattr(idle, "program_tick_drive", _drive)
    return engine, EventLedger(root / "events.jsonl")


def _seed(engine, pid, *, failure_class: str | None = None, attempts: int = 0):
    brief = ProgramBrief(goal="g", config_answers={"program": "p", "user_id": "u", "repo": _REPO})
    with DBSession(engine) as s:
        set_program_source(s, program_id=pid, repo=_REPO, brief_json=brief.model_dump_json())
        upsert_program_node(s, program_id=pid, issue_id="I1", need="n",
                            status=RunStatus.done.value, pr_url="")
        upsert_program_node(s, program_id=pid, issue_id="I2", need="n",
                            status=RunStatus.failed.value, pr_url="")
        if failure_class is not None:
            s.add(Run(user_id="u", program_id=pid, plane_issue_id="I2",
                      status=RunStatus.failed, failure_class=failure_class,
                      attempts=attempts))
            s.commit()


def _pass(engine, ledger, spies):
    idle.advance_idle_programs(engine, runner=None, plane=spies.plane, ledger=ledger,
                               launch_factory=spies.launch_factory, spawn=spies.spawn_fn)


def _events(ledger, kind, pid=None):
    return [e for e in ledger.read() if e["kind"] == kind
            and (pid is None or e.get("detail", {}).get("program_id") == pid)]


def _hold(engine, pid):
    with DBSession(engine) as s:
        return get_hold(s, pid)


def test_switch_default_on(monkeypatch):
    """SIMULATION program-execution matrix: P-EXEC — the knob is default-on: unset or blank
    reads on, an explicit false/0/no/off (case- and whitespace-insensitive) reads off."""
    monkeypatch.delenv("PROGRAM_HOLD_DEAD_FAILED", raising=False)
    reset_config()
    assert config().program_hold_dead_failed is True
    for raw, want in (("", True), ("true", True), ("false", False), ("0", False),
                      ("no", False), ("off", False), (" OFF ", False)):
        monkeypatch.setenv("PROGRAM_HOLD_DEAD_FAILED", raw)
        reset_config()
        assert config().program_hold_dead_failed is want, raw


def test_knob_unset_dead_failed_program_held(tmp_path, monkeypatch):
    """SIMULATION program-execution matrix: P-EXEC — with the knob unset (the default), a
    program whose failed node's class is `work` is held with the dead_failed reason, ONE
    typed program_dead_failed_held, and no stall notice."""
    spies = _Spies()
    engine, ledger = _setup(tmp_path, monkeypatch, knob=True, spies=spies)
    monkeypatch.delenv("PROGRAM_HOLD_DEAD_FAILED", raising=False)
    reset_config()
    pid = "prog-default"
    _seed(engine, pid, failure_class="work")

    _pass(engine, ledger, spies)

    hold = _hold(engine, pid)
    assert hold is not None
    assert hold.reason.startswith("dead_failed:")
    assert len(_events(ledger, event_program_dead_failed_held, pid)) == 1
    assert _events(ledger, event_program_stalled, pid) == []


def test_knob_on_work_failure_held_once(tmp_path, monkeypatch):
    """SIMULATION program-execution matrix: P-EXEC — knob on, every node terminal and the
    failed node's class is `work` (never requeued): held with the dead_failed reason, ONE
    typed program_dead_failed_held, no stall or dead-blocked notice."""
    spies = _Spies()
    engine, ledger = _setup(tmp_path, monkeypatch, knob=True, spies=spies)
    pid = "prog-dead"
    _seed(engine, pid, failure_class="work")

    _pass(engine, ledger, spies)

    hold = _hold(engine, pid)
    assert hold is not None
    assert hold.reason.startswith("dead_failed:")
    assert not hold.reason.startswith("dead-blocked")
    held = _events(ledger, event_program_dead_failed_held, pid)
    assert len(held) == 1
    assert held[0]["detail"]["reason"] == "dead_failed"
    assert held[0]["detail"]["failed_ids"] == ["I2"]
    assert _events(ledger, event_program_stalled, pid) == []
    assert _events(ledger, event_program_dead_blocked, pid) == []
    assert event_program_dead_failed_held != event_program_dead_blocked


def test_held_program_skipped_without_board_or_dispatch(tmp_path, monkeypatch):
    """SIMULATION program-execution matrix: P-EXEC — once held, later passes skip the
    program before any board read, drive or hand-off, and no further held event fires."""
    spies = _Spies()
    engine, ledger = _setup(tmp_path, monkeypatch, knob=True, spies=spies)
    pid = "prog-skip"
    _seed(engine, pid, failure_class="work")
    _pass(engine, ledger, spies)
    assert _hold(engine, pid) is not None

    spies.reset()
    for _ in range(2):
        _pass(engine, ledger, spies)

    assert spies.drive == []
    assert spies.spawn == []
    assert spies.plane.accesses == []
    assert len(_events(ledger, event_program_dead_failed_held, pid)) == 1


def test_requeue_ceiling_exhausted_transient_is_held(tmp_path, monkeypatch):
    """SIMULATION program-execution matrix: P-EXEC — a transient failure whose requeue
    ceiling is exhausted is never retried (executor._reconciler_owns), so it is held."""
    spies = _Spies()
    engine, ledger = _setup(tmp_path, monkeypatch, knob=True, spies=spies)
    pid = "prog-ceiling"
    _seed(engine, pid, failure_class="transient", attempts=config().requeue_max_attempts)

    _pass(engine, ledger, spies)

    assert _hold(engine, pid) is not None
    assert len(_events(ledger, event_program_dead_failed_held, pid)) == 1


def test_requeueable_failure_never_held(tmp_path, monkeypatch):
    """SIMULATION program-execution matrix: P-EXEC — a transient failure under the requeue
    ceiling is still owned by the reconciler: never held, the stall notice fires once, and
    the idle tick names the declined node in hold_declined_requeueable."""
    spies = _Spies()
    engine, ledger = _setup(tmp_path, monkeypatch, knob=True, spies=spies)
    pid = "prog-requeue"
    _seed(engine, pid, failure_class="transient", attempts=0)

    for _ in range(2):
        _pass(engine, ledger, spies)

    assert _hold(engine, pid) is None
    assert _events(ledger, event_program_dead_failed_held, pid) == []
    assert len(_events(ledger, event_program_stalled, pid)) == 1
    ticks = _events(ledger, event_program_idle_tick, pid)
    assert ticks[-1]["detail"]["hold_declined_requeueable"] == ["I2"]
    assert spies.drive == [pid, pid]


def test_resume_reevaluates(tmp_path, monkeypatch):
    """SIMULATION program-execution matrix: P-EXEC — an operator `resume` clears the hold;
    the next pass drives the program again (board read included) and, the failure still
    standing, holds it again with a second announced held event."""
    from loom.plan.__main__ import main

    spies = _Spies()
    engine, ledger = _setup(tmp_path, monkeypatch, knob=True, spies=spies)
    pid = "prog-resume"
    _seed(engine, pid, failure_class="work")
    _pass(engine, ledger, spies)
    assert _hold(engine, pid) is not None

    spies.reset()
    assert main(["resume", "--program", pid], engine=engine, ledger=ledger) == 0
    assert _hold(engine, pid) is None

    _pass(engine, ledger, spies)

    assert len(spies.drive) == 1
    assert "list_states" in spies.plane.accesses
    assert _hold(engine, pid) is not None
    assert len(_events(ledger, event_program_dead_failed_held, pid)) == 2


def test_knob_off_unchanged(tmp_path, monkeypatch):
    """SIMULATION program-execution matrix: P-EXEC — knob off: a dead-failed program is
    never held, the stall notice fires once, and no idle tick carries the new key."""
    spies = _Spies()
    engine, ledger = _setup(tmp_path, monkeypatch, knob=False, spies=spies)
    pid = "prog-off"
    _seed(engine, pid, failure_class="work")

    for _ in range(2):
        _pass(engine, ledger, spies)

    assert _hold(engine, pid) is None
    assert len(_events(ledger, event_program_stalled, pid)) == 1
    assert _events(ledger, event_program_dead_failed_held) == []
    assert all("hold_declined_requeueable" not in e["detail"]
               for e in _events(ledger, event_program_idle_tick, pid))
