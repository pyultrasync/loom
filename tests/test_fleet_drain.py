"""loom-fleet-drain-restart-resume — dark fleet drain→restart→resume executor.

SIMULATION R1 (substrate restart) / E14 (classified pause + operator escalation):
regression-lock inertness, per-phase typed events, single-notice-per-episode for a
multi-lane fleet, held-phase-no-reopen, and injectable-wait convergence.
"""
from __future__ import annotations

import pytest

from loom.core.events import (
    EventLedger,
    event_fleet_drain_armed,
    event_fleet_phase_failure_held,
    event_fleet_quiesced,
    event_fleet_restart_triggered,
    event_fleet_resumed,
    event_fleet_verified,
)
from loom.fleet_drain import (
    DISABLED,
    QUIESCE_TIMEOUT,
    RESUMED,
    VERIFY_TIMEOUT,
    _drain_restart_enabled,
    drain_restart_episode,
)

pytestmark = pytest.mark.unit


class _Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def monotonic(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.t += s


def _spy():
    calls: list = []
    return calls, (lambda *a: calls.append(a))


def _ledger(tmp_path):
    return EventLedger(tmp_path / "events.jsonl", now=lambda: 0.0)


def _kinds(ledger):
    return [r["kind"] for r in ledger.read()]


def test_knob_defaults_off(monkeypatch):
    """Regression-lock: DRAIN_RESTART_EXECUTOR is OFF unset, ON only for truthy tokens."""
    monkeypatch.delenv("DRAIN_RESTART_EXECUTOR", raising=False)
    assert _drain_restart_enabled() is False
    for tok in ("1", "true", "on", "yes"):
        monkeypatch.setenv("DRAIN_RESTART_EXECUTOR", tok)
        assert _drain_restart_enabled() is True
    monkeypatch.setenv("DRAIN_RESTART_EXECUTOR", "0")
    assert _drain_restart_enabled() is False


def test_disabled_is_inert(tmp_path):
    """Regression-lock: disabled episode mutates NO admission and triggers NO restart."""
    calls = {"hold": 0, "release": 0, "restart": 0, "notify": 0}
    ledger = _ledger(tmp_path)
    verdict = drain_restart_episode(
        hold=lambda: calls.__setitem__("hold", calls["hold"] + 1),
        release=lambda: calls.__setitem__("release", calls["release"] + 1),
        running_count=lambda: 0,
        restart=lambda: calls.__setitem__("restart", calls["restart"] + 1) or True,
        verify=lambda: True,
        notify=lambda m: calls.__setitem__("notify", calls["notify"] + 1),
        ledger=ledger,
        enabled=False,
    )
    assert verdict == DISABLED
    assert calls == {"hold": 0, "release": 0, "restart": 0, "notify": 0}
    assert ledger.read() == []


def test_full_episode_emits_each_phase_event_and_one_notice(tmp_path):
    """Multi-lane fleet: every phase event fires in order and exactly ONE notice."""
    clock = _Clock()
    ledger = _ledger(tmp_path)
    notices, notify = _spy()
    counts = iter([3, 2, 0])  # multi-lane fleet draining to quiescence
    verdict = drain_restart_episode(
        hold=lambda: None, release=lambda: None,
        running_count=lambda: next(counts),
        restart=lambda: True, verify=lambda: True,
        notify=notify, ledger=ledger,
        enabled=True, sleep=clock.sleep, monotonic=clock.monotonic,
    )
    assert verdict == RESUMED
    assert _kinds(ledger) == [
        event_fleet_drain_armed, event_fleet_quiesced,
        event_fleet_restart_triggered, event_fleet_verified, event_fleet_resumed,
    ]
    assert len(notices) == 1


def test_held_verify_phase_does_not_reopen_admissions(tmp_path):
    """A classified verify failure holds the episode OPEN: release is NEVER called."""
    clock = _Clock()
    ledger = _ledger(tmp_path)
    notices, notify = _spy()
    released: list = []
    verdict = drain_restart_episode(
        hold=lambda: None, release=lambda: released.append(1),
        running_count=lambda: 0,
        restart=lambda: True, verify=lambda: False,  # never verifies
        notify=notify, ledger=ledger,
        enabled=True, sleep=clock.sleep, monotonic=clock.monotonic,
        verify_timeout_sec=5.0, verify_interval_sec=1.0,
    )
    assert verdict == VERIFY_TIMEOUT
    assert released == []                       # admissions stay drained
    assert event_fleet_resumed not in _kinds(ledger)
    held = [r for r in ledger.read() if r["kind"] == event_fleet_phase_failure_held]
    assert len(held) == 1
    assert held[0]["detail"]["failure_class"] == "environment"
    assert len(notices) == 1


def test_quiesce_timeout_holds_before_restart(tmp_path):
    """Run slots never drain -> quiesce-timeout: held, no restart, no reopen, one notice."""
    clock = _Clock()
    ledger = _ledger(tmp_path)
    notices, notify = _spy()
    restarted: list = []
    released: list = []
    verdict = drain_restart_episode(
        hold=lambda: None, release=lambda: released.append(1),
        running_count=lambda: 5,                # always busy
        restart=lambda: restarted.append(1) or True,
        verify=lambda: True, notify=notify, ledger=ledger,
        enabled=True, sleep=clock.sleep, monotonic=clock.monotonic,
        quiesce_timeout_sec=4.0, quiesce_interval_sec=1.0,
    )
    assert verdict == QUIESCE_TIMEOUT
    assert restarted == [] and released == []
    assert event_fleet_quiesced not in _kinds(ledger)
    assert len(notices) == 1
