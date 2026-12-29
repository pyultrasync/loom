"""Hermetic tests for red-battery-program-hold: with PROGRAM_BATTERY_RED_HOLD on, the idle
tick that reads a finished program's completion-battery attempt recorded RED holds the
program ONCE (durable ProgramHold, typed program_battery_red_held naming the red scenarios
and the captured output, or saying it is empty); later passes skip it with ONE typed
program_battery_red_hold_skipped per hold; an operator resume clears it and the next tick
holds it again while the attempt stays red. Knob off is byte-identical prior behavior.

SIMULATION program-execution matrix: P-EXEC (finished program -> battery -> proof)."""
from __future__ import annotations

import argparse
import functools
from contextlib import contextmanager

import pytest
from sqlmodel import Session as DBSession

import loom.plan.idle_advance as idle
from loom import switch_registry
from loom.battery.scenario import ScenarioResult
from loom.bool_settings import unrecognized_bool_settings
from loom.config import Config, reset_config
from loom.core.events import (
    EventLedger,
    event_program_battery_red_held,
    event_program_battery_red_hold_skipped,
    event_program_idle_tick,
)
from loom.plan.__main__ import _hold
from loom.plan.contracts import ProgramBrief, UseCase
from loom.plan.edges import get_hold, set_hold, set_program_source, upsert_program_node
from loom.plan.executor import ExecutionResult
from loom.programs.completion_on_idle import maybe_dispatch_completion, read_attempt
from loom.storage import RunStatus, init_db, make_engine
from tests.test_completion_battery_on_idle import pin_idle_switches

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _pinned_idle_switches(monkeypatch):
    pin_idle_switches(monkeypatch)

_REPO = "https://github.com/o/r"
_PID = "prog-done"


class _Harness:
    """Seeded program + every injected seam (spawn/checkout/battery/sha) — the shape of
    tests/test_completion_battery_on_idle.py::_Harness, with a RED battery carrying (or
    not) captured command output."""

    def __init__(self, tmp_path, monkeypatch, *, statuses=(RunStatus.done.value,),
                 output="boom", exit_code=1):
        monkeypatch.setenv("LOOM_HOME", str(tmp_path / "home"))
        monkeypatch.setenv("LOOM_PROGRAM_LEASE_DIR", str(tmp_path / "leases"))
        monkeypatch.setenv("GRAPH_CHECKPOINT_PATH",
                           str(tmp_path / "state" / "checkpoints.sqlite"))
        monkeypatch.setattr("loom.programs.program_evidence.default_battery_root",
                            lambda: tmp_path / "battery")
        reset_config()
        self.tmp = tmp_path
        self.state_dir = tmp_path / "state"
        self.proof_dir = tmp_path / "proofs"
        self.battery_root = tmp_path / "battery"
        (self.battery_root / "bat").mkdir(parents=True)
        (self.battery_root / "bat" / "scenario_01.py").write_text("# stub\n")
        self.engine = make_engine(f"sqlite:///{tmp_path}/loom.db")
        init_db(self.engine)
        brief = ProgramBrief(goal="g", config_answers={"program": "bat", "user_id": "u"},
                             use_cases=[UseCase(id="uc-1", actor="a", scenario="s",
                                                expected_outcome="o")])
        with DBSession(self.engine) as s:
            set_program_source(s, program_id=_PID, repo=_REPO,
                               brief_json=brief.model_dump_json())
            for i, st in enumerate(statuses):
                upsert_program_node(s, program_id=_PID, issue_id=f"I{i}", need="n",
                                    status=st, pr_url="")
        monkeypatch.setattr(idle, "program_tick_drive",
                            lambda *a, **k: ExecutionResult(program_id=_PID, launched=[]))
        self.ledger = EventLedger(tmp_path / "events.jsonl")
        self.spawned: list = []
        self.output = output
        self.exit_code = exit_code

    @contextmanager
    def checkout(self, _repo_url, _user_id):
        yield self.tmp / "co"

    def run_battery(self, name, _repo, *, battery_root):
        return [ScenarioResult(program_id=name, scenario_id="uc-1", theme="t",
                               status="red", detail="failed", exit_code=self.exit_code,
                               output=self.output)]

    def step(self):
        return functools.partial(
            maybe_dispatch_completion, state_dir=self.state_dir, proof_dir=self.proof_dir,
            battery_root=self.battery_root, spawn=lambda n, fn: self.spawned.append((n, fn)),
            checkout=self.checkout, run_battery=self.run_battery,
            head_sha=lambda _p: "sha1", now=lambda: 1_790_000_000.0)

    def advance(self):
        idle.advance_idle_programs(self.engine, runner=None, plane=object(),
                                   ledger=self.ledger,
                                   launch_factory=lambda *a, **k: (lambda *a2, **k2: None),
                                   completion_step=self.step())

    def kinds(self, kind):
        return [e for e in self.ledger.read() if e["kind"] == kind]

    def ticks(self):
        return [e for e in self.kinds(event_program_idle_tick)
                if e["detail"].get("program_id") == _PID]

    def hold(self):
        with DBSession(self.engine) as s:
            row = get_hold(s, _PID)
            return None if row is None else (row.held_at, row.reason)


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setenv("COMPLETION_BATTERY_ON_IDLE", "true")
    reset_config()


