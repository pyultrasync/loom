"""Switch fire-evidence report (switch-fire-evidence-report): SIMULATION
observability lens. Every registered switch gets ONE typed row
(fired / within_soak / dormant / no_recording_point) classified from the event
ledger by exact kind+knob equality; an empty registry is an explicit
inapplicable outcome and a missing/unreadable ledger is a typed status with a
reason, never a silent pass (B48 no-silent-seams). The CLI twin is read-only.

Hermetic: real EventLedger in tmp_path, injected clock, injected instrumented
set; no network, no Plane.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import UTC, datetime

import pytest

import loom.plan.__main__ as plan_main
from loom import switch_registry
from loom.core import events
from loom.core.events import EventLedger

pytestmark = pytest.mark.unit

FIRED_KNOB = "FIRED_KNOB"
SOAK_KNOB = "SOAK_KNOB"
DORMANT_KNOB = "DORMANT_KNOB"
NORP_KNOB = "NORP_KNOB"

INSTRUMENTED = frozenset({FIRED_KNOB, SOAK_KNOB, DORMANT_KNOB})

NOW_2026_10_13 = datetime(2026, 10, 13, tzinfo=UTC).timestamp()
NOW_2026_11_15 = datetime(2026, 11, 15, tzinfo=UTC).timestamp()


@dataclass(frozen=True)
class _SoakRecord(switch_registry.SwitchRecord):
    """Fixture record carrying an optional soak window; the production
    SwitchRecord has no such field (read via getattr => no declared window)."""

    soak_days: int | None = None


@pytest.fixture
def registry() -> dict[str, switch_registry.SwitchRecord]:
    return {
        FIRED_KNOB: _SoakRecord(
            FIRED_KNOB, "2026-09-01", events.event_program_scenario_regression_halt
        ),
        SOAK_KNOB: _SoakRecord(
            SOAK_KNOB, "2026-10-01", events.event_battery_scenario_tests_emitted,
            soak_days=30,
        ),
        DORMANT_KNOB: switch_registry.SwitchRecord(
            DORMANT_KNOB, "2026-09-01", events.event_merge_policy_tier_resolved
        ),
        NORP_KNOB: switch_registry.SwitchRecord(
            NORP_KNOB, "2026-09-01", events.event_merge_policy_tier_resolved
        ),
    }


@pytest.fixture
def ledger_path(tmp_path):
    path = tmp_path / "events.jsonl"
    ledger = EventLedger(path, now=lambda: 1.0)
    ledger.append(
        kind=events.event_program_scenario_regression_halt, run_id="r", plan_slug="p",
        detail={"switch_knob": FIRED_KNOB},
    )
    ledger.append(kind="some_unrelated_kind", run_id="r", plan_slug="p", detail={})
    # Same kind as DORMANT_KNOB's fire_event but NO switch_knob: must not count.
    ledger.append(
        kind=events.event_merge_policy_tier_resolved, run_id="r", plan_slug="p",
        detail={},
    )
    return path


def test_one_row_per_switch_with_expected_class(registry, ledger_path):
    report = switch_registry.classify_switch_fires(
        registry, ledger_path, now=lambda: NOW_2026_10_13, instrumented=INSTRUMENTED
    )
    assert report.outcome == switch_registry.OUTCOME_REPORT
    assert report.ledger_status == switch_registry.LEDGER_READ
    assert [(r.knob, r.fire_class) for r in report.rows] == [
        (FIRED_KNOB, switch_registry.CLASS_FIRED),
        (SOAK_KNOB, switch_registry.CLASS_WITHIN_SOAK),
        (DORMANT_KNOB, switch_registry.CLASS_DORMANT),
        (NORP_KNOB, switch_registry.CLASS_NO_RECORDING_POINT),
    ]
    assert report.rows[0].fire_count == 1
    assert report.unmatched_events == 2


def test_soak_window_expiry_reclassifies_dormant(registry, ledger_path):
    report = switch_registry.classify_switch_fires(
        registry, ledger_path, now=lambda: NOW_2026_11_15, instrumented=INSTRUMENTED
    )
    by_knob = {r.knob: r.fire_class for r in report.rows}
    assert by_knob[SOAK_KNOB] == switch_registry.CLASS_DORMANT


def test_empty_registry_is_inapplicable(ledger_path):
    report = switch_registry.classify_switch_fires(
        {}, ledger_path, now=lambda: NOW_2026_10_13, instrumented=INSTRUMENTED
    )
    assert report.outcome == switch_registry.OUTCOME_INAPPLICABLE
    assert report.rows == ()
    assert report.reason


def test_missing_ledger_is_typed(registry, tmp_path):
    path = tmp_path / "absent.jsonl"
    report = switch_registry.classify_switch_fires(
        registry, path, now=lambda: NOW_2026_10_13, instrumented=INSTRUMENTED
    )
    assert report.ledger_status == switch_registry.LEDGER_MISSING
    assert report.reason
    assert not path.exists()


def test_unreadable_ledger_is_typed(registry, tmp_path):
    path = tmp_path / "events.jsonl"
    path.write_text("not json\n", encoding="utf-8")
    report = switch_registry.classify_switch_fires(
        registry, path, now=lambda: NOW_2026_10_13, instrumented=INSTRUMENTED
    )
    assert report.ledger_status == switch_registry.LEDGER_UNREADABLE
    assert report.reason


def test_cli_switch_report_is_read_only(tmp_path, capsys):
    path = tmp_path / "events.jsonl"
    EventLedger(path, now=lambda: 1.0).append(
        kind="some_unrelated_kind", run_id="r", plan_slug="p", detail={}
    )
    before_bytes = path.read_bytes()
    before_listing = sorted(os.listdir(tmp_path))

    rc = plan_main.main(["switch-report", "--ledger", str(path)])

    assert rc == 0
    out = capsys.readouterr().out
    assert "outcome: report" in out
    for knob in switch_registry.SWITCH_REGISTRY:
        assert knob in out
    assert path.read_bytes() == before_bytes
    assert sorted(os.listdir(tmp_path)) == before_listing
