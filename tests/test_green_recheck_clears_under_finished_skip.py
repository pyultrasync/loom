"""Hermetic tests for green-recheck-clears-hold-under-finished-skip: with
GREEN_RECHECK_CLEARS_UNDER_FINISHED_SKIP on (plus PROGRAM_SKIP_FINISHED_GREEN and
RED_HOLD_RECHECK_ON_MAIN_MOVE), the finished-green skip first resolves a green recheck of the
recheck's own battery-red hold (clear + typed program_red_hold_recheck_cleared); an
operator-changed or missing hold is one typed program_red_hold_recheck_skipped. Default-on
(unset or blank = on); an explicit off leaves the hold row untouched.

SIMULATION program-execution matrix: P-EXEC (finished program -> battery -> proof)."""
from __future__ import annotations

import pytest
from sqlmodel import Session as DBSession

from loom.config import config, reset_config
from loom.core.events import (
    event_program_finished_green,
    event_program_red_hold_recheck_cleared,
    event_program_red_hold_recheck_reheld,
    event_program_red_hold_recheck_skipped,
)
from loom.plan import idle_advance as idle
from loom.plan.edges import ProgramHold, clear_hold, set_hold
from tests.test_battery_red_program_hold import _PID
from tests.test_completion_battery_on_idle import pin_idle_switches
from tests.test_red_hold_recheck_on_main_move import (
    _advance,
    _dispatch_sha2,
    _FakeMain,
    _RecheckHarness,
)

pytestmark = pytest.mark.unit

_RECHECK_REASONS = {"hold-not-recheck-owned", "hold-missing", "recheck-not-green",
                    "recheck-marker-unreadable"}


@pytest.fixture
def switches(monkeypatch):
    pin_idle_switches(monkeypatch)
    for name in ("COMPLETION_BATTERY_ON_IDLE", "PROGRAM_BATTERY_RED_HOLD",
                 "RED_HOLD_RECHECK_ON_MAIN_MOVE", "PROGRAM_SKIP_FINISHED_GREEN",
                 "GREEN_RECHECK_CLEARS_UNDER_FINISHED_SKIP"):
        monkeypatch.setenv(name, "true")
    monkeypatch.setenv("RED_HOLD_MAIN_MOVED_NOTICE", "false")
    reset_config()


def _harness(tmp_path, monkeypatch):
    h = _RecheckHarness(tmp_path, monkeypatch)
    monkeypatch.setattr(idle, "default_proof_dir", lambda: h.proof_dir)
    return h


def _skips(h, reason):
    return [e for e in h.kinds(event_program_red_hold_recheck_skipped)
            if e["detail"]["reason"] == reason]


def _green_worker(h):
    h.green = True
    h.spawned[-1][1]()


@pytest.mark.parametrize("raw", [None, "", "  "])
def test_switch_default_on(monkeypatch, raw):
    """P-EXEC: the knob is default-on — unset or blank means on."""
    if raw is None:
        monkeypatch.delenv("GREEN_RECHECK_CLEARS_UNDER_FINISHED_SKIP", raising=False)
    else:
        monkeypatch.setenv("GREEN_RECHECK_CLEARS_UNDER_FINISHED_SKIP", raw)
    reset_config()
    assert config().green_recheck_clears_under_finished_skip is True


@pytest.mark.parametrize("raw", ["false", "0", "no", "off", " OFF "])
def test_switch_explicit_off(monkeypatch, raw):
    """P-EXEC: only an explicit off word turns the knob off."""
    monkeypatch.setenv("GREEN_RECHECK_CLEARS_UNDER_FINISHED_SKIP", raw)
    reset_config()
    assert config().green_recheck_clears_under_finished_skip is False


