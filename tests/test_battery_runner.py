"""B60 battery runner CLI — end-to-end discovery/run/ledger/exit against the fixture.

Hermetic: build_fixture_repo checkout in tmp_path, scenario
files + ledger written under an injected battery_root; no network, no real clone.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from loom.battery import __main__ as runner
from loom.battery.fixture import build_fixture_repo

_GREEN = (
    "from loom.battery.scenario import Scenario\n"
    "SCENARIO = Scenario(program_id='p', scenario_id='green-one', theme='t',\n"
    "                    check=lambda path: (path / 'ai_sema' / 'track.py').exists())\n"
)
_RED = (
    "from loom.battery.scenario import Scenario\n"
    "SCENARIO = Scenario(program_id='p', scenario_id='red-one', theme='t',\n"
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
def test_all_green_exits_zero_and_records_rows(tmp_path: Path, checkout: Path) -> None:
    battery_root = tmp_path / "battery"
    prog = _program_dir(battery_root, {"scenario_01_a.py": _GREEN})
    code = runner.main(
        ["run", "--program", "p", "--repo", str(checkout)], battery_root=battery_root
    )
    assert code == 0
    lines = (prog / "red_status.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["status"] == "green"


@pytest.mark.unit
def test_any_red_exits_nonzero_and_records_all(tmp_path: Path, checkout: Path) -> None:
    battery_root = tmp_path / "battery"
    prog = _program_dir(
        battery_root, {"scenario_01_a.py": _GREEN, "scenario_02_b.py": _RED}
    )
    code = runner.main(
        ["run", "--program", "p", "--repo", str(checkout)], battery_root=battery_root
    )
    assert code == 1
    statuses = sorted(
        json.loads(line)["status"]
        for line in (prog / "red_status.jsonl").read_text(encoding="utf-8").splitlines()
    )
    assert statuses == ["green", "red"]


@pytest.mark.unit
def test_discovery_is_sorted_by_filename(tmp_path: Path, checkout: Path) -> None:
    battery_root = tmp_path / "battery"
    _program_dir(battery_root, {"scenario_02_b.py": _RED, "scenario_01_a.py": _GREEN})
    results = runner.run_program("p", checkout, battery_root=battery_root)
    assert [r.scenario_id for r in results] == ["green-one", "red-one"]


@pytest.mark.unit
def test_red_row_persists_nonempty_detail(tmp_path: Path, checkout: Path) -> None:
    battery_root = tmp_path / "battery"
    prog = _program_dir(battery_root, {"scenario_01_r.py": _RED})
    runner.main(["run", "--program", "p", "--repo", str(checkout)],
                battery_root=battery_root)
    row = json.loads(
        (prog / "red_status.jsonl").read_text(encoding="utf-8").splitlines()[0]
    )
    assert row["status"] == "red"
    assert row["detail"].strip()
