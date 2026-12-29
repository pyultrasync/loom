"""Hermetic tests for red-battery-hold-recheck-on-main-move: with RED_HOLD_RECHECK_ON_MAIN_MOVE
on (and PROGRAM_BATTERY_RED_HOLD on), an idle pass over a battery-red-held program whose
refs/heads/main differs from the red attempt's sha runs the completion battery ONCE for that
commit (durable completion_attempts/<program>.red-recheck.json written before dispatch);
green clears the hold, red re-holds with the new evidence, and every non-run is one typed
program_red_hold_recheck_skipped. Knob off is byte-identical prior behavior.

SIMULATION program-execution matrix: P-EXEC (finished program -> battery -> proof)."""
from __future__ import annotations

import functools
import json

import pytest
from sqlmodel import Session as DBSession

from loom import switch_registry
from loom.battery.scenario import ScenarioResult
from loom.bool_settings import unrecognized_bool_settings
from loom.config import Config, reset_config
from loom.core.events import (
    event_program_battery_red_held,
    event_program_red_hold_main_moved,
    event_program_red_hold_recheck_cleared,
    event_program_red_hold_recheck_dispatched,
    event_program_red_hold_recheck_reheld,
    event_program_red_hold_recheck_skipped,
)
from loom.plan import idle_advance as idle
from loom.plan.edges import ProgramHold, set_hold
from loom.programs.completion_on_idle import (
    attempt_path,
    maybe_dispatch_completion,
    read_attempt,
)
from tests.test_battery_red_program_hold import _PID, _Harness, _red
from tests.test_completion_battery_on_idle import pin_idle_switches

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _pinned_idle_switches(monkeypatch):
    pin_idle_switches(monkeypatch)

# Shape of a real `git ls-remote . refs/heads/main` reply (git 2.x).
_REPLY = "{sha}\trefs/heads/main\n"


@pytest.fixture
def recheck(monkeypatch):
    monkeypatch.setenv("COMPLETION_BATTERY_ON_IDLE", "true")
    monkeypatch.setenv("PROGRAM_BATTERY_RED_HOLD", "true")
    monkeypatch.setenv("RED_HOLD_RECHECK_ON_MAIN_MOVE", "true")
    monkeypatch.setenv("RED_HOLD_MAIN_MOVED_NOTICE", "false")
    reset_config()


class _FakeMain:
    def __init__(self, sha: str):
        self.sha = sha
        self.calls: list[str] = []

    def __call__(self, _engine, source):
        self.calls.append(source.program_id)
        return _REPLY.format(sha=self.sha)


