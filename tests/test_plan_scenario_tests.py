"""scenario->executable-test emitter: authored scenarios become pytest-collectible
cases under the target checkout's test tree + one typed mapping event, landed dark.
Hermetic: real files + real git in tmp_path, a fake emit spy, a pytest --collect-only
subprocess. SIMULATION nearest matrix row: scenario 5 (the program-planner substrate).
"""
from __future__ import annotations

import json
import subprocess
import sys

import pytest

from loom.config import reset_config
from loom.core.events import event_battery_scenario_tests_emitted
from loom.plan.battery_author import emit_scenario_tests, run_battery_authoring
from loom.plan.contracts import ProgramBrief, UseCase

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _declared_commands_gate_off(monkeypatch):
    """BATTERY_DECLARED_COMMANDS_GATE is default-on; these scenarios declare no commands,
    so the gate is pinned off here (its on behaviour: test_battery_declared_commands.py)."""
    monkeypatch.setenv("BATTERY_DECLARED_COMMANDS_GATE", "false")
    reset_config()
    yield
    reset_config()


def _uc(i):
    return UseCase(id=f"uc-{i}", actor="operator", scenario=f"do {i}",
                   expected_outcome=f"observable {i}")


def _write_scenario(battery_dir, index, uc_id, program_id="prog"):
    battery_dir.mkdir(parents=True, exist_ok=True)
    path = battery_dir / f"scenario_{index:02d}_{uc_id}.py"
    path.write_text(
        "from loom.battery.scenario import Scenario\n"
        f"SCENARIO = Scenario(program_id={program_id!r}, scenario_id={uc_id!r}, "
        "theme='t', check=lambda path: False)\n",
        encoding="utf-8",
    )
    return path


def _git_init(path):
    subprocess.run(["git", "init", "-q", str(path)], check=True)


@pytest.mark.slow
def test_emits_one_collectible_case_per_scenario(tmp_path):
    """Criterion 1: N authored scenarios -> N pytest-collectible cases under the target
    checkout's test tree; pytest --collect-only succeeds on them. SIM 5."""
    checkout = tmp_path / "co"
    checkout.mkdir()
    _git_init(checkout)
    battery = tmp_path / "battery" / "prog"
    authored = [_write_scenario(battery, 1, "uc-1"), _write_scenario(battery, 2, "uc-2")]

    mapping = emit_scenario_tests(
        authored, program_id="prog", checkout_path=checkout, emit=lambda k, d: None,
    )

    assert len(mapping) == 2
    test_dir = checkout / "tests" / "battery"
    written = sorted(p.name for p in test_dir.glob("test_*.py"))
    assert written == ["test_scenario_01_uc_1.py", "test_scenario_02_uc_2.py"]

    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", str(test_dir)],
        capture_output=True, text=True, cwd=str(checkout), check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert proc.stdout.count("::test_") == 2


def test_emits_mapping_event_with_count(tmp_path):
    """Criterion 3: one typed event carries the scenario->test mapping + expected count
    (no-silent-seams). SIM 5."""
    checkout = tmp_path / "co"
    checkout.mkdir()
    _git_init(checkout)
    battery = tmp_path / "battery" / "prog"
    authored = [_write_scenario(battery, 1, "uc-1")]
    events = []

    emit_scenario_tests(
        authored, program_id="prog", checkout_path=checkout,
        emit=lambda k, d: events.append((k, d)),
    )

    assert len(events) == 1
    kind, detail = events[0]
    assert kind == event_battery_scenario_tests_emitted
    assert detail["count"] == 1
    assert detail["program_id"] == "prog"
    assert set(detail["mapping"]) == {"scenario_01_uc-1.py"}


def test_emitted_tests_excluded_from_diff(tmp_path):
    """INJECTION-AUDIT hard rule: emitted files are appended to the checkout's
    .git/info/exclude at write time (diff-invisible by construction). SIM 5."""
    checkout = tmp_path / "co"
    checkout.mkdir()
    _git_init(checkout)
    battery = tmp_path / "battery" / "prog"
    authored = [_write_scenario(battery, 1, "uc-1")]

    emit_scenario_tests(authored, program_id="prog", checkout_path=checkout,
                        emit=lambda k, d: None)

    status = subprocess.run(
        ["git", "status", "--porcelain", "--untracked-files=all"],
        cwd=str(checkout), capture_output=True, text=True, check=True,
    )
    assert "tests/battery/" not in status.stdout


def test_run_battery_authoring_emits_no_tests_when_knob_off(tmp_path, monkeypatch):
    """Inertness regression-lock: with BATTERY_EMIT_SCENARIO_TESTS unset (dark default),
    run_battery_authoring writes NO test tree into the checkout. SIM 5."""
    monkeypatch.delenv("BATTERY_EMIT_SCENARIO_TESTS", raising=False)
    reset_config()

    from loom.battery.scenario import ScenarioResult

    checkout = tmp_path / "co"
    checkout.mkdir()

    def _red(_path, _checkout):
        return ScenarioResult(program_id="p", scenario_id="s", theme="t",
                              status="red", detail="d")

    def _transport(prompt):
        src = ("from loom.battery.scenario import Scenario\n"
               "SCENARIO = Scenario(program_id='prog', scenario_id='uc-1', "
               "theme='t', check=lambda path: False)\n")
        return json.dumps({"use_case_id": "uc-1", "scenario_id": "uc-1",
                           "theme": "t", "module_source": src})

    brief = ProgramBrief(goal="g",
                         config_answers={"program": "prog", "checkout": str(checkout)},
                         use_cases=[_uc(1)])
    run_battery_authoring(brief, _transport, battery_root=tmp_path / "battery",
                          verify=_red)
    assert not (checkout / "tests").exists()
    reset_config()
