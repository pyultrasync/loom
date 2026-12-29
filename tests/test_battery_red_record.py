"""P42 durable RED record — hermetic shape + loud-block coverage.

No network, no real clone: scenario files written under an injected battery dir, the
git-SHA seam faked, checks are pure path predicates.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from loom.battery.red_record import (
    RedRecordEntry,
    build_red_record,
    resolve_sha,
    write_red_record,
)
from loom.battery.scenario import UnexpectedGreen

_RED = (
    "from loom.battery.scenario import Scenario\n"
    "SCENARIO = Scenario(program_id='7d539012', scenario_id='{sid}', theme='{th}',\n"
    "                    check=lambda path: (path / 'nope.py').exists())\n"
)
_GREEN = (
    "from loom.battery.scenario import Scenario\n"
    "SCENARIO = Scenario(program_id='7d539012', scenario_id='green', theme='g',\n"
    "                    check=lambda path: True)\n"
)
_SHA = "0123456789abcdef0123456789abcdef01234567"


def _fake_run(cmd, **kwargs):
    class _P:
        stdout = _SHA + "\n"
    return _P()


def _battery_dir(tmp_path: Path, files: dict[str, str]) -> Path:
    d = tmp_path / "battery" / "7d539012"
    d.mkdir(parents=True, exist_ok=True)
    for name, src in files.items():
        (d / name).write_text(src, encoding="utf-8")
    return d


@pytest.mark.unit
def test_build_records_all_red_with_sha_and_evidence(tmp_path: Path) -> None:
    d = _battery_dir(tmp_path, {
        "scenario_01_a.py": _RED.format(sid="a", th="theme-a"),
        "scenario_02_b.py": _RED.format(sid="b", th="theme-b"),
    })
    record = build_red_record("7d539012", d, tmp_path / "checkout", run=_fake_run)
    assert record.sha == _SHA
    assert [e.scenario_file for e in record.entries] == [
        "scenario_01_a.py", "scenario_02_b.py"
    ]
    assert all(e.sha == _SHA for e in record.entries)
    assert all(e.red_evidence for e in record.entries)


@pytest.mark.unit
def test_write_record_shape_roundtrips(tmp_path: Path) -> None:
    d = _battery_dir(tmp_path, {"scenario_01_a.py": _RED.format(sid="a", th="t")})
    record = build_red_record("7d539012", d, tmp_path / "checkout", run=_fake_run)
    path = write_red_record(record, d)
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["sha"] == _SHA
    assert len(data["entries"]) == 1
    assert set(data["entries"][0]) == {
        "scenario_file", "scenario_id", "theme", "sha", "red_evidence"
    }


@pytest.mark.unit
def test_green_scenario_raises_and_writes_nothing(tmp_path: Path) -> None:
    d = _battery_dir(tmp_path, {
        "scenario_01_a.py": _RED.format(sid="a", th="t"),
        "scenario_02_green.py": _GREEN,
    })
    with pytest.raises(UnexpectedGreen):
        build_red_record("7d539012", d, tmp_path / "checkout", run=_fake_run)
    assert not (d / "red_record.json").exists()


@pytest.mark.unit
def test_resolve_sha_uses_git_rev_parse(tmp_path: Path) -> None:
    seen = {}

    def _capture(cmd, **kwargs):
        seen["cmd"] = cmd
        class _P:
            stdout = _SHA + "\n"
        return _P()

    assert resolve_sha(tmp_path / "co", run=_capture) == _SHA
    assert seen["cmd"] == ["git", "-C", str(tmp_path / "co"), "rev-parse", "HEAD"]


@pytest.mark.unit
def test_entry_allows_empty_evidence() -> None:
    entry = RedRecordEntry(
        scenario_file="s.py", scenario_id="x", theme="t", sha=_SHA, red_evidence=""
    )
    assert entry.red_evidence == ""
