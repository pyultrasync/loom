"""wire-switch-fire-recording: the dark-switch fire recorder now has a live call site
(loom.programs.regression_gate) and the dormant-decision surfacing reports a DISTINCT
'no recording point' status for un-instrumented switches. Hermetic: spy ledger, AST
scan over a synthetic tree + the live loom package, no network. SIMULATION
observability lens (B48 no-silent-seams)."""
from __future__ import annotations

import pytest

from loom import switch_registry
from loom.battery.scenario import ScenarioResult
from loom.core.events import event_program_scenario_regression_halt
from loom.programs.regression_gate import regressed_after_success

pytestmark = pytest.mark.unit


class _SpyLedger:
    def __init__(self):
        self.events: list[dict] = []

    def append(self, *, kind, run_id, plan_slug=None, detail=None):
        rec = {"kind": kind, "run_id": run_id, "plan_slug": plan_slug,
               "detail": detail or {}}
        self.events.append(rec)
        return rec


def _result(sid, status):
    return ScenarioResult(program_id="p", scenario_id=sid, theme="t", status=status,
                          detail=f"{sid}: red" if status == "red" else "")


def _fires(spy):
    return [e for e in spy.events
            if e["kind"] == event_program_scenario_regression_halt]


def test_behaviour_exercise_records_exactly_one_fire():
    """Switch behaviour path (a real regression) exercises the fire seam -> exactly
    one record_fire event of the declared kind, tagged with switch_knob."""
    spy = _SpyLedger()
    regressed_after_success(
        "prog", "iss-1", checkout_path="x", battery_root="unused",
        run_all=lambda *a, **k: [_result("s1", "red")],
        read_baseline=lambda root, pid: {"s1"}, ledger=spy,
    )
    fires = _fires(spy)
    assert len(fires) == 1
    assert fires[0]["detail"]["switch_knob"] == "PROGRAM_SCENARIO_REGRESSION_HALT"


def test_no_fire_when_behaviour_does_not_fire():
    """The recorder sits on the fire (regressed) branch, not on every call: a clean
    re-run records ZERO fires for the switch."""
    spy = _SpyLedger()
    regressed_after_success(
        "prog", "iss-1", checkout_path="x", battery_root="unused",
        run_all=lambda *a, **k: [_result("s1", "green")],
        read_baseline=lambda root, pid: {"s1"}, ledger=spy,
    )
    assert _fires(spy) == []


def test_surface_reports_distinct_no_recording_point_status():
    """An un-instrumented switch reads the DISTINCT 'no recording point' status; the
    wired switch reads 'instrumented' from its live call site."""
    status = switch_registry.surface_dormant_decisions()
    assert (status["PROGRAM_SCENARIO_REGRESSION_HALT"]
            == switch_registry.STATUS_INSTRUMENTED)
    for knob in ("MERGE_GATE_DETERMINISTIC", "PLANNING_DETERMINISTIC_FINAL_REPAIR",
                 "BATTERY_EMIT_SCENARIO_TESTS"):
        assert status[knob] == switch_registry.STATUS_NO_RECORDING_POINT


def test_instrumented_derives_from_call_site_not_zero_fires(tmp_path):
    """Deterministic signal: instrumentation is derived from an actual record_fire
    call site (AST), so an un-instrumented switch is distinguishable from a
    genuinely-never-fired one even when both have zero events."""
    src = tmp_path / "pkg"
    src.mkdir()
    (src / "wired.py").write_text(
        "from loom import switch_registry\n"
        "def go(ledger):\n"
        "    switch_registry.record_fire(ledger, 'MERGE_GATE_DETERMINISTIC', run_id='r')\n",
        encoding="utf-8",
    )
    assert switch_registry._instrumented_knobs(root=src) == frozenset({"MERGE_GATE_DETERMINISTIC"})
