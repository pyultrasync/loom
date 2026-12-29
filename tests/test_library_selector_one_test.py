"""library-scenario-selector-names-one-test: behind BATTERY_LIBRARY_TEST_BINDING, every
library scenario's declared selector must name exactly one test ('path.py::[Class::]test_name'),
distinct from the tests bound by earlier use cases; a directory, a file-only/bare-class
selector, several tests, or a repeated test is refused typed. Hermetic: tmp_path checkouts,
spy transport + spy emit (never the real ledger), fake red verifier, no network. SIMULATION
scenario 5 (the program-planner substrate).
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from loom.battery.scenario import ScenarioResult
from loom.config import reset_config
from loom.core.events import (
    event_battery_library_binding_refused,
    event_battery_library_test_bound,
)
from loom.plan.battery_author import (
    LIBRARY_DIRECTORY_SELECTOR,
    LIBRARY_FILE_ONLY_SELECTOR,
    LIBRARY_MULTIPLE_TESTS,
    LIBRARY_REPEATED_TEST,
    LibraryBindingError,
    _authoring_context,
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
_PLAIN_CHECK = "check=lambda path: False"
_HASH_AUTHOR_BATTERY = "c06f5046ed838043a54a37d24ec378f5e6f37659ac47731bd0f460b3e8bc7bd9"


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


def _uc(i):
    return UseCase(id=f"uc{i}", actor="operator", scenario=f"do {i}",
                   expected_outcome=f"observable {i}")


def _src(uc_id, body=_PYTEST_CHECK):
    return ("import subprocess\nimport sys\n"
            "from loom.battery.scenario import Scenario\n"
            f"SCENARIO = Scenario(program_id='prog', scenario_id='{uc_id}', theme='t', "
            f"{body})\n")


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


def _run(checkout, events, declared_by_uc, *, prompts=None, src_body=_PYTEST_CHECK,
         verify=_red, library=True):
    prompts = [] if prompts is None else prompts
    order = iter(list(declared_by_uc))

    def _transport(prompt):
        uc_id = next(order)
        prompts.append(prompt)
        return json.dumps({"use_case_id": uc_id, "scenario_id": uc_id, "theme": "t",
                           "module_source": _src(uc_id, src_body),
                           "declared_commands": declared_by_uc[uc_id]})

    brief = ProgramBrief(goal="g", use_cases=[_uc(1), _uc(2)], library_deliverable=library)
    return author_battery(brief, "prog", _transport, checkout_path=checkout,
                          battery_root=checkout / "battery", verify=verify,
                          emit=lambda k, d: events.append((k, d)))


def _kinds(events, kind):
    return [d for k, d in events if k == kind]


def _hash(prompt):
    return hashlib.sha256(
        (prompt["system_brief"] + "\x00" + prompt["user_payload"]).encode()).hexdigest()


def test_distinct_named_tests_accepted_and_recorded(tmp_path, switch_on):
    """Two use cases naming two distinct single tests both bind, no refusal. SIMULATION
    scenario 5."""
    _greeter(tmp_path)
    events = []
    _run(tmp_path, events, {"uc1": ["pytest tests/test_lib.py::test_x"],
                            "uc2": ["pytest tests/test_lib.py::TestC::test_y"]})
    assert _kinds(events, event_battery_library_binding_refused) == []
    bound = _kinds(events, event_battery_library_test_bound)
    assert [d["selectors"] for d in bound] == [["tests/test_lib.py::test_x"],
                                               ["tests/test_lib.py::TestC::test_y"]]


@pytest.mark.parametrize("line", [
    "pytest tests/test_lib.py::test_x",
    "pytest ./tests/test_lib.py::test_x",
    "pytest tests//test_lib.py::test_x",
    "pytest tests/test_lib.py::test_x[1]",
])
def test_repeated_test_refused_names_repeat(tmp_path, switch_on, line):
    """A later use case naming a test an earlier one already bound (cosmetic path or
    parametrize variants included) is refused typed, naming the test and the earlier use
    case. SIMULATION scenario 5."""
    _greeter(tmp_path)
    events = []
    with pytest.raises(LibraryBindingError) as exc:
        _run(tmp_path, events, {"uc1": ["pytest tests/test_lib.py::test_x"], "uc2": [line]})
    assert exc.value.reason == LIBRARY_REPEATED_TEST
    assert exc.value.use_case_id == "uc2"
    assert "'tests/test_lib.py::test_x'" in exc.value.detail
    assert "'uc1'" in exc.value.detail
    refused = _kinds(events, event_battery_library_binding_refused)
    assert [d["reason"] for d in refused] == [LIBRARY_REPEATED_TEST]
    assert len(_kinds(events, event_battery_library_test_bound)) == 1


def test_multiple_tests_in_one_scenario_refused(tmp_path, switch_on):
    """One scenario naming two tests is refused typed. SIMULATION scenario 5."""
    _greeter(tmp_path)
    events = []
    with pytest.raises(LibraryBindingError) as exc:
        _run(tmp_path, events,
             {"uc1": ["pytest tests/test_lib.py::test_x tests/test_lib.py::test_y"],
              "uc2": ["pytest tests/test_lib.py::test_z"]})
    assert exc.value.reason == LIBRARY_MULTIPLE_TESTS


@pytest.mark.parametrize(("line", "reason"), [
    ("pytest tests/test_lib.py", LIBRARY_FILE_ONLY_SELECTOR),
    ("pytest tests/test_lib.py::", LIBRARY_FILE_ONLY_SELECTOR),
    ("pytest tests/test_lib.py::TestC", LIBRARY_FILE_ONLY_SELECTOR),
    ("pytest tests/unit", LIBRARY_DIRECTORY_SELECTOR),
    ("pytest tests/", LIBRARY_DIRECTORY_SELECTOR),
])
def test_file_only_and_directory_refused_typed(tmp_path, switch_on, line, reason):
    """File-only, bare-class and directory selectors are refused with their own typed
    reason before red-verify. SIMULATION scenario 5."""
    _greeter(tmp_path)
    events, calls = [], []
    with pytest.raises(LibraryBindingError) as exc:
        _run(tmp_path, events, {"uc1": [line], "uc2": ["pytest tests/test_lib.py::test_z"]},
             verify=_counting(calls))
    assert exc.value.reason == reason
    assert exc.value.use_case_id == "uc1"
    assert calls == []


def _off_run(checkout, declared_by_uc, *, library=True):
    _greeter(checkout)
    prompts, events = [], []
    paths = _run(checkout, events, declared_by_uc, prompts=prompts, src_body=_PLAIN_CHECK,
                 library=library)
    return prompts, events, paths


def test_switch_off_output_identical_for_file_and_directory_selectors(tmp_path, switch_off):
    """Switch OFF inertness lock: file/directory selectors and a repeated named test yield
    identical prompts (pinned hash), events, file names and scenario bytes; no
    battery_library_* event. uc2's prompt differs only by the block listing uc1's selector,
    which is checked and stripped before comparing. SIMULATION scenario 5."""
    outs = []
    for name, declared in (
        ("loose", {"uc1": ["pytest tests/test_lib.py"], "uc2": ["pytest tests/unit"]}),
        ("named", {"uc1": ["pytest tests/test_lib.py::test_x"],
                   "uc2": ["pytest tests/test_lib.py::test_x"]}),
    ):
        checkout = tmp_path / name
        checkout.mkdir()
        prompts, events, paths = _off_run(checkout, declared)
        siblings = _authoring_context([], {"uc1": [declared["uc1"][0].split(" ", 1)[1]]})
        assert prompts[1]["user_payload"].count(siblings) == 1
        prompts[1] = {**prompts[1],
                      "user_payload": prompts[1]["user_payload"].replace(siblings, "")}
        outs.append((prompts, events, [Path(p).name for p in paths],
                     [Path(p).read_bytes() for p in paths]))
    assert outs[0] == outs[1]
    assert _hash(outs[0][0][0]) == _HASH_AUTHOR_BATTERY
    assert not [k for k, _ in outs[0][1] if k.startswith("battery_library_")]


def test_switch_on_non_library_brief_untouched(tmp_path, switch_on):
    """Switch on but no library declaration: the narrowing never runs. SIMULATION
    scenario 5."""
    _prompts, events, paths = _off_run(
        tmp_path, {"uc1": ["pytest tests/test_lib.py"], "uc2": ["pytest tests/unit"]},
        library=False)
    assert not [k for k, _ in events if k.startswith("battery_library_")]
    assert len(paths) == 2
