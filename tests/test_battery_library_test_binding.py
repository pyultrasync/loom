"""library-battery-test-program-binding: behind BATTERY_LIBRARY_TEST_BINDING, a brief that
declares library_deliverable binds every battery scenario to the target's test program
(pytest) plus a non-empty selector; a foreign program, a missing selector, or a target naming
no test program is refused typed. Hermetic: tmp_path checkouts, spy transport + spy emit
(never the real ledger), fake red verifier, no network. SIMULATION scenario 5 (the
program-planner substrate).
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from loom.battery.scenario import ScenarioResult
from loom.config import Config, reset_config
from loom.core.events import (
    event_battery_library_binding_refused,
    event_battery_library_test_bound,
    event_battery_scenario_reauthored,
)
from loom.plan.battery_author import (
    LIBRARY_DIRECTORY_SELECTOR,
    LIBRARY_FILE_ONLY_SELECTOR,
    LIBRARY_FOREIGN_PROGRAM,
    LIBRARY_NO_SELECTOR,
    LIBRARY_NO_TEST_PROGRAM,
    LibraryBindingError,
    _author_prompt,
    _discover_test_program,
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
_PYTEST_CHECK = ("check=lambda path: subprocess.run([sys.executable, '-m', 'pytest', "
                 "'tests/test_lib.py::test_x'], cwd=path).returncode == 0")
_HASH_AUTHOR_BATTERY = "c06f5046ed838043a54a37d24ec378f5e6f37659ac47731bd0f460b3e8bc7bd9"
_HASH_EMPTY_ENTRYPOINTS = "20f3c33271a9741da1b08b7712335cffe85e234cfa7f355722ef6bec0a030beb"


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


def _uc():
    return UseCase(id="uc1", actor="operator", scenario="do 1",
                   expected_outcome="observable 1")


def _brief(library):
    return ProgramBrief(goal="g", use_cases=[_uc()], library_deliverable=library)


def _scenario_src(body="check=lambda path: False"):
    return ("import subprocess\nimport sys\n"
            "from loom.battery.scenario import Scenario\n"
            f"SCENARIO = Scenario(program_id='prog', scenario_id='uc1', theme='t', {body})\n")


def _spy_transport(prompts, src, declared):
    def _t(prompt):
        prompts.append(prompt)
        return json.dumps({"use_case_id": "uc1", "scenario_id": "uc1", "theme": "t",
                           "module_source": src, "declared_commands": declared})
    return _t


def _red(_path, _checkout):
    return ScenarioResult(program_id="p", scenario_id="s", theme="t", status="red",
                          detail="red detail")


def _counting(calls):
    def _v(path, checkout):
        calls.append(path)
        return _red(path, checkout)
    return _v


def _greeter(checkout):
    (checkout / "pyproject.toml").write_text(_GREETER_PYPROJECT, encoding="utf-8")


def _run(checkout, prompts, events, *, library=True, src=None, declared=None, verify=_red):
    return author_battery(
        _brief(library), "prog",
        _spy_transport(prompts, src if src is not None else _scenario_src(),
                       declared if declared is not None else []),
        checkout_path=checkout, battery_root=checkout / "battery", verify=verify,
        emit=lambda k, d: events.append((k, d)))


def _kinds(events, kind):
    return [d for k, d in events if k == kind]


def _hash(prompt):
    return hashlib.sha256(
        (prompt["system_brief"] + "\x00" + prompt["user_payload"]).encode()).hexdigest()


def test_switch_default_on_and_env_off(monkeypatch):
    """The knob ships ON: unset resolves True, 'false' resolves False. SIMULATION
    scenario 5."""
    monkeypatch.delenv(_KNOB, raising=False)
    assert Config().battery_library_test_binding is True
    monkeypatch.setenv(_KNOB, "false")
    assert Config().battery_library_test_binding is False


def test_library_binding_names_test_program_and_selector(tmp_path, switch_on):
    """A pytest-bound scenario with a selector emits exactly one typed bound event and the
    prompt carries the library binding target, never the entry-point list. SIMULATION
    scenario 5."""
    _greeter(tmp_path)
    prompts, events = [], []
    _run(tmp_path, prompts, events, src=_scenario_src(_PYTEST_CHECK),
         declared=["pytest tests/test_lib.py::test_x"])
    bound = _kinds(events, event_battery_library_test_bound)
    assert len(bound) == 1
    assert bound[0]["test_program"] == "pytest"
    assert bound[0]["selectors"] == ["tests/test_lib.py::test_x"]
    payload = prompts[0]["user_payload"]
    assert "BINDING TARGET (LIBRARY)" in payload
    assert "one of ['greet', 'greeter']" not in payload


def test_foreign_declared_program_refused(tmp_path, switch_on):
    """A declared command naming a program other than the test program is refused typed
    before red-verify. SIMULATION scenario 5."""
    _greeter(tmp_path)
    prompts, events, calls = [], [], []
    with pytest.raises(LibraryBindingError) as exc:
        _run(tmp_path, prompts, events, src=_scenario_src(_PYTEST_CHECK),
             declared=["greet Ada"], verify=_counting(calls))
    assert exc.value.reason == LIBRARY_FOREIGN_PROGRAM
    refused = _kinds(events, event_battery_library_binding_refused)
    assert len(refused) == 1
    assert refused[0]["reason"] == LIBRARY_FOREIGN_PROGRAM
    assert calls == []


def test_foreign_argv_literal_refused(tmp_path, switch_on):
    """A scenario whose code runs a foreign argv[0] literal is refused even when its
    declaration names the test program. SIMULATION scenario 5."""
    _greeter(tmp_path)
    prompts, events = [], []
    src = _scenario_src("check=lambda path: subprocess.run(['greet', 'Ada']).returncode == 0")
    with pytest.raises(LibraryBindingError) as exc:
        _run(tmp_path, prompts, events, src=src, declared=["pytest tests/t.py"])
    assert exc.value.reason == LIBRARY_FOREIGN_PROGRAM


def test_missing_selector_refused(tmp_path, switch_on):
    """A bare test-program declaration with no selector is refused typed. SIMULATION
    scenario 5."""
    _greeter(tmp_path)
    prompts, events = [], []
    with pytest.raises(LibraryBindingError) as exc:
        _run(tmp_path, prompts, events, src=_scenario_src(_PYTEST_CHECK),
             declared=["pytest"])
    assert exc.value.reason == LIBRARY_NO_SELECTOR


@pytest.mark.parametrize(("pyproject", "miss"), [
    (None, "pyproject_absent"),
    ("", "no_pytest_config"),
    ("[[[", "pyproject_unreadable"),
    ('[project]\nname = "greeter"\n[project.scripts]\ngreet = "greeter.cli:main"\n',
     "no_pytest_config"),
])
def test_no_test_program_refused_distinct(tmp_path, switch_on, pyproject, miss):
    """A library target naming no test program is refused at target level with its own
    reason, before any transport call (no entry-point fallback). SIMULATION scenario 5."""
    if pyproject is not None:
        (tmp_path / "pyproject.toml").write_text(pyproject, encoding="utf-8")
    prompts, events = [], []
    with pytest.raises(LibraryBindingError) as exc:
        _run(tmp_path, prompts, events)
    assert exc.value.reason == LIBRARY_NO_TEST_PROGRAM
    assert exc.value.reason != LIBRARY_FOREIGN_PROGRAM
    assert exc.value.detail == miss
    assert prompts == []
    assert _kinds(events, event_battery_library_test_bound) == []


def test_pytest_ini_counts_as_test_program(tmp_path):
    """A checkout carrying only pytest.ini names pytest as its test program. SIMULATION
    scenario 5."""
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    assert _discover_test_program(tmp_path) == ("pytest", "")


@pytest.mark.parametrize(("on", "library"), [(False, True), (True, False)])
def test_prompt_byte_identical_switch_off_and_no_declaration(tmp_path, monkeypatch, on,
                                                             library):
    """Switch off, or no library declaration: the author prompt is byte-identical to HEAD
    26ca28c and no battery_library_* event fires. SIMULATION scenario 5."""
    _set_knobs(monkeypatch, on)
    try:
        _greeter(tmp_path)
        prompts, events = [], []
        _run(tmp_path, prompts, events, library=library)
        assert _hash(prompts[0]) == _HASH_AUTHOR_BATTERY
        assert _hash(_author_prompt(_uc(), program_id="prog",
                                    entrypoints=frozenset())) == _HASH_EMPTY_ENTRYPOINTS
        assert not [k for k, _ in events if k.startswith("battery_library_")]
    finally:
        reset_config()


def test_reused_file_reauthored_on_library_path(tmp_path, switch_on):
    """A pre-existing matching scenario file carries no declared binding, so the library
    path re-authors it through the typed reauthored event. SIMULATION scenario 5."""
    _greeter(tmp_path)
    existing = tmp_path / "battery" / "prog" / "scenario_01_uc1.py"
    existing.parent.mkdir(parents=True)
    existing.write_text(_scenario_src(), encoding="utf-8")
    prompts, events = [], []
    _run(tmp_path, prompts, events, src=_scenario_src(_PYTEST_CHECK),
         declared=["pytest tests/test_lib.py::test_x"])
    reauthored = _kinds(events, event_battery_scenario_reauthored)
    assert [d["reason"] for d in reauthored] == ["library_binding_undeclared"]
    assert len(prompts) == 1


@pytest.mark.parametrize("line", [
    "pytest -q -x",
    "pytest -k expr",
    "pytest -m unit",
    "pytest --maxfail 1",
    "pytest -p no:cacheprovider",
    "pytest --deselect tests/test_x.py::test_y",
    "pytest expr",
])
def test_flags_only_line_refused_existing_reason(tmp_path, switch_on, line):
    """Switch on: a test-program line with only flags (or a flag's value, or a non-path
    word) binds no test and is refused with the EXISTING LIBRARY_NO_SELECTOR reason before
    red-verify. SIMULATION scenario 5."""
    _greeter(tmp_path)
    prompts, events, calls = [], [], []
    with pytest.raises(LibraryBindingError) as exc:
        _run(tmp_path, prompts, events, src=_scenario_src(_PYTEST_CHECK),
             declared=[line], verify=_counting(calls))
    assert exc.value.reason == LIBRARY_NO_SELECTOR
    refused = _kinds(events, event_battery_library_binding_refused)
    assert [d["reason"] for d in refused] == [LIBRARY_NO_SELECTOR]
    assert calls == []
    assert _kinds(events, event_battery_library_test_bound) == []


@pytest.mark.parametrize("line", [
    "pytest tests/test_x.py::test_y",
    "pytest -q tests/test_x.py::test_y -x",
    "pytest -k expr tests/test_x.py::test_y",
    "pytest tests/test_x.py::TestC::test_y",
])
def test_selector_line_accepted(tmp_path, switch_on, line):
    """Switch on: a line carrying one named-test node-id (class-qualified allowed;
    flags alongside) binds and emits one bound event. SIMULATION scenario 5."""
    _greeter(tmp_path)
    prompts, events = [], []
    _run(tmp_path, prompts, events, src=_scenario_src(_PYTEST_CHECK), declared=[line])
    bound = _kinds(events, event_battery_library_test_bound)
    assert [d["selectors"] for d in bound] == [[line.split(" ", 1)[1]]]
    assert _kinds(events, event_battery_library_binding_refused) == []


@pytest.mark.parametrize(("line", "reason"), [
    ("pytest tests/test_x.py", LIBRARY_FILE_ONLY_SELECTOR),
    ("pytest tests/test_x.py::TestC", LIBRARY_FILE_ONLY_SELECTOR),
    ("pytest tests/unit", LIBRARY_DIRECTORY_SELECTOR),
    ("pytest tests/unit/", LIBRARY_DIRECTORY_SELECTOR),
])
def test_file_or_directory_selector_refused(tmp_path, switch_on, line, reason):
    """Switch on: the file-only and directory selectors formerly accepted are refused with
    their own typed reason before red-verify; no bound event. SIMULATION scenario 5."""
    _greeter(tmp_path)
    prompts, events, calls = [], [], []
    with pytest.raises(LibraryBindingError) as exc:
        _run(tmp_path, prompts, events, src=_scenario_src(_PYTEST_CHECK),
             declared=[line], verify=_counting(calls))
    assert exc.value.reason == reason
    refused = _kinds(events, event_battery_library_binding_refused)
    assert [d["reason"] for d in refused] == [reason]
    assert calls == []
    assert _kinds(events, event_battery_library_test_bound) == []


def test_switch_off_flags_only_output_identical(tmp_path, switch_off):
    """Switch OFF inertness lock: a flags-only line yields output identical to a
    selector line — same prompts (pinned hash), events, returned file names and scenario
    bytes; no battery_library_* event. SIMULATION scenario 5."""
    outs = []
    for name, line in (("flags", "pytest -q -x"), ("sel", "pytest tests/test_x.py")):
        checkout = tmp_path / name
        checkout.mkdir()
        _greeter(checkout)
        prompts, events = [], []
        paths = _run(checkout, prompts, events, src=_scenario_src(), declared=[line])
        outs.append((prompts, events, [Path(p).name for p in paths],
                     [Path(p).read_bytes() for p in paths]))
    assert outs[0] == outs[1]
    assert _hash(outs[0][0][0]) == _HASH_AUTHOR_BATTERY
    assert not [k for k, _ in outs[0][1] if k.startswith("battery_library_")]
