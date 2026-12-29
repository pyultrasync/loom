"""Program-completion expected-fail gate: completion is HELD while a marked
red-by-design scenario is still red across the program, then ALLOWED once that
same scenario turns green (marker still present, now green = satisfied).
Hermetic: a real marked scenario_*.py + red_status.jsonl
under tmp_path, an injected EventLedger; no network, no run execution.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from loom.core.events import (
    EventLedger,
    event_program_completion_gate_cleared,
    event_program_completion_held,
)
from loom.programs.completion_gate import evaluate_completion_gate

_MARKED = (
    "from loom.battery.scenario import Scenario\n"
    "SCENARIO = Scenario(program_id='p', scenario_id='red-marked', theme='t',\n"
    "                    check=lambda path: False,\n"
    "                    expected_fail_reason='feature not built yet (B60)')\n"
)


def _prog_dir(battery_root: Path) -> Path:
    prog = battery_root / "p"
    prog.mkdir(parents=True, exist_ok=True)
    (prog / "scenario_01_marked.py").write_text(_MARKED, encoding="utf-8")
    return prog


def _append_status(prog_dir: Path, status: str) -> None:
    row = {"program_id": "p", "scenario_id": "red-marked", "theme": "t",
           "status": status}
    with (prog_dir / "red_status.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row) + "\n")


@pytest.mark.unit
def test_gate_holds_while_marked_red_then_clears_when_green(tmp_path: Path) -> None:
    """SIMULATION completion-gate: marked scenario red -> completion HELD (held
    event names it); same scenario green -> completion ALLOWED (cleared event)."""
    battery_root = tmp_path / "battery"
    prog_dir = _prog_dir(battery_root)
    ledger = EventLedger(tmp_path / "events.jsonl")

    # (1) marked scenario still red -> completion HELD, one held event.
    _append_status(prog_dir, "red")
    held = evaluate_completion_gate(battery_root, "p", events_ledger=ledger)
    assert held.completion_permitted is False
    assert held.outstanding == ["red-marked"]
    assert held.satisfied == []
    held_rows = [r for r in ledger.read()
                 if r["kind"] == event_program_completion_held]
    assert len(held_rows) == 1
    assert held_rows[0]["detail"]["outstanding"] == ["red-marked"]
    assert held_rows[0]["detail"]["reasons"]["red-marked"] == "feature not built yet (B60)"

    # (2) same scenario now green -> completion ALLOWED, one cleared event.
    _append_status(prog_dir, "green")
    cleared = evaluate_completion_gate(battery_root, "p", events_ledger=ledger)
    assert cleared.completion_permitted is True
    assert cleared.outstanding == []
    assert cleared.satisfied == ["red-marked"]
    cleared_rows = [r for r in ledger.read()
                    if r["kind"] == event_program_completion_gate_cleared]
    assert len(cleared_rows) == 1
    assert cleared_rows[0]["detail"]["satisfied"] == ["red-marked"]


@pytest.mark.unit
def test_no_marked_scenarios_permits_with_cleared_event(tmp_path: Path) -> None:
    """SIMULATION completion-gate: a program with no marker-carrying scenario is
    permitted and still emits one (loud) cleared event — never a silent pass."""
    battery_root = tmp_path / "battery"
    prog = battery_root / "p"
    prog.mkdir(parents=True)
    (prog / "scenario_01_plain.py").write_text(
        "from loom.battery.scenario import Scenario\n"
        "SCENARIO = Scenario(program_id='p', scenario_id='plain', theme='t',\n"
        "                    check=lambda path: True)\n",
        encoding="utf-8",
    )
    ledger = EventLedger(tmp_path / "events.jsonl")
    v = evaluate_completion_gate(battery_root, "p", events_ledger=ledger)
    assert v.completion_permitted is True
    assert v.outstanding == [] and v.satisfied == []
    assert [r for r in ledger.read()
            if r["kind"] == event_program_completion_gate_cleared]
