"""Typed proof-evidence contracts (proof-evidence-contracts): the
proof_refused_no_battery refusal verdict, per-scenario proof rows, and the
battery_absent marker. Hermetic model-only tests — no network/clock/git.
SIMULATION nearest matrix row: scenario 5 (wave/DAG composition — the
program-planner substrate)."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from loom.plan.proof import (
    BatteryAbsent,
    CompletionProof,
    NoBatteryEvidence,
    ProofRefusedNoBattery,
    ProofScenarioRow,
)

pytestmark = pytest.mark.unit


def test_refusal_verdict_round_trips_with_embedded_evidence():
    refusal = ProofRefusedNoBattery(
        program_id="7d539012",
        evidence=NoBatteryEvidence(
            reason="use_cases declared but no config_answers",
            missing_config=["ledger_path"],
            unbound_use_cases=["uc-1", "uc-2"],
        ),
    )
    assert refusal.verdict == "proof_refused_no_battery"
    assert ProofRefusedNoBattery.model_validate(refusal.model_dump()) == refusal


def test_scenario_row_round_trips():
    row = ProofScenarioRow(scenario_id="uc-1", status="green", detail="pnl golden matched")
    assert ProofScenarioRow.model_validate(row.model_dump()) == row


def test_battery_absent_round_trips_and_defaults():
    marker = BatteryAbsent()
    assert marker.battery_absent is True
    assert BatteryAbsent.model_validate(marker.model_dump()) == marker


def test_green_proof_with_use_cases_requires_scenario_rows():
    proof = CompletionProof(
        program_id="7d539012", date="2026-08-17", probe_id="p", sha="s",
        timestamp="t", outcome_ref="run://x",
        declared_use_cases=["uc-1"],
        scenario_rows=[ProofScenarioRow(scenario_id="uc-1", status="green", detail="ok")],
    )
    assert CompletionProof.model_validate(proof.model_dump()) == proof


def test_declared_use_cases_without_scenario_rows_is_rejected():
    with pytest.raises(ValidationError):
        CompletionProof(
            program_id="7d539012", date="2026-08-17", probe_id="p", sha="s",
            timestamp="t", outcome_ref="run://x",
            declared_use_cases=["uc-1"],
        )


def test_battery_absent_proof_validates_for_adhoc_program():
    proof = CompletionProof(
        program_id="adhoc", date="2026-08-17", probe_id="p", sha="s",
        timestamp="t", outcome_ref="run://x",
        battery_absent=BatteryAbsent(),
    )
    assert proof.battery_absent is not None
    assert CompletionProof.model_validate(proof.model_dump()) == proof


def test_battery_absent_with_declared_use_cases_is_rejected():
    with pytest.raises(ValidationError):
        CompletionProof(
            program_id="x", date="2026-08-17", probe_id="p", sha="s",
            timestamp="t", outcome_ref="run://x",
            declared_use_cases=["uc-1"],
            scenario_rows=[ProofScenarioRow(scenario_id="uc-1", status="green", detail="ok")],
            battery_absent=BatteryAbsent(),
        )


def test_legacy_proof_without_evidence_fields_still_validates():
    proof = CompletionProof(
        program_id="7d539012", date="2026-08-11", probe_id="example-e2e",
        sha="deadbeef", timestamp="2026-08-11T12:00:00Z", outcome_ref="run://loom-abc123",
    )
    assert CompletionProof.model_validate(proof.model_dump()) == proof
