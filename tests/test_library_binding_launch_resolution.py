"""library-test-binding-unreadable-launch-refusal: behind BATTERY_LIBRARY_TEST_BINDING, the
library gate resolves a scenario's launch program from literal argv, a module-level constant,
or a simple same-scope variable (the captured round 2 shape, battery/eval-todo-store-r2:
`[sys.executable, "-m", _ENTRYPOINT, *args]` with `_ENTRYPOINT` a module constant), refuses a
resolved foreign program, refuses a shell-string launch and an unresolvable launch each with its
own typed reason, and leaves the switch-off path untouched. Hermetic: tmp_path checkouts, spy
transport + spy emit, fake red verifier, no network. SIMULATION scenario 5 (the
program-planner substrate).
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from loom.battery.scenario import ScenarioResult
from loom.config import reset_config
from loom.core.events import (
    event_battery_library_binding_refused,
    event_battery_library_test_bound,
)
from loom.plan import battery_author
from loom.plan.battery_author import (
    LIBRARY_FOREIGN_PROGRAM,
    LIBRARY_NO_SELECTOR,
    LIBRARY_NO_TEST_PROGRAM,
    LIBRARY_SHELL_LAUNCH,
    LIBRARY_UNREADABLE_LAUNCH,
    LibraryBindingError,
    _resolve_launches,
    author_battery,
)
from loom.plan.contracts import ProgramBrief, UseCase

pytestmark = pytest.mark.unit

_KNOB = "BATTERY_LIBRARY_TEST_BINDING"
_OFF_KNOBS = (
    "BATTERY_AUTHOR_REPORT_COMMAND_EVIDENCE",
    "BATTERY_DECLARED_COMMANDS_GATE",
    "BATTERY_DECLARED_COMMAND_RUNNER",
    "BATTERY_BINDING_DROP_PHANTOM_NAME",
)
_GREETER_PYPROJECT = (
    '[project]\nname = "greeter"\n[project.scripts]\ngreet = "greeter.cli:main"\n'
    '[tool.pytest.ini_options]\ntestpaths = ["tests"]\n'
)
_DECLARED = ["pytest tests/test_lib.py::test_x"]
_SCENARIO = ("SCENARIO = Scenario(program_id='prog', scenario_id='uc1', theme='t', "
             "check=_check)\n")


def _round2(program: str) -> str:
    """The captured round 2 launch shape (eval-todo-store-r2 scenario_01): the program is a
    module constant read inside a nested `run` helper, argv tail starred."""
    return (
        "import subprocess\nimport sys\n\nfrom loom.battery.scenario import Scenario\n\n"
        f"_ENTRYPOINT = {program!r}\n\n\n"
        "def _check(path):\n"
        "    def run(*args):\n"
        "        return subprocess.run([sys.executable, '-m', _ENTRYPOINT, *args],\n"
        "                              cwd=path, capture_output=True, text=True, timeout=60)\n"
        "    return run('tests/test_lib.py::test_x').returncode == 0\n\n\n" + _SCENARIO)


def _body(lines: str) -> str:
    return ("import subprocess\nimport sys\n\nfrom loom.battery.scenario import Scenario\n\n\n"
            f"def _check(path):\n{lines}\n\n\n" + _SCENARIO)


_LOCAL_FOREIGN = _body("    prog = 'greet'\n"
                       "    return subprocess.run([prog, 'Ada'], cwd=path).returncode == 0")
_SHELL_TRUE = _body("    return subprocess.run(['pytest', 'tests/test_lib.py'], shell=True,\n"
                    "                          cwd=path).returncode == 0")
_STRING_CMD = _body("    return subprocess.run('pytest tests/test_lib.py', cwd=path)"
                    ".returncode == 0")
_CALL_ARGV = _body("    return subprocess.run(sorted(['pytest']), cwd=path).returncode == 0")
_PARAM_PROG = _body("    return subprocess.run([path, 'x']).returncode == 0")


def _set_knobs(monkeypatch, on):
    for knob in _OFF_KNOBS:
        monkeypatch.setenv(knob, "false")
    if on:
        monkeypatch.setenv(_KNOB, "true")
    else:
        monkeypatch.setenv(_KNOB, "false")
    reset_config()


@pytest.fixture
def switch_on(monkeypatch):
    _set_knobs(monkeypatch, True)
    yield
    reset_config()


@pytest.fixture
def switch_off(monkeypatch):
    _set_knobs(monkeypatch, False)
    yield
    reset_config()


def _red(_path, _checkout):
    return ScenarioResult(program_id="p", scenario_id="s", theme="t", status="red",
                          detail="red detail")


def _run(checkout, src, events, calls):
    (checkout / "pyproject.toml").write_text(_GREETER_PYPROJECT, encoding="utf-8")

    def _transport(_prompt):
        return json.dumps({"use_case_id": "uc1", "scenario_id": "uc1", "theme": "t",
                           "module_source": src, "declared_commands": _DECLARED})

    def _verify(path, checkout_):
        calls.append(path)
        return _red(path, checkout_)

    brief = ProgramBrief(goal="g", library_deliverable=True, use_cases=[
        UseCase(id="uc1", actor="operator", scenario="do 1", expected_outcome="observable 1")])
    return author_battery(brief, "prog", _transport, checkout_path=checkout,
                          battery_root=checkout / "battery", verify=_verify,
                          emit=lambda k, d: events.append((k, d)))


def _refused(events):
    return [d for k, d in events if k == event_battery_library_binding_refused]


def _bound(events):
    return [d for k, d in events if k == event_battery_library_test_bound]


def test_round2_module_constant_foreign_refused(tmp_path, switch_on):
    """Switch on: the round 2 shape whose module constant names a program other than the
    bound test program is refused typed LIBRARY_FOREIGN_PROGRAM before red-verify.
    SIMULATION scenario 5."""
    events, calls = [], []
    with pytest.raises(LibraryBindingError) as exc:
        _run(tmp_path, _round2("loom_eval_r1"), events, calls)
    assert exc.value.reason == LIBRARY_FOREIGN_PROGRAM
    assert "loom_eval_r1" in exc.value.detail
    assert [d["reason"] for d in _refused(events)] == [LIBRARY_FOREIGN_PROGRAM]
    assert calls == []
    assert _bound(events) == []


def test_round2_module_constant_bound_program_accepted(tmp_path, switch_on):
    """Switch on: the same round 2 shape whose constant names the bound test program binds
    (one bound event, no refusal); the nested `run` helper is not read as a launch.
    SIMULATION scenario 5."""
    events, calls = [], []
    _run(tmp_path, _round2("pytest"), events, calls)
    assert [d["test_program"] for d in _bound(events)] == ["pytest"]
    assert _refused(events) == []


def test_same_scope_variable_foreign_refused(tmp_path, switch_on):
    """Switch on: a program named through a same-scope `prog = '...'` variable resolves and is
    refused as foreign. SIMULATION scenario 5."""
    events, calls = [], []
    with pytest.raises(LibraryBindingError) as exc:
        _run(tmp_path, _LOCAL_FOREIGN, events, calls)
    assert exc.value.reason == LIBRARY_FOREIGN_PROGRAM
    assert "greet" in exc.value.detail


@pytest.mark.parametrize("src", [_SHELL_TRUE, _STRING_CMD], ids=["shell_true", "string_cmd"])
def test_shell_string_launch_refused_distinct(tmp_path, switch_on, src):
    """Switch on: shell=True or a single command string is refused with its own
    LIBRARY_SHELL_LAUNCH reason before red-verify. SIMULATION scenario 5."""
    events, calls = [], []
    with pytest.raises(LibraryBindingError) as exc:
        _run(tmp_path, src, events, calls)
    assert exc.value.reason == LIBRARY_SHELL_LAUNCH
    assert [d["reason"] for d in _refused(events)] == [LIBRARY_SHELL_LAUNCH]
    assert calls == []


@pytest.mark.parametrize("src", [_CALL_ARGV, _PARAM_PROG], ids=["call_argv", "param_prog"])
def test_unreadable_launch_refused_distinct(tmp_path, switch_on, src):
    """Switch on: argv built by a call, or a program read from a runtime parameter, is
    refused with its own LIBRARY_UNREADABLE_LAUNCH reason, never passed. SIMULATION
    scenario 5."""
    events, calls = [], []
    with pytest.raises(LibraryBindingError) as exc:
        _run(tmp_path, src, events, calls)
    assert exc.value.reason == LIBRARY_UNREADABLE_LAUNCH
    assert [d["reason"] for d in _refused(events)] == [LIBRARY_UNREADABLE_LAUNCH]
    assert calls == []
    assert _bound(events) == []


def test_refusal_reasons_distinct():
    """The five library refusal reasons are pairwise distinct. SIMULATION scenario 5."""
    reasons = {LIBRARY_NO_TEST_PROGRAM, LIBRARY_FOREIGN_PROGRAM, LIBRARY_NO_SELECTOR,
               LIBRARY_SHELL_LAUNCH, LIBRARY_UNREADABLE_LAUNCH}
    assert len(reasons) == 5


@pytest.mark.parametrize(("src", "expected"), [
    ("import subprocess, sys\nsubprocess.run([sys.executable, '-m', 'pytest', 't/x.py'])\n",
     ({"pytest"}, [], [])),
    ("import subprocess as sp\nP = 'greet'\ndef c():\n    x = P\n    sp.check_output([x])\n",
     ({"greet"}, [], [])),
    ("from subprocess import run as r\ndef c():\n    r(['greet'])\n", ({"greet"}, [], [])),
    (("from loom.battery.command_runner import run_declared_command\nP = 'pytest'\n"
      "def c(p):\n    run_declared_command(p, P, 'tests/x.py')\n"), ({"pytest"}, [], [])),
    ("import subprocess\nP = 'pytest'\nP = 'greet'\nsubprocess.run([P])\n",
     (set(), [], ["line 4: run: argv program not statically resolvable"])),
    ("def (", (set(), [], ["line 1: scenario source does not parse"])),
])
def test_resolve_launches_shapes(src, expected):
    """Static resolution: literal argv, constant via a local hop, from-import alias, the
    run_declared_command program, a rebound constant (unresolvable) and an unparseable source.
    SIMULATION scenario 5."""
    assert _resolve_launches(src) == expected


@pytest.mark.parametrize("src", [_round2("loom_eval_r1"), _SHELL_TRUE, _CALL_ARGV],
                         ids=["round2_foreign", "shell", "unreadable"])
def test_switch_off_inert(tmp_path, switch_off, monkeypatch, src):
    """Switch OFF inertness lock: the launch resolver is never reached, nothing is refused or
    bound, no battery_library_* event fires, and the file is written byte-for-byte as
    authored — identical to the pre-change off path. SIMULATION scenario 5."""
    def _boom(_source):
        raise AssertionError("_resolve_launches reached with the switch off")

    monkeypatch.setattr(battery_author, "_resolve_launches", _boom)
    events, calls = [], []
    paths = _run(tmp_path, src, events, calls)
    assert [Path(p).name for p in paths] == ["scenario_01_uc1.py"]
    assert Path(paths[0]).read_text(encoding="utf-8") == src
    assert not [k for k, _ in events if k.startswith("battery_library_")]
    assert len(calls) == 1


def test_existing_library_reasons_unchanged(tmp_path, switch_on):
    """Switch on: a fully resolvable pytest launch with a flags-only declaration still takes
    the EXISTING LIBRARY_NO_SELECTOR reason (new reasons do not shadow it). SIMULATION
    scenario 5."""
    events = []
    (tmp_path / "pyproject.toml").write_text(_GREETER_PYPROJECT, encoding="utf-8")
    src = _round2("pytest")

    def _transport(_prompt):
        return json.dumps({"use_case_id": "uc1", "scenario_id": "uc1", "theme": "t",
                           "module_source": src, "declared_commands": ["pytest -q"]})

    brief = ProgramBrief(goal="g", library_deliverable=True, use_cases=[
        UseCase(id="uc1", actor="operator", scenario="do 1", expected_outcome="observable 1")])
    with pytest.raises(LibraryBindingError) as exc:
        author_battery(brief, "prog", _transport, checkout_path=tmp_path,
                       battery_root=tmp_path / "battery", verify=_red,
                       emit=lambda k, d: events.append((k, d)))
    assert exc.value.reason == LIBRARY_NO_SELECTOR