@pytest.fixture
def red_hold(monkeypatch, on):  # `on` first: the battery knob
    monkeypatch.setenv("PROGRAM_BATTERY_RED_HOLD", "true")
    reset_config()


def _red(h):
    """advance (dispatch) -> run the spawned worker (RED marker) -> advance (hold tick)."""
    h.advance()
    assert len(h.spawned) == 1
    h.spawned[0][1]()
    assert read_attempt(h.state_dir, _PID)["outcome"] == "red"
    h.advance()


def test_red_battery_held_once_with_typed_reason_and_output(tmp_path, monkeypatch, red_hold):
    """P-EXEC: a finished program whose battery attempt is RED is held once, with a typed
    event naming the red scenarios and the captured output."""
    h = _Harness(tmp_path, monkeypatch)
    _red(h)
    held = h.kinds(event_program_battery_red_held)
    assert len(held) == 1
    d = held[0]["detail"]
    assert d["red"] == ["uc-1"]
    assert d["output"] == {"uc-1": "boom"}
    assert d["output_empty"] is False
    hold = h.hold()
    assert hold is not None
    assert "uc-1" in hold[1] and "boom" in hold[1]
    assert h.ticks()[-1]["detail"]["reason"] == "battery-red-held"


def test_red_battery_without_output_says_empty(tmp_path, monkeypatch, red_hold):
    """P-EXEC: a RED attempt with no captured output is still held, and says it is empty."""
    h = _Harness(tmp_path, monkeypatch, output="", exit_code=None)
    _red(h)
    held = h.kinds(event_program_battery_red_held)
    assert len(held) == 1
    assert held[0]["detail"]["output"] == {}
    assert held[0]["detail"]["output_empty"] is True
    hold = h.hold()
    assert hold is not None and hold[1].endswith("output: (empty)")


def test_later_ticks_skip_held_program_once(tmp_path, monkeypatch, red_hold):
    """P-EXEC: later passes skip the held program with exactly one typed skip per hold,
    never re-hold it, never tick it, never re-dispatch the battery."""
    h = _Harness(tmp_path, monkeypatch)
    _red(h)
    held_at, _ = h.hold()
    ticks_after_hold = len(h.ticks())
    for _ in range(3):
        h.advance()
    held = h.kinds(event_program_battery_red_held)
    skips = h.kinds(event_program_battery_red_hold_skipped)
    assert len(held) == 1
    assert len(skips) == 1
    assert skips[0]["detail"]["reason"] == "battery_red"
    assert skips[0]["detail"]["held_at"] == held[0]["detail"]["held_at"]
    assert h.hold()[0] == held_at
    assert len(h.ticks()) == ticks_after_hold
    assert len(h.spawned) == 1


