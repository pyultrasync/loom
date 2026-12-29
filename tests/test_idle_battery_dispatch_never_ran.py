"""Hermetic tests for idle-battery-dispatch-suppresses-never-ran: with
COMPLETION_BATTERY_ON_IDLE on, the idle pass that dispatches the completion battery never
also announces "acceptance battery never ran", and the next tick's reason names the
recorded result. Knob off keeps the never-ran stall notice byte-identical.

SIMULATION program-execution matrix: P-EXEC (finished program -> battery -> proof)."""
from __future__ import annotations

import pytest

from loom.battery.scenario import ScenarioResult
from loom.core.events import (
    event_program_completion_battery_red,
    event_program_idle_tick,
    event_program_stalled,
)
from tests.test_completion_battery_on_idle import _PID, _Harness, pin_idle_switches

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _pinned_idle_switches(monkeypatch):
    pin_idle_switches(monkeypatch)


class _TwoRed(_Harness):
    """The shared harness with a battery of two scenarios that both come back red."""

    def run_battery(self, name, repo, *, battery_root):
        self.battery_calls += 1
        return [ScenarioResult(program_id=name, scenario_id=f"uc-{i}", theme="t",
                               status="red", detail="failed") for i in (1, 2)]


def _last_tick_reason(h):
    return h.kinds(event_program_idle_tick)[-1]["detail"]["reason"]


def _dispatch_and_run(h):
    h.advance()
    assert len(h.spawned) == 1
    assert h.kinds(event_program_stalled) == []
    assert _last_tick_reason(h) == "battery-dispatched"
    h.spawned[0][1]()
    reds = h.kinds(event_program_completion_battery_red)
    assert len(reds) == 1
    assert reds[0]["detail"]["green"] == 0
    assert reds[0]["detail"]["total"] == 2


def test_dispatch_pass_emits_no_never_ran_stall(tmp_path, monkeypatch):
    """P-EXEC: the pass that dispatches the battery emits no never-ran stall notice and
    its idle tick names the dispatch."""
    monkeypatch.setenv("COMPLETION_BATTERY_ON_IDLE", "true")
    h = _TwoRed(tmp_path, monkeypatch)
    _dispatch_and_run(h)


def test_next_tick_reason_names_red_result(tmp_path, monkeypatch):
    """P-EXEC: after a red result, the next tick's reason carries the recorded counts
    from the durable attempt marker; still no stall and no second dispatch."""
    monkeypatch.setenv("COMPLETION_BATTERY_ON_IDLE", "true")
    h = _TwoRed(tmp_path, monkeypatch)
    _dispatch_and_run(h)
    h.advance()
    assert _last_tick_reason(h) == "battery-red:0/2"
    assert h.kinds(event_program_stalled) == []
    assert len(h.spawned) == 1


def test_switch_off_never_ran_stall_unchanged(tmp_path, monkeypatch):
    """P-EXEC: knob off, the finished program still stalls once with the exact
    never-ran notice, every tick reads "stalled", and nothing is dispatched."""
    monkeypatch.setenv("COMPLETION_BATTERY_ON_IDLE", "false")
    h = _TwoRed(tmp_path, monkeypatch)
    h.advance()
    h.advance()
    stalled = h.kinds(event_program_stalled)
    assert len(stalled) == 1
    detail = stalled[0]["detail"]
    assert detail["program_id"] == _PID
    assert detail["missing_proof_reason"] == (
        "acceptance battery never ran / no completion proof exists")
    assert detail["terminal_ids"] == ["I0"]
    assert "acceptance battery never ran" in detail["notice"]
    assert [e["detail"]["reason"] for e in h.kinds(event_program_idle_tick)] == [
        "stalled", "stalled"]
    assert h.spawned == []
