from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from loom.battery.scenario import ScenarioResult
from loom.rerun_bindings import _LEGACY_ROW_DETAIL, prior_battery_binding
from loom.rerun_watchdog import battery_regressions

_FIXTURE_LINE = (
    Path(__file__).parent / "fixtures" / "legacy_red_status_row.jsonl"
).read_text(encoding="utf-8").strip()
_EXPECTED_LINE = '{"program_id": "loom", "scenario_id": "uc-program-glance", "status": "red", "theme": "operator-visibility"}'


@pytest.mark.unit
def test_legacy_fixture_is_a_genuine_pre293_crasher():
    """SIMULATION E14: fixture must be a real pre-#293 row that fails
    current validation, proving tolerance is necessary."""
    assert _FIXTURE_LINE == _EXPECTED_LINE
    with pytest.raises(ValidationError):
        ScenarioResult.model_validate_json(_FIXTURE_LINE)


@pytest.mark.unit
def test_mixed_ledger_deserializes_without_validationerror(tmp_path):
    """SIMULATION E14: a ledger mixing a legacy red row and a valid
    post-#293 green row must deserialize without raising."""
    battery_root = tmp_path
    ledger_dir = battery_root / "loom"
    ledger_dir.mkdir(parents=True)
    valid_green = ScenarioResult(
        program_id="loom",
        scenario_id="uc-cli-twin",
        theme="cli-parity",
        status="green",
        detail="",
    ).model_dump_json()
    (ledger_dir / "red_status.jsonl").write_text(
        _FIXTURE_LINE + "\n" + valid_green + "\n", encoding="utf-8"
    )
    results = prior_battery_binding("loom", battery_root)()
    assert isinstance(results, list)
    glance = next((r for r in results if r.scenario_id == "uc-program-glance"), None)
    assert glance is not None
    assert glance.status == "red"
    assert glance.detail == _LEGACY_ROW_DETAIL


@pytest.mark.unit
def test_purely_legacy_ledger_yields_valid_results(tmp_path):
    """SIMULATION E14: a ledger of two legacy red rows (no detail key)
    must deserialize to 2 valid ScenarioResult items without crashing."""
    battery_root = tmp_path
    ledger_dir = battery_root / "loom"
    ledger_dir.mkdir(parents=True)
    second_line = '{"program_id": "loom", "scenario_id": "uc-other", "status": "red", "theme": "operator-visibility"}'
    (ledger_dir / "red_status.jsonl").write_text(
        _FIXTURE_LINE + "\n" + second_line + "\n", encoding="utf-8"
    )
    results = prior_battery_binding("loom", battery_root)()
    assert len(results) == 2
    assert all(r.status == "red" for r in results)


@pytest.mark.unit
def test_regression_diff_consumes_coerced_legacy_row(tmp_path):
    """SIMULATION E14: battery_regressions must consume the coerced legacy
    row using only scenario_id+status; red->green and stayed-red are both non-regressions."""
    battery_root = tmp_path
    ledger_dir = battery_root / "loom"
    ledger_dir.mkdir(parents=True)
    (ledger_dir / "red_status.jsonl").write_text(
        _FIXTURE_LINE + "\n", encoding="utf-8"
    )
    prior = prior_battery_binding("loom", battery_root)()

    assert battery_regressions(
        prior,
        [ScenarioResult(
            program_id="loom",
            scenario_id="uc-program-glance",
            theme="operator-visibility",
            status="green",
            detail="",
        )],
    ) == []

    assert battery_regressions(
        prior,
        [ScenarioResult(
            program_id="loom",
            scenario_id="uc-program-glance",
            theme="operator-visibility",
            status="red",
            detail=_LEGACY_ROW_DETAIL,
        )],
    ) == []
