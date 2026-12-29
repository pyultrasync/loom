"""library-test-runner-route-only: with BATTERY_LIBRARY_TEST_BINDING and
BATTERY_DECLARED_COMMAND_RUNNER both on, a library battery scenario runs its test program ONLY
through loom's run_declared_command; any subprocess-family launch (including a direct
interpreter launch) is refused typed with LIBRARY_DIRECT_LAUNCH, and every single-switch
prompt stays byte-identical. Hermetic: tmp_path checkouts, fake transport, fake red verifier,
spy emit, no network. SIMULATION scenario 5 (the program-planner substrate).
"""
from __future__ import annotations

import hashlib
import json

import pytest

from loom.battery.scenario import ScenarioResult
from loom.config import reset_config
from loom.core.events import (
    event_battery_library_binding_refused,
    event_battery_library_test_bound,
)
from loom.plan import battery_author
from loom.plan.battery_author import (
    LIBRARY_DIRECT_LAUNCH,
    LIBRARY_FOREIGN_PROGRAM,
    LIBRARY_NO_SELECTOR,
    LIBRARY_NO_TEST_PROGRAM,
    LIBRARY_SHELL_LAUNCH,
    LIBRARY_UNREADABLE_LAUNCH,
    LibraryBindingError,
    _author_prompt,
    author_battery,
)
from loom.plan.contracts import ProgramBrief, UseCase

pytestmark = pytest.mark.unit

_GREETER_PYPROJECT = (
    '[project]\nname = "greeter"\n[project.scripts]\ngreet = "greeter.cli:main"\n'
    '[tool.pytest.ini_options]\ntestpaths = ["tests"]\n'
)
_ENTRY = frozenset({"greet"})
_SCENARIO_LINE = ("SCENARIO = Scenario(program_id='prog', scenario_id='uc1', theme='t', "
                  "check=_check)\n")
_RUNNER_SRC = (
    "from loom.battery.command_runner import run_declared_command\n"
    "from loom.battery.scenario import Scenario\n"
    "def _check(path): return run_declared_command(path, 'pytest', "
    "'tests/test_lib.py::test_x').passed\n" + _SCENARIO_LINE
)
_DIRECT_SRC = (
    "import subprocess\nimport sys\n"
    "from loom.battery.scenario import Scenario\n"
    "def _check(path): return subprocess.run([sys.executable, '-m', 'pytest', "
    "'tests/test_lib.py::test_x'], cwd=path).returncode == 0\n" + _SCENARIO_LINE
)


@pytest.fixture
def knobs(monkeypatch):
    yield lambda **kw: _set(monkeypatch, **kw)
    reset_config()


def _set(monkeypatch, *, library, runner):
    for knob in ("BATTERY_AUTHOR_REPORT_COMMAND_EVIDENCE", "BATTERY_DECLARED_COMMANDS_GATE",
                 "BATTERY_BINDING_DROP_PHANTOM_NAME"):
        monkeypatch.setenv(knob, "false")
    monkeypatch.setenv("BATTERY_LIBRARY_TEST_BINDING", "true" if library else "false")
    monkeypatch.setenv("BATTERY_DECLARED_COMMAND_RUNNER", "true" if runner else "false")
    reset_config()


def _hash(prompt):
    return hashlib.sha256(
        (prompt["system_brief"] + "\x00" + prompt["user_payload"]).encode()).hexdigest()


def _uc():
    return UseCase(id="uc1", actor="operator", scenario="do 1",
                   expected_outcome="observable 1")


def _red(_path, _checkout):
    return ScenarioResult(program_id="p", scenario_id="s", theme="t", status="red",
                          detail="red")


def _run(tmp_path, src, events):
    (tmp_path / "pyproject.toml").write_text(_GREETER_PYPROJECT, encoding="utf-8")

    def _transport(_prompt):
        return json.dumps({"use_case_id": "uc1", "scenario_id": "uc1", "theme": "t",
                           "module_source": src,
                           "declared_commands": ["pytest tests/test_lib.py::test_x"]})
    brief = ProgramBrief(goal="g", library_deliverable=True, use_cases=[_uc()])
    return author_battery(brief, "prog", _transport, checkout_path=tmp_path,
                          battery_root=tmp_path / "battery", verify=_red,
                          emit=lambda k, d: events.append((k, d)))


