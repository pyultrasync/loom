"""gate-completion-on-marked-scenario-check: the DARK completion-write gate wiring the
built marked-scenario check (loom.programs.completion_gate.evaluate_completion_gate)
into loom.plan.proof.write_proof. Switch ON holds the completion write while a marked
expected-to-fail scenario is still red; switch OFF (default) is byte-identical to prior
behavior. Hermetic: real scenario_*.py + red_status.jsonl under tmp_path, injected
EventLedger, GATE_COMPLETION_ON_MARKED_SCENARIOS toggled + reset_config; no network/run.
SIMULATION nearest matrix row: scenario 5 (program-planner substrate / completion proof).
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from loom.config import reset_config
from loom.core.events import EventLedger, event_program_completion_write_held
from loom.plan.proof import CompletionProof, proof_filename, write_proof

pytestmark = pytest.mark.unit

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
    row = {"program_id": "p", "scenario_id": "red-marked", "theme": "t", "status": status}
    with (prog_dir / "red_status.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row) + "\n")


def _proof() -> CompletionProof:
    return CompletionProof(
        program_id="p", date="2026-09-29", probe_id="probe", sha="deadbeef",
        timestamp="2026-09-29T12:00:00Z", outcome_ref="run://loom-abc",
    )


def test_switch_on_holds_write_for_red_marked_scenario(tmp_path, monkeypatch):
    """SIMULATION scenario 5: switch ON + still-red marked scenario -> NO completion
    record written and one event_program_completion_write_held names the reason."""
    battery_root = tmp_path / "battery"
    prog_dir = _prog_dir(battery_root)
    _append_status(prog_dir, "red")
    out_dir = tmp_path / "out"
    ledger = EventLedger(tmp_path / "events.jsonl")
    monkeypatch.setenv("GATE_COMPLETION_ON_MARKED_SCENARIOS", "true")
    reset_config()
    try:
        result = write_proof(_proof(), out_dir, battery_root=battery_root,
                             events_ledger=ledger)
    finally:
        reset_config()
    assert result is None
    assert not (out_dir / proof_filename(_proof())).exists()
    held = [r for r in ledger.read() if r["kind"] == event_program_completion_write_held]
    assert len(held) == 1
    assert held[0]["detail"]["outstanding"] == ["red-marked"]


def test_switch_on_writes_when_marked_scenario_green(tmp_path, monkeypatch):
    """SIMULATION scenario 5: switch ON + marked scenario green -> completion record
    written exactly as today (gate permits), no write-held event."""
    battery_root = tmp_path / "battery"
    prog_dir = _prog_dir(battery_root)
    _append_status(prog_dir, "green")
    out_dir = tmp_path / "out"
    ledger = EventLedger(tmp_path / "events.jsonl")
    monkeypatch.setenv("GATE_COMPLETION_ON_MARKED_SCENARIOS", "true")
    reset_config()
    try:
        result = write_proof(_proof(), out_dir, battery_root=battery_root,
                             events_ledger=ledger)
    finally:
        reset_config()
    assert result == out_dir / proof_filename(_proof())
    assert result.exists()
    assert not [r for r in ledger.read()
                if r["kind"] == event_program_completion_write_held]


def test_switch_off_writes_identically_no_event(tmp_path, monkeypatch):
    """SIMULATION scenario 5 (inertness regression-lock): switch OFF (default) +
    still-red marked scenario -> record written, ledger untouched (no gate, no event)."""
    battery_root = tmp_path / "battery"
    prog_dir = _prog_dir(battery_root)
    _append_status(prog_dir, "red")
    out_dir = tmp_path / "out"
    ledger = EventLedger(tmp_path / "events.jsonl")
    monkeypatch.delenv("GATE_COMPLETION_ON_MARKED_SCENARIOS", raising=False)
    reset_config()
    try:
        result = write_proof(_proof(), out_dir, battery_root=battery_root,
                             events_ledger=ledger)
    finally:
        reset_config()
    assert result == out_dir / proof_filename(_proof())
    assert result.exists()
    assert ledger.read() == []