class _RecheckHarness(_Harness):
    """_Harness whose checkout head sha and battery verdict are switchable per attempt."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.sha = "sha1"
        self.green = False
        self.battery_calls = 0
        self.raise_battery = False

    def run_battery(self, name, repo, *, battery_root):
        self.battery_calls += 1
        if self.raise_battery:
            raise RuntimeError("battery crashed")
        if self.green:
            return [ScenarioResult(program_id=name, scenario_id="uc-1", theme="t",
                                   status="green", detail="ok")]
        return super().run_battery(name, repo, battery_root=battery_root)

    def step(self):
        return functools.partial(
            maybe_dispatch_completion, state_dir=self.state_dir, proof_dir=self.proof_dir,
            battery_root=self.battery_root, spawn=lambda n, fn: self.spawned.append((n, fn)),
            checkout=self.checkout, run_battery=self.run_battery,
            head_sha=lambda _p: self.sha, now=lambda: 1_790_000_000.0)


def _advance(h, read_main):
    idle.advance_idle_programs(h.engine, runner=None, plane=object(), ledger=h.ledger,
                               launch_factory=lambda *a, **k: (lambda *a2, **k2: None),
                               completion_step=h.step(), read_main=read_main)


def _recheck_file(h):
    return h.state_dir / "completion_attempts" / f"{_PID}.red-recheck.json"


def _skips(h, reason):
    return [e for e in h.kinds(event_program_red_hold_recheck_skipped)
            if e["detail"]["reason"] == reason]


def _dispatch_sha2(h):
    _red(h)
    h.sha = "sha2"
    _advance(h, _FakeMain("sha2"))
    assert len(h.spawned) == 2


def test_main_moved_runs_battery_once_for_new_head(tmp_path, monkeypatch, recheck):
    """P-EXEC: main moved off the red sha -> one battery dispatch for the new head, with the
    checked commit recorded durably."""
    h = _RecheckHarness(tmp_path, monkeypatch)
    _dispatch_sha2(h)
    dispatched = h.kinds(event_program_red_hold_recheck_dispatched)
    assert len(dispatched) == 1
    assert dispatched[0]["detail"]["checked_sha"] == "sha2"
    assert dispatched[0]["detail"]["red_sha"] == "sha1"
    assert json.loads(_recheck_file(h).read_text())["checked_sha"] == "sha2"


def test_green_recheck_clears_hold(tmp_path, monkeypatch, recheck):
    """P-EXEC: a green recheck on the new head clears the battery-red hold, typed."""
    h = _RecheckHarness(tmp_path, monkeypatch)
    _dispatch_sha2(h)
    h.green = True
    h.spawned[-1][1]()
    _advance(h, _FakeMain("sha2"))
    assert h.hold() is None
    cleared = h.kinds(event_program_red_hold_recheck_cleared)
    assert len(cleared) == 1
    assert cleared[0]["detail"]["checked_sha"] == "sha2"
    assert cleared[0]["detail"]["sha"] == "sha2"
    assert read_attempt(h.state_dir, _PID)["outcome"] == "proof_written"
    assert h.battery_calls == 2


def test_red_recheck_reholds_with_new_evidence(tmp_path, monkeypatch, recheck):
    """P-EXEC: a red recheck re-holds (new epoch) carrying the new commit's evidence."""
    h = _RecheckHarness(tmp_path, monkeypatch)
    _dispatch_sha2(h)
    prior_held_at, _ = h.hold()
    h.output = "boom2"
    h.spawned[-1][1]()
    _advance(h, _FakeMain("sha2"))
    hold = h.hold()
    assert hold is not None
    assert hold[0] != prior_held_at
    assert "boom2" in hold[1]
    reheld = h.kinds(event_program_red_hold_recheck_reheld)
    assert len(reheld) == 1
    assert reheld[0]["detail"]["sha"] == "sha2"
    assert reheld[0]["detail"]["checked_sha"] == "sha2"
    assert h.kinds(event_program_battery_red_held)[-1]["detail"]["sha"] == "sha2"


def test_same_commit_never_rerun(tmp_path, monkeypatch, recheck):
    """P-EXEC: a checked commit is never re-run — not while in flight, not after a failed
    attempt, not after a restart."""
    h = _RecheckHarness(tmp_path, monkeypatch)
    _dispatch_sha2(h)
    _advance(h, _FakeMain("sha2"))
    assert len(h.spawned) == 2
    assert len(_skips(h, "recheck-in-flight")) == 1
    h.raise_battery = True
    h.spawned[-1][1]()
    assert read_attempt(h.state_dir, _PID)["outcome"] == "run_failed"
    reset_config()  # restart
    _advance(h, _FakeMain("sha2"))
    _advance(h, _FakeMain("sha2"))
    assert len(h.spawned) == 2
    assert h.battery_calls == 2
    assert len(_skips(h, "already-checked")) == 1


def test_unmoved_main_skips_typed(tmp_path, monkeypatch, recheck):
    """P-EXEC: main still at the red sha -> no battery run, exactly one typed skip."""
    h = _RecheckHarness(tmp_path, monkeypatch)
    _red(h)
    for _ in range(3):
        _advance(h, _FakeMain("sha1"))
    assert len(h.spawned) == 1
    assert len(_skips(h, "main-not-moved")) == 1


