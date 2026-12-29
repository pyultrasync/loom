"""uc-degenerate-honesty & uc-completion-proof — behavior-based battery scenarios.

SIMULATION scenario 5 (operator view over the programs surface). Cites the quarantine
of loom-fd3338c5: EVERY file the scenario/test reads is CONSTRUCTED in tmp state here —
no repo-absent or environment path is read (the only committed file read is each
scenario module's own source via inspect.getsource for the #294 self-scan). Verifies:
the #294 gate finds no source-grep; green against the constructed home; #295
seeded-failure drives RED under an empty home; #293 RED detail is non-empty.
"""
from __future__ import annotations

import importlib.util
import inspect
from pathlib import Path

import pytest

from loom.battery.authoring_gate import scan_scenario_source
from loom.battery.scenario import (
    ScenarioResult,
    record_red_status,
    run_scenario,
    verify_red,
)
from loom.plan.proof import AttemptRecord, CompletionProof, ProofScenarioRow, write_proof

pytestmark = pytest.mark.unit

_BATTERY_DIR = Path(__file__).resolve().parent.parent / "battery" / "loom-obs-clean"
_DEGEN = "scenario_03_uc-degenerate-honesty.py"
_PROOF = "scenario_04_uc-completion-proof.py"


def _load(filename: str):
    path = _BATTERY_DIR / filename
    spec = importlib.util.spec_from_file_location(f"obsclean_{path.stem}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write_battery(home: Path, program_id: str) -> None:
    record_red_status(
        ScenarioResult(
            program_id=program_id, scenario_id="s", theme="t", status="green"
        ),
        battery_dir=home / "batteries" / program_id,
    )


def _make_proof_home(home: Path) -> Path:
    write_proof(
        CompletionProof(
            program_id="loom",
            date="20260819",
            probe_id="probe-1",
            sha="deadbeef",
            timestamp="2026-08-19T00:00:00Z",
            outcome_ref="pass",
            attempts=[AttemptRecord(attempt=1, sha="deadbeef", outcome="green")],
            declared_use_cases=["uc-completion-proof"],
            scenario_rows=[
                ProofScenarioRow(
                    scenario_id="uc-completion-proof", status="green", detail="ok"
                )
            ],
        ),
        home / "proofs",
    )
    _write_battery(home, "loom")
    return home


@pytest.mark.parametrize("filename", [_DEGEN, _PROOF])
def test_authoring_gate_passes(filename: str) -> None:
    """#294: neither behavior scenario matches the source-grep offender shape."""
    verdict = scan_scenario_source(inspect.getsource(_load(filename)))
    assert verdict.ok, verdict.reason


def test_completion_proof_green_on_constructed_home(tmp_path: Path) -> None:
    scenario = _load(_PROOF).SCENARIO
    home = _make_proof_home(tmp_path / "real")
    assert run_scenario(scenario, checkout_path=home).status == "green"


def test_completion_proof_red_under_seeded_break(tmp_path: Path) -> None:
    """#295: verify_red routes the shipped scenario to seeded-failure; an empty home
    degrades proof+battery to sentinels -> RED with #293 non-empty detail."""
    scenario = _load(_PROOF).SCENARIO
    home = _make_proof_home(tmp_path / "real")
    broken = tmp_path / "broken"
    broken.mkdir()
    result = verify_red(scenario, checkout_path=home, seed_break=lambda _c: broken)
    assert result.status == "red"
    assert result.detail.strip()


def test_degenerate_honesty_green_on_constructed_home(tmp_path: Path) -> None:
    scenario = _load(_DEGEN).SCENARIO
    home = tmp_path / "real"
    home.mkdir()
    _write_battery(home, "full-prog")
    assert run_scenario(scenario, checkout_path=home).status == "green"


def test_degenerate_honesty_red_under_seeded_break(tmp_path: Path) -> None:
    scenario = _load(_DEGEN).SCENARIO
    home = tmp_path / "real"
    home.mkdir()
    _write_battery(home, "full-prog")
    broken = tmp_path / "broken"
    broken.mkdir()
    result = verify_red(scenario, checkout_path=home, seed_break=lambda _c: broken)
    assert result.status == "red"
    assert result.detail.strip()
