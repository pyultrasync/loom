"""Tests for loom.switch_registry — dark-switch fire-evidence registry.

B48 loud-flagging / no-silent-seams (docs/SIMULATION.md observability lens): a
registered switch's landed_at + fire_event are readable, and firing the recorder
writes EXACTLY ONE typed event of the declared kind. Hermetic — real EventLedger
in tmp_path, fixed now= seam, no network.
"""
from pathlib import Path

import pytest

from loom import switch_registry
from loom.bool_settings import BOOL_READER_RULES
from loom.core import events
from loom.core.config_doctor import registry_knobs
from loom.core.events import EventLedger

pytestmark = pytest.mark.unit


def test_registry_exposes_landed_at_and_fire_event():
    rec = switch_registry.switch_record("MERGE_GATE_DETERMINISTIC")
    assert rec.landed_at == "2026-09-16"
    assert rec.fire_event == events.event_merge_policy_tier_resolved


def test_record_fire_emits_exactly_the_declared_event_once(tmp_path):
    ledger = EventLedger(tmp_path / "events.jsonl", now=lambda: 123.0)
    rec = switch_registry.record_fire(
        ledger, "BATTERY_EMIT_SCENARIO_TESTS", run_id="loom-r1",
    )
    assert rec["kind"] == events.event_battery_scenario_tests_emitted
    assert rec["detail"]["switch_knob"] == "BATTERY_EMIT_SCENARIO_TESTS"
    rows = ledger.read()
    assert len(rows) == 1
    assert rows[0]["kind"] == events.event_battery_scenario_tests_emitted
    assert rows[0]["run_id"] == "loom-r1"


def test_unknown_knob_raises_not_silent():
    with pytest.raises(switch_registry.UnknownSwitchError):
        switch_registry.switch_record("NO_SUCH_KNOB")
    ledger = EventLedger.__new__(EventLedger)  # never reached; guard is pre-append
    with pytest.raises(switch_registry.UnknownSwitchError):
        switch_registry.record_fire(ledger, "NO_SUCH_KNOB", run_id="loom-r1")


RETIRED = ("WORKSPACE_ENV_PROVISION", "BATTERY_ENV_PROVISION", "PROGRAM_SAVE_CREATION_RECORD",
           "PLAN_DROP_REASON_EVENTS")


@pytest.mark.parametrize("knob", RETIRED)
def test_retired_switch_is_gone(tmp_path, knob):
    root = Path(__file__).resolve().parents[1]

    assert knob not in registry_knobs(root / "env-registry.yaml")
    assert knob not in BOOL_READER_RULES
    report = switch_registry.classify_switch_fires(
        switch_registry.SWITCH_REGISTRY, tmp_path / "absent.jsonl", now=lambda: 0.0)
    assert knob not in {row.knob for row in report.rows}
    assert not [p for p in (root / "loom").rglob("*.py")
                if knob in p.read_text(encoding="utf-8")]