def test_unset_switch_clears_hold_under_default_finished_skip(switches, tmp_path, monkeypatch):
    """P-EXEC: with GREEN_RECHECK_CLEARS_UNDER_FINISHED_SKIP and PROGRAM_SKIP_FINISHED_GREEN
    both unset (their shipped defaults), a green recheck still clears its own hold."""
    monkeypatch.delenv("GREEN_RECHECK_CLEARS_UNDER_FINISHED_SKIP", raising=False)
    monkeypatch.delenv("PROGRAM_SKIP_FINISHED_GREEN", raising=False)
    reset_config()
    h = _harness(tmp_path, monkeypatch)
    _dispatch_sha2(h)
    _green_worker(h)
    _advance(h, _FakeMain("sha2"))
    _advance(h, _FakeMain("sha2"))
    assert h.hold() is None
    assert len(h.kinds(event_program_red_hold_recheck_cleared)) == 1
    assert len(h.kinds(event_program_finished_green)) == 1


def test_green_recheck_clears_hold_under_finished_skip(switches, tmp_path, monkeypatch):
    """P-EXEC: a green recheck clears its own hold even though the finished skip runs first;
    cleared and finished_green each fire exactly once."""
    h = _harness(tmp_path, monkeypatch)
    _dispatch_sha2(h)
    _green_worker(h)
    _advance(h, _FakeMain("sha2"))
    _advance(h, _FakeMain("sha2"))
    assert h.hold() is None
    assert len(h.kinds(event_program_red_hold_recheck_cleared)) == 1
    assert len(h.kinds(event_program_finished_green)) == 1
    assert _skips(h, "hold-missing") == []


def test_red_recheck_reholds_under_finished_skip(switches, tmp_path, monkeypatch):
    """P-EXEC: a red recheck still re-holds with a new epoch; nothing is cleared."""
    h = _harness(tmp_path, monkeypatch)
    _dispatch_sha2(h)
    prior, _ = h.hold()
    h.output = "boom2"
    h.spawned[-1][1]()
    _advance(h, _FakeMain("sha2"))
    hold = h.hold()
    assert hold is not None and hold[0] != prior
    assert len(h.kinds(event_program_red_hold_recheck_reheld)) == 1
    assert h.kinds(event_program_red_hold_recheck_cleared) == []


def test_operator_changed_hold_never_cleared_typed(switches, tmp_path, monkeypatch):
    """P-EXEC: an operator-changed hold survives a green recheck, with one typed skip."""
    h = _harness(tmp_path, monkeypatch)
    _dispatch_sha2(h)
    _green_worker(h)
    with DBSession(h.engine) as s:
        set_hold(s, program_id=_PID, reason="operator")
    _advance(h, _FakeMain("sha2"))
    _advance(h, _FakeMain("sha2"))
    hold = h.hold()
    assert hold is not None and hold[1] == "operator"
    assert h.kinds(event_program_red_hold_recheck_cleared) == []
    assert len(_skips(h, "hold-not-recheck-owned")) == 1


def test_missing_hold_row_typed(switches, tmp_path, monkeypatch):
    """P-EXEC: a hold gone before the green recheck resolves is one typed hold-missing skip."""
    h = _harness(tmp_path, monkeypatch)
    _dispatch_sha2(h)
    _green_worker(h)
    with DBSession(h.engine) as s:
        clear_hold(s, _PID)
    _advance(h, _FakeMain("sha2"))
    _advance(h, _FakeMain("sha2"))
    assert h.kinds(event_program_red_hold_recheck_cleared) == []
    assert len(_skips(h, "hold-missing")) == 1


def test_switch_off_hold_unchanged_under_finished_skip(switches, tmp_path, monkeypatch):
    """P-EXEC regression lock: knob off -> the finished skip leaves the hold row untouched and
    emits no new recheck refusal."""
    monkeypatch.setenv("GREEN_RECHECK_CLEARS_UNDER_FINISHED_SKIP", "false")
    reset_config()
    h = _harness(tmp_path, monkeypatch)
    _dispatch_sha2(h)
    _green_worker(h)

    def _row():
        with DBSession(h.engine) as s:
            r = s.get(ProgramHold, _PID)
            return (r.held, r.reason, r.held_at)

    before = _row()
    _advance(h, _FakeMain("sha2"))
    _advance(h, _FakeMain("sha2"))
    assert _row() == before
    assert h.kinds(event_program_red_hold_recheck_cleared) == []
    assert len(h.kinds(event_program_finished_green)) == 1
    assert [e for e in h.kinds(event_program_red_hold_recheck_skipped)
            if e["detail"]["reason"] in _RECHECK_REASONS] == []
