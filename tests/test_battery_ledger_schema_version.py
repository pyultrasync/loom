"""battery-ledger-schema-version: red_status.jsonl rows carry a detectable schema_version.

Ledger schema stamping, for future-migration detection.
Hermetic: no network, tmp_path ledger only.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from loom.battery.scenario import (
    LEDGER_SCHEMA_VERSION,
    ScenarioResult,
    record_red_status,
)


def _red() -> ScenarioResult:
    return ScenarioResult(program_id="p", scenario_id="s", theme="t",
                          status="red", detail="s: check returned red")


@pytest.mark.unit
def test_new_row_carries_schema_version(tmp_path: Path) -> None:
    ledger = record_red_status(_red(), battery_dir=tmp_path / "p")
    row = json.loads(ledger.read_text(encoding="utf-8").splitlines()[0])
    assert row["schema_version"] == LEDGER_SCHEMA_VERSION


@pytest.mark.unit
def test_read_tolerates_legacy_row_without_schema_version() -> None:
    legacy = json.dumps({"program_id": "p", "scenario_id": "s", "theme": "t",
                         "status": "green", "detail": ""}, sort_keys=True)
    result = ScenarioResult.model_validate_json(legacy)
    assert result.status == "green"


@pytest.mark.unit
def test_round_trip_schema_version_is_metadata(tmp_path: Path) -> None:
    original = _red()
    ledger = record_red_status(original, battery_dir=tmp_path / "p")
    line = ledger.read_text(encoding="utf-8").splitlines()[0]
    assert "schema_version" in json.loads(line)
    reconstructed = ScenarioResult.model_validate_json(line)
    assert reconstructed == original
    assert not hasattr(reconstructed, "schema_version")


@pytest.mark.unit
def test_unknown_key_still_fails_loud() -> None:
    bad = json.dumps({"program_id": "p", "scenario_id": "s", "theme": "t",
                      "status": "green", "detail": "", "bogus": 1})
    with pytest.raises(ValidationError):
        ScenarioResult.model_validate_json(bad)
