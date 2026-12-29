"""Promised-scenario completion gate: a program is complete only when EVERY promised
scenario (all committed scenario_*.py) has a latest persisted status of green. A red
OR never-passed scenario HOLDS completion; all-green CLEARS it and attaches the typed
passing-run record. Reads the same red_status.jsonl source as the PR #422 regression
halt. Hermetic: real scenario files + red_status.jsonl under
tmp_path, injected EventLedger; no network, no run execution. SIMULATION scenario-pass-gate.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from loom.core.events import (
    EventLedger,
    event_program_scenario_pass_gate_cleared,
    event_program_scenario_pass_gate_held,
)
from loom.programs.completion_gate import evaluate_scenario_pass_gate


def _scenario_src(scenario_id: str) -> str:
    return (
        "from loom.battery.scenario import Scenario\n"
        f"SCENARIO = Scenario(program_id='p', scenario_id='{scenario_id}', theme='t',\n"
        "                    check=lambda path: True)\n"
    )


def _prog_dir(battery_root: Path, scenario_ids: list[str]) -> Path:
    prog = battery_root / "p"
    prog.mkdir(parents=True, exist_ok=True)
    for i, sid in enumerate(scenario_ids, start=1):
        (prog / f"scenario_{i:02d}_{sid}.py").write_text(_scenario_src(sid), encoding="utf-8")
    return prog


def _append_status(prog_dir: Path, scenario_id: str, status: str) -> None:
    row = {"program_id": "p", "scenario_id": scenario_id, "theme": "t", "status": status}
    with (prog_dir / "red_status.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row) + "\n")


@pytest.mark.unit
def test_failing_scenario_cannot_reach_completed(tmp_path: Path) -> None:
    """SIMULATION scenario-pass-gate: one promised scenario red -> completion HELD, the
    red scenario named in `failing`, exactly one held event, no passing-run record."""
    battery_root = tmp_path / "battery"
    prog = _prog_dir(battery_root, ["alpha", "beta"])
    _append_status(prog, "alpha", "green")
    _append_status(prog, "beta", "red")
    ledger = EventLedger(tmp_path / "events.jsonl")
    v = evaluate_scenario_pass_gate(battery_root, "p", events_ledger=ledger)
    assert v.completion_permitted is False
    assert v.failing == ["beta"]
    assert v.passing_run == []
    held = [r for r in ledger.read() if r["kind"] == event_program_scenario_pass_gate_held]
    assert len(held) == 1
    assert held[0]["detail"]["failing"] == ["beta"]


@pytest.mark.unit
def test_never_passed_scenario_is_not_passing(tmp_path: Path) -> None:
    """SIMULATION scenario-pass-gate: a promised scenario with NO result row is treated
    as never-passed -> completion HELD, the scenario named in `failing`."""
    battery_root = tmp_path / "battery"
    prog = _prog_dir(battery_root, ["alpha", "gamma"])
    _append_status(prog, "alpha", "green")
    ledger = EventLedger(tmp_path / "events.jsonl")
    v = evaluate_scenario_pass_gate(battery_root, "p", events_ledger=ledger)
    assert v.completion_permitted is False
    assert v.failing == ["gamma"]


@pytest.mark.unit
def test_all_scenarios_passing_completes_with_record(tmp_path: Path) -> None:
    """SIMULATION scenario-pass-gate: every promised scenario green -> completion
    ALLOWED, passing-run record attached (one green row per scenario + ledger ref),
    exactly one cleared event carrying the record."""
    battery_root = tmp_path / "battery"
    prog = _prog_dir(battery_root, ["alpha", "beta"])
    _append_status(prog, "alpha", "green")
    _append_status(prog, "beta", "green")
    ledger = EventLedger(tmp_path / "events.jsonl")
    v = evaluate_scenario_pass_gate(battery_root, "p", events_ledger=ledger)
    assert v.completion_permitted is True
    assert v.failing == []
    assert [(r.scenario_id, r.status) for r in v.passing_run] == [
        ("alpha", "green"), ("beta", "green")]
    assert v.ledger.endswith("red_status.jsonl")
    cleared = [r for r in ledger.read()
               if r["kind"] == event_program_scenario_pass_gate_cleared]
    assert len(cleared) == 1
    assert cleared[0]["detail"]["passing_run"] == [
        {"scenario_id": "alpha", "status": "green"},
        {"scenario_id": "beta", "status": "green"}]
    assert cleared[0]["detail"]["ledger"].endswith("red_status.jsonl")