def _kinds(events, kind):
    return [d for k, d in events if k == kind]


def test_both_on_prompt_names_runner_route_only(knobs):
    """Both switches on: the BINDING TARGET names run_declared_command as the only route and
    never mentions sys.executable. SIMULATION scenario 5."""
    knobs(library=True, runner=True)
    p = _author_prompt(_uc(), program_id="prog", entrypoints=_ENTRY, test_program="pytest")
    assert "run_declared_command(path, 'pytest'" in p["user_payload"]
    assert "sys.executable" not in p["system_brief"] + p["user_payload"]


def test_both_on_runner_scenario_accepted(knobs, tmp_path):
    """Both switches on: a scenario running pytest through run_declared_command binds.
    SIMULATION scenario 5."""
    knobs(library=True, runner=True)
    events: list = []
    assert len(_run(tmp_path, _RUNNER_SRC, events)) == 1
    assert _kinds(events, event_battery_library_test_bound)
    assert not _kinds(events, event_battery_library_binding_refused)


def test_both_on_direct_interpreter_launch_refused(knobs, tmp_path):
    """Both switches on: a direct `sys.executable -m pytest` launch is refused typed with
    LIBRARY_DIRECT_LAUNCH on the existing refused event. SIMULATION scenario 5."""
    knobs(library=True, runner=True)
    events: list = []
    with pytest.raises(LibraryBindingError) as exc:
        _run(tmp_path, _DIRECT_SRC, events)
    assert exc.value.reason == LIBRARY_DIRECT_LAUNCH
    assert any(d["reason"] == LIBRARY_DIRECT_LAUNCH
               for d in _kinds(events, event_battery_library_binding_refused))
    assert LIBRARY_DIRECT_LAUNCH not in {LIBRARY_NO_TEST_PROGRAM, LIBRARY_FOREIGN_PROGRAM,
                                         LIBRARY_NO_SELECTOR, LIBRARY_SHELL_LAUNCH,
                                         LIBRARY_UNREADABLE_LAUNCH}


@pytest.mark.parametrize(("library", "runner", "test_program", "expected_hash"), [
    (True, False, "pytest", "4167845d48ae8a4e958a2d6ce80d55ef4ddf88e2ec3a31f03dd9bc02b2885753"),
    (False, True, None, "65362d314252abb6af907877e952bdba8c13381c92e4b9c26b81ce4b8b3f3cad"),
    (False, False, None, "35c0d1837373c06aff29e2a6f505ef0f53f2cfc546119faa74941334fcfe0a4b"),
])
def test_single_switch_prompt_byte_identical(knobs, library, runner, test_program,
                                             expected_hash):
    """Any single-switch or both-off state renders the prompt pinned at HEAD 3b7e3ae.
    SIMULATION scenario 5."""
    knobs(library=library, runner=runner)
    assert _hash(_author_prompt(_uc(), program_id="prog", entrypoints=_ENTRY,
                                test_program=test_program)) == expected_hash


def test_library_only_direct_launch_still_accepted(knobs, tmp_path):
    """Library on, runner off: a direct interpreter launch still binds (today's behaviour).
    SIMULATION scenario 5."""
    knobs(library=True, runner=False)
    events: list = []
    assert len(_run(tmp_path, _DIRECT_SRC, events)) == 1
    assert _kinds(events, event_battery_library_test_bound)
    assert not _kinds(events, event_battery_library_binding_refused)


@pytest.mark.parametrize("runner", [True, False])
def test_library_off_gate_unreached(knobs, monkeypatch, tmp_path, runner):
    """Library switch off: the library gate is never reached and no library event fires,
    whatever the runner switch. SIMULATION scenario 5."""
    knobs(library=False, runner=runner)

    def _boom(*_a, **_k):
        raise AssertionError("library gate reached with the library switch off")
    monkeypatch.setattr(battery_author, "_library_gate", _boom)
    events: list = []
    assert len(_run(tmp_path, _RUNNER_SRC, events)) == 1
    assert not [k for k, _ in events if k.startswith("battery_library_")]
