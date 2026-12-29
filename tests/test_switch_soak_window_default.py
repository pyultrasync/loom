"""Dark-switch soak window with one shared default (dark-switch-soak-window-default):
SIMULATION observability lens (B48). Every registered switch resolves a soak window --
its declared soak_days, else the single DEFAULT_SOAK_DAYS -- so a REAL registry switch
still inside its window with no fires is reported within_soak, not dormant.

Hermetic: empty ledger file in tmp_path, injected clock, injected instrumented set.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from loom import switch_registry
from loom.core import events

pytestmark = pytest.mark.unit

REAL_KNOB = "DEPLOY_VERIFY_ROLLBACK"
_DAY = 86400


def _landed(rec: switch_registry.SwitchRecord) -> float:
    return datetime.fromisoformat(rec.landed_at).replace(tzinfo=UTC).timestamp()


def _empty_ledger(tmp_path):
    path = tmp_path / "events.jsonl"
    path.write_text("", encoding="utf-8")
    return path


def test_real_switch_inside_resolved_window_is_within_soak(tmp_path):
    """Observability lens (B48): a real registry switch with no fires, inside its
    resolved soak window, is within_soak -- not dormant."""
    rec = switch_registry.switch_record(REAL_KNOB)
    report = switch_registry.classify_switch_fires(
        {REAL_KNOB: rec}, _empty_ledger(tmp_path),
        now=lambda: _landed(rec) + _DAY, instrumented=frozenset({REAL_KNOB}),
    )
    assert report.outcome == switch_registry.OUTCOME_REPORT
    assert report.ledger_status == switch_registry.LEDGER_READ
    (row,) = report.rows
    assert row.fire_class == switch_registry.CLASS_WITHIN_SOAK
    assert row.fire_count == 0
    assert row.soak_days == switch_registry.resolved_soak_days(rec)


def test_real_switch_past_resolved_window_is_dormant(tmp_path):
    """Observability lens (B48): the same switch past its resolved window is dormant."""
    rec = switch_registry.switch_record(REAL_KNOB)
    soak = switch_registry.resolved_soak_days(rec)
    report = switch_registry.classify_switch_fires(
        {REAL_KNOB: rec}, _empty_ledger(tmp_path),
        now=lambda: _landed(rec) + (soak + 1) * _DAY, instrumented=frozenset({REAL_KNOB}),
    )
    (row,) = report.rows
    assert row.fire_class == switch_registry.CLASS_DORMANT


def test_undeclared_window_resolves_to_shared_default():
    """Observability lens (B48): a switch naming no window takes the one shared default."""
    rec = switch_registry.SwitchRecord(
        "X_KNOB", "2026-11-01", events.event_merge_policy_tier_resolved
    )
    assert rec.soak_days is None
    assert switch_registry.resolved_soak_days(rec) == switch_registry.DEFAULT_SOAK_DAYS


def test_declared_window_is_kept(tmp_path):
    """Observability lens (B48): a switch naming its own window keeps it, in the report too."""
    rec = switch_registry.SwitchRecord(
        "X_KNOB", "2026-11-01", events.event_merge_policy_tier_resolved, soak_days=7
    )
    assert switch_registry.resolved_soak_days(rec) == 7
    report = switch_registry.classify_switch_fires(
        {"X_KNOB": rec}, _empty_ledger(tmp_path),
        now=lambda: _landed(rec) + 8 * _DAY, instrumented=frozenset({"X_KNOB"}),
    )
    (row,) = report.rows
    assert row.soak_days == 7
    assert row.fire_class == switch_registry.CLASS_DORMANT


def test_every_registered_switch_resolves_without_default_copies():
    """Observability lens (B48): every real switch resolves a positive window, and no
    registry entry carries a per-switch copy of the shared default."""
    for knob, rec in switch_registry.SWITCH_REGISTRY.items():
        soak = switch_registry.resolved_soak_days(rec)
        assert isinstance(soak, int) and soak > 0, knob
        assert rec.soak_days != switch_registry.DEFAULT_SOAK_DAYS, knob