def test_operator_rehold_not_cleared(tmp_path, monkeypatch, recheck):
    """P-EXEC: a hold changed by the operator meanwhile is never cleared by a green recheck."""
    h = _RecheckHarness(tmp_path, monkeypatch)
    _dispatch_sha2(h)
    h.green = True
    h.spawned[-1][1]()
    with DBSession(h.engine) as s:
        set_hold(s, program_id=_PID, reason="operator")
    _advance(h, _FakeMain("sha2"))
    hold = h.hold()
    assert hold is not None and hold[1] == "operator"
    assert h.kinds(event_program_red_hold_recheck_cleared) == []


def test_switch_off_hold_unchanged_byte_for_byte(tmp_path, monkeypatch, recheck):
    """P-EXEC regression lock: RED_HOLD_RECHECK_ON_MAIN_MOVE off -> hold row and attempt
    marker untouched, no recheck file, no recheck event; the notice still fires once."""
    monkeypatch.setenv("RED_HOLD_RECHECK_ON_MAIN_MOVE", "false")
    monkeypatch.setenv("RED_HOLD_MAIN_MOVED_NOTICE", "true")
    reset_config()
    h = _RecheckHarness(tmp_path, monkeypatch)
    _red(h)

    def _row():
        with DBSession(h.engine) as s:
            r = s.get(ProgramHold, _PID)
            return (r.held, r.reason, r.held_at)

    row_before = _row()
    marker_before = attempt_path(h.state_dir, _PID).read_bytes()
    for _ in range(3):
        _advance(h, _FakeMain("sha2"))
    assert len(h.spawned) == 1
    assert _row() == row_before
    assert attempt_path(h.state_dir, _PID).read_bytes() == marker_before
    assert not _recheck_file(h).exists()
    assert [e for e in h.ledger.read()
            if e["kind"].startswith("program_red_hold_recheck_")] == []
    assert len(h.kinds(event_program_red_hold_main_moved)) == 1


def test_switch_default_on(monkeypatch):
    """P-EXEC: RED_HOLD_RECHECK_ON_MAIN_MOVE is default-on: unset or blank reads on, an
    explicit false/0/no/off (case- and whitespace-insensitive) reads off; the boot report
    recognizes the off word and the switch left the default-off registry."""
    monkeypatch.delenv("RED_HOLD_RECHECK_ON_MAIN_MOVE", raising=False)
    assert Config().red_hold_recheck_on_main_move is True
    for raw, want in (("", True), ("true", True), ("false", False), ("0", False),
                      ("no", False), ("off", False), (" OFF ", False)):
        monkeypatch.setenv("RED_HOLD_RECHECK_ON_MAIN_MOVE", raw)
        assert Config().red_hold_recheck_on_main_move is want, raw
    assert unrecognized_bool_settings({"RED_HOLD_RECHECK_ON_MAIN_MOVE": "off"}) == []
    assert "RED_HOLD_RECHECK_ON_MAIN_MOVE" not in switch_registry.SWITCH_REGISTRY


def test_knob_unset_main_moved_runs_battery_once(tmp_path, monkeypatch):
    """P-EXEC: with RED_HOLD_RECHECK_ON_MAIN_MOVE, PROGRAM_BATTERY_RED_HOLD and
    RED_HOLD_MAIN_MOVED_NOTICE all unset (the combined default), a red-held program whose main
    moved is rechecked once."""
    monkeypatch.setenv("COMPLETION_BATTERY_ON_IDLE", "true")
    for name in ("PROGRAM_BATTERY_RED_HOLD", "RED_HOLD_RECHECK_ON_MAIN_MOVE",
                 "RED_HOLD_MAIN_MOVED_NOTICE"):
        monkeypatch.delenv(name, raising=False)
    reset_config()
    h = _RecheckHarness(tmp_path, monkeypatch)
    _dispatch_sha2(h)
    dispatched = h.kinds(event_program_red_hold_recheck_dispatched)
    assert len(dispatched) == 1
    assert dispatched[0]["detail"]["checked_sha"] == "sha2"
    assert json.loads(_recheck_file(h).read_text())["checked_sha"] == "sha2"
    assert len(h.kinds(event_program_red_hold_main_moved)) <= 1
