"""B59 P49 completion-proof artifact writer. Hermetic:
renders + writes to tmp_path, zero network/clock. SIMULATION nearest matrix row:
scenario 5 (wave/DAG composition — the program-planner substrate)."""

from __future__ import annotations

from pathlib import Path

import pytest

from loom.plan.proof import (
    AttemptRecord,
    BatteryAbsent,
    CompletionProof,
    ProofScenarioRow,
    proof_filename,
    render_proof,
    write_proof,
)

pytestmark = pytest.mark.unit


def _proof() -> CompletionProof:
    return CompletionProof(
        program_id="7d539012",
        date="2026-08-11",
        probe_id="example-e2e",
        sha="deadbeef",
        timestamp="2026-08-11T12:00:00Z",
        outcome_ref="run://loom-abc123",
        attempts=[AttemptRecord(attempt=1, sha="c0ffee", outcome="failed")],
    )


def test_filename_carries_program_and_date():
    assert proof_filename(_proof()) == "PROOF-7d539012-2026-08-11.md"


def test_write_creates_file_at_expected_path(tmp_path: Path):
    path = write_proof(_proof(), tmp_path)
    assert path == tmp_path / "PROOF-7d539012-2026-08-11.md"
    assert path.exists()


def test_content_includes_every_evidence_reference(tmp_path: Path):
    body = write_proof(_proof(), tmp_path).read_text(encoding="utf-8")
    for ref in (
        "7d539012",
        "2026-08-11",
        "example-e2e",
        "deadbeef",
        "2026-08-11T12:00:00Z",
        "run://loom-abc123",
    ):
        assert ref in body
    assert "attempt 1: c0ffee — failed" in body


def test_write_creates_missing_out_dir(tmp_path: Path):
    nested = tmp_path / "proofs"
    path = write_proof(_proof(), nested)
    assert path.exists() and path.parent == nested


def _proof_with_battery() -> CompletionProof:
    ids = ["uc-a", "uc-b", "uc-c", "uc-d"]
    return CompletionProof(
        program_id="3452da34",
        date="2026-08-20",
        probe_id="prog-probe",
        sha="beef01",
        timestamp="2026-08-20T12:00:00Z",
        outcome_ref="run://loom-xyz",
        declared_use_cases=ids,
        scenario_rows=[
            ProofScenarioRow(scenario_id=sid, status="green", detail=f"{sid} ok")
            for sid in ids
        ],
    )


def test_battery_section_lists_every_green_scenario_row():
    """SIMULATION scenario 5: 4/4-green battery rendered inline in the proof."""
    body = render_proof(_proof_with_battery())
    assert "## battery" in body
    for sid in ("uc-a", "uc-b", "uc-c", "uc-d"):
        assert f"- {sid} | green |" in body
    assert body.count("| green |") == 4


def test_battery_section_shows_absence_reason_when_battery_absent():
    """SIMULATION scenario 5: ad-hoc program renders battery_absent reason, no rows."""
    proof = CompletionProof(
        program_id="adhoc01",
        date="2026-08-20",
        probe_id="p",
        sha="cafe01",
        timestamp="2026-08-20T12:00:00Z",
        outcome_ref="run://loom-adhoc",
        battery_absent=BatteryAbsent(reason="no use_cases declared"),
    )
    body = render_proof(proof)
    assert "## battery" in body
    assert "- battery absent: no use_cases declared" in body
    assert "| green |" not in body