def test_operator_resume_reholds_while_red(tmp_path, monkeypatch, red_hold):
    """P-EXEC: an operator resume clears the hold; the attempt is still RED, so the next
    tick holds it again (a fresh typed event) and the new hold gets its own one skip."""
    h = _Harness(tmp_path, monkeypatch)
    _red(h)
    h.advance()
    assert len(h.kinds(event_program_battery_red_hold_skipped)) == 1
    rc = _hold(argparse.Namespace(command="resume", program=_PID),
               engine=h.engine, ledger=h.ledger)
    assert rc == 0
    assert h.hold() is None
    h.advance()
    held = h.kinds(event_program_battery_red_held)
    assert len(held) == 2
    assert held[1]["detail"]["red"] == ["uc-1"]
    assert held[1]["detail"]["hold_reason"].startswith("battery_red: red uc-1")
    assert h.hold() is not None
    h.advance()
    assert len(h.kinds(event_program_battery_red_hold_skipped)) == 2


def test_manual_hold_is_not_reported_as_battery_red(tmp_path, monkeypatch, red_hold):
    """P-EXEC: an operator hold on an unfinished program keeps today's silent skip — no
    battery-red held or skip event, even with the knob on."""
    h = _Harness(tmp_path, monkeypatch, statuses=(RunStatus.running.value,))
    with DBSession(h.engine) as s:
        set_hold(s, program_id=_PID, reason="operator")
    h.advance()
    h.advance()
    assert h.kinds(event_program_battery_red_held) == []
    assert h.kinds(event_program_battery_red_hold_skipped) == []


def test_switch_off_regression_lock(tmp_path, monkeypatch, on):
    """P-EXEC: PROGRAM_BATTERY_RED_HOLD explicitly off -> no hold, no held/skip events, no
    evidence in the marker, and every tick after the worker reports the prior battery-red reason."""
    monkeypatch.setenv("PROGRAM_BATTERY_RED_HOLD", "false")
    reset_config()
    h = _Harness(tmp_path, monkeypatch)
    h.advance()
    h.spawned[0][1]()
    ticks_before = len(h.ticks())
    h.advance()
    for _ in range(3):
        h.advance()
    assert h.hold() is None
    assert h.kinds(event_program_battery_red_held) == []
    assert h.kinds(event_program_battery_red_hold_skipped) == []
    assert "evidence" not in read_attempt(h.state_dir, _PID)
    after = h.ticks()[ticks_before:]
    assert len(after) == 4
    assert all(t["detail"]["reason"] == "battery-red:0/1" for t in after)


def test_unset_switch_holds_red_program(tmp_path, monkeypatch, on):
    """P-EXEC: PROGRAM_BATTERY_RED_HOLD unset (default-on) -> a finished program whose
    battery attempt is RED is held once with the typed program_battery_red_held event."""
    monkeypatch.delenv("PROGRAM_BATTERY_RED_HOLD", raising=False)
    reset_config()
    h = _Harness(tmp_path, monkeypatch)
    _red(h)
    assert len(h.kinds(event_program_battery_red_held)) == 1
    assert h.hold() is not None
    assert h.ticks()[-1]["detail"]["reason"] == "battery-red-held"


def test_switch_reader_defaults_on(monkeypatch):
    """P-EXEC: the reader is default-on (unset or blank = on); an explicit off word is off;
    the boot report recognizes the off word and the switch left the default-off registry."""
    monkeypatch.delenv("PROGRAM_BATTERY_RED_HOLD", raising=False)
    assert Config().program_battery_red_hold is True
    monkeypatch.setenv("PROGRAM_BATTERY_RED_HOLD", "")
    assert Config().program_battery_red_hold is True
    for v in ("false", "0", "no", "off", " OFF "):
        monkeypatch.setenv("PROGRAM_BATTERY_RED_HOLD", v)
        assert Config().program_battery_red_hold is False, v
    monkeypatch.setenv("PROGRAM_BATTERY_RED_HOLD", "true")
    assert Config().program_battery_red_hold is True
    assert unrecognized_bool_settings({"PROGRAM_BATTERY_RED_HOLD": "off"}) == []
    assert "PROGRAM_BATTERY_RED_HOLD" not in switch_registry.SWITCH_REGISTRY
