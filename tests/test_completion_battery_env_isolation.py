"""Hermetic regression lock for completion-battery-env-isolation: the completion-battery
tests pin PROGRAM_ADVANCE_NONBLOCKING, PROGRAM_BATTERY_RED_HOLD and
RED_HOLD_RECHECK_ON_MAIN_MOVE themselves, so a server .env exported into the shell (on or
off) never changes a battery outcome.

SIMULATION program-execution matrix: P-EXEC (finished program -> battery -> proof)."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from loom.core.events import (
    event_battery_env_provision_skipped,
    event_program_completion_battery_dispatched,
    event_program_completion_battery_red,
    event_program_idle_tick,
)
from loom.programs.completion_on_idle import read_attempt
from tests.test_completion_battery_on_idle import (
    _PID,
    IDLE_SWITCHES,
    _Harness,
    pin_idle_switches,
)

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[1]
_BATTERY_MODULES = (
    "tests/test_completion_battery_on_idle.py",
    "tests/test_idle_battery_dispatch_never_ran.py",
    "tests/test_completion_proof_lists_attempt.py",
    "tests/test_battery_checkout_env_provision.py",
    "tests/test_battery_red_program_hold.py",
    "tests/test_red_hold_main_moved_notice.py",
    "tests/test_red_hold_recheck_on_main_move.py",
)
_PINNED = (["battery-dispatched", "battery-red:0/1"],
           sorted({event_program_completion_battery_dispatched,
                   event_program_completion_battery_red, event_program_idle_tick,
                   event_battery_env_provision_skipped}),
           1, "red")


def _outcome(tmp_path, monkeypatch, switch, ambient):
    """Export `switch=ambient` first (the shell), then pin as every battery test does,
    and run dispatch -> red worker -> next tick."""
    run_dir = tmp_path / ambient
    run_dir.mkdir()
    with monkeypatch.context() as mp:
        mp.setenv(switch, ambient)
        pin_idle_switches(mp)
        mp.setenv("COMPLETION_BATTERY_ON_IDLE", "true")
        h = _Harness(run_dir, mp, status="red")
        h.advance()
        for _name, work in h.spawned:
            work()
        h.advance()
        return ([e["detail"]["reason"] for e in h.kinds(event_program_idle_tick)],
                sorted({e["kind"] for e in h.ledger.read()}), len(h.spawned),
                (read_attempt(h.state_dir, _PID) or {}).get("outcome"))


@pytest.mark.parametrize("switch", IDLE_SWITCHES)
def test_ambient_switch_on_or_off_gives_same_outcome(tmp_path, monkeypatch, switch):
    """P-EXEC: each switch exported on and off -> identical, pinned-off battery outcome."""
    on = _outcome(tmp_path, monkeypatch, switch, "true")
    off = _outcome(tmp_path, monkeypatch, switch, "false")
    assert on == off == _PINNED


@pytest.mark.slow
@pytest.mark.parametrize("ambient", ["true", "false"])
def test_battery_modules_pass_with_switches_exported(ambient):
    """P-EXEC: the battery modules pass in a child pytest whose environment exports all
    three switches on, and again off."""
    env = {**os.environ, **{name: ambient for name in IDLE_SWITCHES}}
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *_BATTERY_MODULES],
        cwd=_ROOT, env=env, capture_output=True, text=True, check=False, timeout=50)
    assert proc.returncode == 0, proc.stdout[-4000:]
