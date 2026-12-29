"""Sanctioned expected-failure marker: the per-run battery gate excludes marked
red-by-design scenarios (typed event), unmarked reds still quarantine
(use-case battery, red-by-design honesty). Hermetic: fixture
checkout in tmp_path, scenario files + ledgers under injected roots; no network.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from loom.battery import __main__ as runner
from loom.battery.fixture import build_fixture_repo
from loom.core.events import EventLedger, event_battery_expected_fail_excluded

_GREEN = (
    "from loom.battery.scenario import Scenario\n"
    "SCENARIO = Scenario(program_id='p', scenario_id='green-one', theme='t',\n"
    "                    check=lambda path: (path / 'ai_sema' / 'track.py').exists())\n"
)
_MARKED_RED = (
    "from loom.battery.scenario import Scenario\n"
    "SCENARIO = Scenario(program_id='p', scenario_id='red-marked', theme='t',\n"
    "                    check=lambda path: (path / 'ai_sema' / 'nope.py').exists(),\n"
    "                    expected_fail_reason='feature not built yet (B60)')\n"
)
_UNMARKED_RED = (
    "from loom.battery.scenario import Scenario\n"
    "SCENARIO = Scenario(program_id='p', scenario_id='red-plain', theme='t',\n"
    "                    check=lambda path: (path / 'ai_sema' / 'nope.py').exists())\n"
)


def _program_dir(battery_root: Path, files: dict[str, str]) -> Path:
    prog = battery_root / "p"
    prog.mkdir(parents=True, exist_ok=True)
    for name, src in files.items():
        (prog / name).write_text(src, encoding="utf-8")
    return prog


@pytest.fixture(autouse=True)
def _no_settings_file(monkeypatch: pytest.MonkeyPatch) -> None:
    """B60: runner.main() now loads .env; keep these tests hermetic (no repo .env)."""
    monkeypatch.setattr(runner, "load_env", lambda: None)


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    return build_fixture_repo(tmp_path / "plumtrack")


@pytest.mark.unit
def test_marked_red_excluded_gate_passes_and_emits_event(tmp_path: Path, checkout: Path) -> None:
    """B60: a run green except its marked expected-fail scenario PASSES the per-run
    gate (exit 0) and emits one exclusion event naming the scenario_id + reason."""
    battery_root = tmp_path / "battery"
    _program_dir(battery_root, {"scenario_01_a.py": _GREEN, "scenario_02_b.py": _MARKED_RED})
    ledger = EventLedger(tmp_path / "events.jsonl")
    code = runner.main(
        ["run", "--program", "p", "--repo", str(checkout)],
        battery_root=battery_root, events_ledger=ledger,
    )
    assert code == 0
    rows = [r for r in ledger.read() if r["kind"] == event_battery_expected_fail_excluded]
    assert len(rows) == 1
    assert rows[0]["detail"]["scenario_id"] == "red-marked"
    assert rows[0]["detail"]["reason"] == "feature not built yet (B60)"


@pytest.mark.unit
def test_unmarked_red_still_quarantines_no_event(tmp_path: Path, checkout: Path) -> None:
    """B60: an UNMARKED red still fails the gate (exit 1) and emits no exclusion
    event — genuinely unexpected failures are never suppressed."""
    battery_root = tmp_path / "battery"
    _program_dir(battery_root, {"scenario_01_a.py": _GREEN, "scenario_02_b.py": _UNMARKED_RED})
    ledger = EventLedger(tmp_path / "events.jsonl")
    code = runner.main(
        ["run", "--program", "p", "--repo", str(checkout)],
        battery_root=battery_root, events_ledger=ledger,
    )
    assert code == 1
    assert [r for r in ledger.read() if r["kind"] == event_battery_expected_fail_excluded] == []


@pytest.mark.unit
def test_marker_is_opt_in_default_empty() -> None:
    """B60: the marker is opt-in — an ordinary Scenario has empty expected_fail_reason."""
    from loom.battery.scenario import Scenario

    s = Scenario(program_id="p", scenario_id="s", theme="t", check=lambda _p: True)
    assert s.expected_fail_reason == ""
