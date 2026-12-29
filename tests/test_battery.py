"""B60 battery harness — scenario contract, checkout seam, hermetic fixture repo.

Use-case battery foundation slice. Hermetic: no network,
no real target-repo clone; the fixture repo is built into tmp_path.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from loom.battery.fixture import build_fixture_repo
from loom.battery.scenario import (
    RED_DETAIL_MAX,
    RedDetailMissing,
    Scenario,
    ScenarioResult,
    SeededGreen,
    UnexpectedGreen,
    assert_red,
    record_red_status,
    run_scenario,
    verify_can_fail,
    verify_red,
)


@pytest.fixture
def fixture_repo(tmp_path: Path) -> Path:
    return build_fixture_repo(tmp_path / "plumtrack")


@pytest.mark.unit
def test_fixture_repo_builds_minimal_layout(fixture_repo: Path) -> None:
    assert (fixture_repo / "ai_sema" / "__init__.py").exists()
    assert (fixture_repo / "ai_sema" / "track.py").exists()
    assert (fixture_repo / "README.md").exists()


@pytest.mark.unit
def test_green_scenario_runs_through_seam(fixture_repo: Path) -> None:
    scenario = Scenario(
        program_id="7d539012",
        scenario_id="track-ledger-present",
        theme="persistence",
        check=lambda path: (path / "ai_sema" / "track.py").exists(),
    )
    result = run_scenario(scenario, checkout_path=fixture_repo)
    assert isinstance(result, ScenarioResult)
    assert result.status == "green"
    assert result.program_id == "7d539012"
    assert result.scenario_id == "track-ledger-present"
    assert result.theme == "persistence"


@pytest.mark.unit
def test_red_scenario_when_observable_absent(fixture_repo: Path) -> None:
    scenario = Scenario(
        program_id="7d539012",
        scenario_id="benchmark-absent",
        theme="track-report",
        check=lambda path: (path / "ai_sema" / "benchmark.py").exists(),
    )
    result = run_scenario(scenario, checkout_path=fixture_repo)
    assert result.status == "red"


@pytest.mark.unit
def test_result_row_rejects_unknown_status() -> None:
    with pytest.raises(ValidationError):
        ScenarioResult(program_id="p", scenario_id="s", theme="t", status="amber")


@pytest.mark.unit
def test_result_row_forbids_extra_fields() -> None:
    with pytest.raises(ValidationError):
        ScenarioResult(
            program_id="p", scenario_id="s", theme="t", status="green", extra="x"
        )


def _red_scenario() -> Scenario:
    return Scenario(
        program_id="7d539012",
        scenario_id="benchmark-absent",
        theme="track-report",
        check=lambda path: (path / "ai_sema" / "benchmark.py").exists(),
    )


@pytest.mark.unit
def test_fixture_builds_extended_surface(fixture_repo: Path) -> None:
    assert (fixture_repo / "ai_sema" / "report.py").exists()
    assert (fixture_repo / "ai_sema" / "__main__.py").exists()
    assert (fixture_repo / "track_ledger.jsonl").exists()


@pytest.mark.unit
def test_assert_red_returns_red_result(fixture_repo: Path) -> None:
    result = assert_red(_red_scenario(), checkout_path=fixture_repo)
    assert isinstance(result, ScenarioResult)
    assert result.status == "red"


@pytest.mark.unit
def test_assert_red_raises_on_unexpected_green(fixture_repo: Path) -> None:
    green = Scenario(
        program_id="7d539012",
        scenario_id="track-present",
        theme="persistence",
        check=lambda path: (path / "ai_sema" / "track.py").exists(),
    )
    with pytest.raises(UnexpectedGreen):
        assert_red(green, checkout_path=fixture_repo)


@pytest.mark.unit
def test_record_red_status_writes_durable_line(fixture_repo: Path, tmp_path: Path) -> None:
    result = assert_red(_red_scenario(), checkout_path=fixture_repo)
    battery_dir = tmp_path / "battery" / "7d539012"
    ledger = record_red_status(result, battery_dir=battery_dir)
    assert ledger == battery_dir / "red_status.jsonl"
    lines = ledger.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    import json

    row = json.loads(lines[0])
    assert row["status"] == "red"
    assert row["program_id"] == "7d539012"


@pytest.mark.unit
def test_red_result_requires_nonempty_detail() -> None:
    with pytest.raises(ValidationError):
        ScenarioResult(program_id="p", scenario_id="s", theme="t",
                       status="red", detail="")


@pytest.mark.unit
def test_red_detail_accepted_and_green_needs_none() -> None:
    red = ScenarioResult(program_id="p", scenario_id="s", theme="t",
                         status="red", detail="gate s: check returned red")
    assert red.detail
    green = ScenarioResult(program_id="p", scenario_id="s", theme="t", status="green")
    assert green.detail == ""


@pytest.mark.unit
def test_run_scenario_red_row_carries_truncated_detail(fixture_repo: Path) -> None:
    scenario = Scenario(program_id="p", scenario_id="s", theme="z" * 1000,
                        check=lambda path: (path / "nope.py").exists())
    result = run_scenario(scenario, checkout_path=fixture_repo)
    assert result.status == "red"
    assert result.detail
    assert len(result.detail) == RED_DETAIL_MAX


@pytest.mark.unit
def test_record_red_status_refuses_empty_detail_red(tmp_path: Path) -> None:
    bad = ScenarioResult.model_construct(program_id="p", scenario_id="s", theme="t",
                                        status="red", detail="")
    battery_dir = tmp_path / "battery" / "p"
    with pytest.raises(RedDetailMissing):
        record_red_status(bad, battery_dir=battery_dir)
    assert not (battery_dir / "red_status.jsonl").exists()


@pytest.mark.unit
def test_verify_can_fail_red_under_seeded_break(tmp_path: Path) -> None:
    """battery-seeded-failure-verification: a shipped scenario green-on-real but red under
    the seeded break passes seeded-failure verification and the RED row carries detail."""
    real, broken = tmp_path / "real", tmp_path / "broken"
    scenario = Scenario(program_id="p", scenario_id="s", theme="t", shipped=True,
                        check=lambda path: path == real)
    result = verify_can_fail(scenario, checkout_path=real, seed_break=lambda _c: broken)
    assert result.status == "red"
    assert result.detail  # mandatory non-empty red detail (battery-red-detail-required)


@pytest.mark.unit
def test_verify_can_fail_raises_when_scenario_stays_green(tmp_path: Path) -> None:
    """A scenario that stays GREEN under the seeded break is reported as failing
    verification (SeededGreen): its green is not evidence."""
    real, broken = tmp_path / "real", tmp_path / "broken"
    scenario = Scenario(program_id="p", scenario_id="s", theme="t", shipped=True,
                        check=lambda _path: True)
    with pytest.raises(SeededGreen):
        verify_can_fail(scenario, checkout_path=real, seed_break=lambda _c: broken)


@pytest.mark.unit
def test_verify_red_shipped_supersedes_prebuild(tmp_path: Path) -> None:
    """For a shipped (green-on-real) surface the old pre-build path (assert_red) blocks
    with UnexpectedGreen, but verify_red routes to seeded-failure and does NOT block."""
    real, broken = tmp_path / "real", tmp_path / "broken"
    scenario = Scenario(program_id="p", scenario_id="s", theme="t", shipped=True,
                        check=lambda path: path == real)
    with pytest.raises(UnexpectedGreen):
        assert_red(scenario, checkout_path=real)
    result = verify_red(scenario, checkout_path=real, seed_break=lambda _c: broken)
    assert result.status == "red"


@pytest.mark.unit
def test_verify_red_unshipped_keeps_prebuild_semantics(tmp_path: Path) -> None:
    """A not-yet-shipped scenario still routes through assert_red: red pre-build passes,
    green pre-build raises UnexpectedGreen (pre-build semantics unchanged)."""
    real, broken = tmp_path / "real", tmp_path / "broken"
    red = Scenario(program_id="p", scenario_id="s", theme="t",
                   check=lambda _path: False)
    assert verify_red(red, checkout_path=real, seed_break=lambda _c: broken).status == "red"
    green = Scenario(program_id="p", scenario_id="s", theme="t",
                     check=lambda _path: True)
    with pytest.raises(UnexpectedGreen):
        verify_red(green, checkout_path=real, seed_break=lambda _c: broken)
