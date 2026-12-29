"""battery-library-round8-switch-lock: the live round-8 authoring switch set
(BATTERY_LIBRARY_TEST_BINDING + BATTERY_AUTHOR_REPORT_COMMAND_EVIDENCE +
BATTERY_DECLARED_COMMANDS_GATE + BATTERY_DECLARED_COMMAND_RUNNER, all on) authoring a declared
library brief: the prompt names only the runner route, a runner selector scenario binds, a
direct launch and a flags-only line are refused typed — and forcing any ONE switch off breaks
at least one pinned check. Test-only lock; hermetic: tmp_path checkouts, fake transport, fake
red verifier, spy emit, no network, no subprocess. SIMULATION scenario 5.
"""
from __future__ import annotations

import json

import pytest

from loom.battery.scenario import ScenarioResult
from loom.config import reset_config
from loom.core.events import (
    event_battery_author_command_evidence_requested,
    event_battery_declared_commands_recorded,
    event_battery_library_test_bound,
)
from loom.plan.battery_author import (
    _COMMAND_EVIDENCE_INSTRUCTION,
    _DECLARED_COMMANDS_INSTRUCTION,
    _DECLARED_RUNNER_INSTRUCTION,
    LIBRARY_DIRECT_LAUNCH,
    LIBRARY_NO_SELECTOR,
    BatteryStageError,
    _library_runner_target,
    author_battery,
)
from loom.plan.contracts import ProgramBrief, UseCase

pytestmark = pytest.mark.unit

_ROUND8 = ("BATTERY_LIBRARY_TEST_BINDING", "BATTERY_AUTHOR_REPORT_COMMAND_EVIDENCE",
           "BATTERY_DECLARED_COMMANDS_GATE", "BATTERY_DECLARED_COMMAND_RUNNER")
_PYPROJECT = (
    '[project]\nname = "greeter"\n[project.scripts]\ngreet = "greeter.cli:main"\n'
    '[tool.pytest.ini_options]\ntestpaths = ["tests"]\n'
)
_SELECTOR = "tests/test_lib.py::test_x"
_SCENARIO_LINE = ("SCENARIO = Scenario(program_id='prog', scenario_id='uc1', theme='t', "
                  "check=_check)\n")
_RUNNER_SRC = (
    "from loom.battery.command_runner import run_declared_command\n"
    "from loom.battery.scenario import Scenario\n"
    f"def _check(path): return run_declared_command(path, 'pytest', '{_SELECTOR}').passed\n"
    + _SCENARIO_LINE
)
_DIRECT_SRC = (
    "import subprocess\nimport sys\n"
    "from loom.battery.scenario import Scenario\n"
    f"def _check(path): return subprocess.run([sys.executable, '-m', 'pytest', '{_SELECTOR}'], "
    "cwd=path).returncode == 0\n" + _SCENARIO_LINE
)
_FLAGS_SRC = (
    "from loom.battery.command_runner import run_declared_command\n"
    "from loom.battery.scenario import Scenario\n"
    "def _check(path): return run_declared_command(path, 'pytest', '-q').passed\n"
    + _SCENARIO_LINE
)
_BRIEF_TAIL = (_COMMAND_EVIDENCE_INSTRUCTION + _DECLARED_COMMANDS_INSTRUCTION
               + _DECLARED_RUNNER_INSTRUCTION)


@pytest.fixture
def switches(monkeypatch):
    def _apply(off: str | None = None) -> None:
        for knob in _ROUND8:
            monkeypatch.setenv(knob, "false" if knob == off else "true")
        monkeypatch.setenv("BATTERY_BINDING_DROP_PHANTOM_NAME", "true")
        reset_config()
    yield _apply
    reset_config()


def _red(_path, _checkout):
    return ScenarioResult(program_id="p", scenario_id="s", theme="t", status="red",
                          detail="red")


def _author(root, src, declared, events, prompts):
    root.mkdir()
    (root / "pyproject.toml").write_text(_PYPROJECT, encoding="utf-8")

    def _transport(prompt):
        prompts.append(prompt)
        return json.dumps({"use_case_id": "uc1", "scenario_id": "uc1", "theme": "t",
                           "module_source": src, "declared_commands": declared})
    brief = ProgramBrief(goal="g", library_deliverable=True, use_cases=[UseCase(
        id="uc1", actor="operator", scenario="do 1", expected_outcome="observable 1")])
    return author_battery(brief, "prog", _transport, checkout_path=root,
                          battery_root=root / "battery", verify=_red,
                          emit=lambda k, d: events.append((k, d)))


def _refusal(root, src, declared):
    try:
        _author(root, src, declared, [], [])
    except BatteryStageError as exc:
        return getattr(exc, "reason", type(exc).__name__)
    return None


def _violations(tmp_path) -> set[str]:
    """Names of the pinned round-8 checks that do NOT hold under the current switches."""
    out: set[str] = set()
    events: list = []
    prompts: list = []
    try:
        _author(tmp_path / "bound", _RUNNER_SRC, [f"pytest {_SELECTOR}"], events, prompts)
    except BatteryStageError:
        out.add("runner_bound")
    brief, payload = prompts[0]["system_brief"], prompts[0]["user_payload"]
    if not brief.endswith(_BRIEF_TAIL):
        out.add("prompt_brief")
    if (_library_runner_target("pytest") not in payload
            or payload.count("BINDING TARGET") != 1
            or "sys.executable" in brief + payload):
        out.add("prompt_route")
    if [(d["test_program"], d["selectors"]) for k, d in events
            if k == event_battery_library_test_bound] != [("pytest", [_SELECTOR])]:
        out.add("runner_bound")
    if [d["use_case_count"] for k, d in events
            if k == event_battery_author_command_evidence_requested] != [1]:
        out.add("evidence_requested")
    if [d["declared_commands"] for k, d in events
            if k == event_battery_declared_commands_recorded] != [[f"pytest {_SELECTOR}"]]:
        out.add("declared_recorded")
    if _refusal(tmp_path / "direct", _DIRECT_SRC, [f"pytest {_SELECTOR}"]) != LIBRARY_DIRECT_LAUNCH:
        out.add("direct_refused")
    if _refusal(tmp_path / "flags", _FLAGS_SRC, ["pytest -q"]) != LIBRARY_NO_SELECTOR:
        out.add("flags_refused")
    return out


def test_round8_switch_set_pins_runner_route_and_outcomes(switches, tmp_path):
    """All four round-8 switches on: runner-only prompt route, runner selector scenario bound,
    direct launch refused LIBRARY_DIRECT_LAUNCH, flags-only line refused LIBRARY_NO_SELECTOR.
    SIMULATION scenario 5."""
    switches()
    assert _violations(tmp_path) == set()


@pytest.mark.parametrize(("off", "broken"), [
    ("BATTERY_LIBRARY_TEST_BINDING",
     {"prompt_route", "runner_bound", "direct_refused", "flags_refused"}),
    ("BATTERY_DECLARED_COMMAND_RUNNER", {"prompt_brief", "prompt_route", "direct_refused"}),
    ("BATTERY_DECLARED_COMMANDS_GATE", {"prompt_brief", "declared_recorded"}),
    ("BATTERY_AUTHOR_REPORT_COMMAND_EVIDENCE", {"prompt_brief", "evidence_requested"}),
])
def test_round8_lock_breaks_when_one_switch_off(switches, tmp_path, off, broken):
    """Any single round-8 switch forced off breaks at least one pinned check (sensitivity).
    SIMULATION scenario 5."""
    switches(off=off)
    assert broken <= _violations(tmp_path)
