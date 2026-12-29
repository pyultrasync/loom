"""battery-binding-drops-phantom-project-name: behind BATTERY_BINDING_DROP_PHANTOM_NAME the
battery author drops the normalized [project].name from its binding list when no module or
package of that name exists in the checkout, emitting one typed event. Hermetic: tmp_path
checkouts, spy transport + spy emit (never the real ledger), fake red verifier, no network.
SIMULATION nearest matrix row: scenario 5 (the program-planner substrate).
"""
from __future__ import annotations

import json

import pytest

from loom.battery.scenario import ScenarioResult
from loom.config import Config, reset_config
from loom.core.events import event_battery_binding_name_dropped
from loom.plan.battery_author import (
    BatteryTargetError,
    _author_prompt,
    _discover_entrypoints,
    _phantom_project_name,
    author_battery,
)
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


@pytest.fixture(autouse=True)
def _command_evidence_off(monkeypatch):
    """Pin BATTERY_AUTHOR_REPORT_COMMAND_EVIDENCE off: these tests lock exact author event
    lists, and the switch is now default-on. SIMULATION scenario 5."""
    monkeypatch.setenv("BATTERY_AUTHOR_REPORT_COMMAND_EVIDENCE", "false")
    reset_config()
    yield
    reset_config()

_KNOB = "BATTERY_BINDING_DROP_PHANTOM_NAME"


@pytest.fixture
def switch_on(monkeypatch):
    monkeypatch.setenv(_KNOB, "true")
    reset_config()
    yield
    reset_config()


@pytest.fixture
def switch_off(monkeypatch):
    monkeypatch.setenv(_KNOB, "false")
    reset_config()
    yield
    reset_config()


@pytest.fixture
def switch_unset(monkeypatch):
    monkeypatch.delenv(_KNOB, raising=False)
    reset_config()
    yield
    reset_config()


def _uc(i):
    return UseCase(id=f"uc{i}", actor="operator", scenario=f"do {i}",
                   expected_outcome=f"observable {i}")


def _scenario_src(program_id, scenario_id, body="check=lambda path: False"):
    return ("from loom.battery.scenario import Scenario\n"
            f"SCENARIO = Scenario(program_id={program_id!r}, scenario_id={scenario_id!r}, "
            f"theme='t', {body})\n")


def _json_for(scenario_id, src):
    return json.dumps({"use_case_id": scenario_id, "scenario_id": scenario_id,
                       "theme": "t", "module_source": src})


def _red(_path, _checkout):
    return ScenarioResult(program_id="p", scenario_id="s", theme="t", status="red",
                          detail="red detail")


def _spy_transport(prompts, src=None):
    source = src if src is not None else _scenario_src("prog", "uc1")

    def _t(prompt):
        prompts.append(prompt)
        return _json_for("uc1", source)
    return _t


def _run(checkout, prompts, events, src=None):
    brief = ProgramBrief(goal="g", use_cases=[_uc(1)])
    return author_battery(
        brief, "prog", _spy_transport(prompts, src),
        checkout_path=checkout, battery_root=checkout / "battery", verify=_red,
        emit=lambda k, d: events.append((k, d)))


def _name_only(checkout, name="phantom-tool"):
    (checkout / "pyproject.toml").write_text(
        f'[project]\nname = "{name}"\n', encoding="utf-8")


def _real_entrypoints(checkout):
    (checkout / "pyproject.toml").write_text(
        '[project]\nname = "phantomname"\n[project.scripts]\n'
        'realcli = "realpkg.cli:main"\n'
        '[tool.hatch.build.targets.wheel]\npackages = ["src/realpkg"]\n',
        encoding="utf-8")
    pkg = checkout / "src" / "realpkg"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")


def test_switch_default_on_when_unset_or_blank(monkeypatch):
    """The knob ships ON: unset or blank env resolves to True. SIMULATION scenario 5."""
    monkeypatch.delenv(_KNOB, raising=False)
    assert Config().battery_binding_drop_phantom_name is True
    monkeypatch.setenv(_KNOB, "")
    assert Config().battery_binding_drop_phantom_name is True


@pytest.mark.parametrize("token", ["false", "0", "no", "off", " OFF "])
def test_switch_explicit_off_tokens_resolve_off(monkeypatch, token):
    """An explicit false/0/no/off value turns the knob off. SIMULATION scenario 5."""
    monkeypatch.setenv(_KNOB, token)
    assert Config().battery_binding_drop_phantom_name is False


def test_unset_drops_phantom_name(tmp_path, switch_unset):
    """Default-on behaviour: with the knob unset a name-only checkout drops the phantom
    name with exactly one typed event. SIMULATION scenario 5."""
    _name_only(tmp_path)
    prompts, events = [], []
    _run(tmp_path, prompts, events)
    assert events == [(event_battery_binding_name_dropped, {
        "program_id": "prog", "dropped_name": "phantom_tool",
        "reason": "no_module_or_package_in_checkout"})]
    assert "no entry point exists in the checkout yet" in prompts[0]["user_payload"]


def test_name_only_checkout_drops_name_one_event(tmp_path, switch_on):
    """A name-only pyproject with no module drops the phantom name, emits exactly one
    typed event, and the prompt says no entry point exists yet. SIMULATION scenario 5."""
    _name_only(tmp_path)
    assert _phantom_project_name(tmp_path) == "phantom_tool"
    prompts, events = [], []
    _run(tmp_path, prompts, events)
    assert events == [(event_battery_binding_name_dropped, {
        "program_id": "prog", "dropped_name": "phantom_tool",
        "reason": "no_module_or_package_in_checkout"})]
    payload = prompts[0]["user_payload"]
    assert "no entry point exists in the checkout yet" in payload
    assert "take the command to invoke from the use case" in payload
    assert "one of [" not in payload


def test_empty_list_prompt_no_invented_target(switch_on):
    """An empty binding list with the switch on yields the no-entry-point instruction and
    never lists a target. SIMULATION scenario 5."""
    payload = _author_prompt(_uc(1), program_id="prog",
                             entrypoints=frozenset())["user_payload"]
    assert "no entry point exists in the checkout yet" in payload
    assert "take the command to invoke from the use case" in payload
    assert "one of [" not in payload


@pytest.mark.parametrize("module", ["ghostpkg", "phantomname"])
def test_real_entrypoints_kept_phantom_dropped(tmp_path, switch_on, module):
    """Declared scripts/packages stay in the binding list, the phantom name is dropped
    with one event, and `python -m` of an invented or phantom name is refused.
    SIMULATION scenario 5."""
    _real_entrypoints(tmp_path)
    prompts, events = [], []
    _run(tmp_path, prompts, events)
    payload = prompts[0]["user_payload"]
    assert "realcli" in payload and "realpkg" in payload
    assert "'phantomname'" not in payload
    assert [k for k, _ in events] == [event_battery_binding_name_dropped]

    other = tmp_path / "other"
    other.mkdir()
    _real_entrypoints(other)
    body = f"check=lambda path: subprocess.run(['python','-m',{module!r}]).returncode==0"
    src = "import subprocess\n" + _scenario_src("prog", "uc1", body)
    with pytest.raises(BatteryTargetError):
        _run(other, [], [], src=src)


@pytest.mark.parametrize("relpath", [
    "phantom_tool.py",
    "phantom_tool/__init__.py",
    "phantom_tool/__main__.py",
    "src/phantom_tool.py",
    "src/phantom_tool/__init__.py",
])
def test_matching_module_keeps_name(tmp_path, switch_on, relpath):
    """A module/package of the normalized name in any flat or src layout keeps the name,
    with no drop event. SIMULATION scenario 5."""
    _name_only(tmp_path)
    target = tmp_path / relpath
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("", encoding="utf-8")
    assert _phantom_project_name(tmp_path) is None
    prompts, events = [], []
    _run(tmp_path, prompts, events)
    assert events == []
    assert "'phantom_tool'" in prompts[0]["user_payload"]


def test_switch_off_regression_lock(tmp_path, switch_off):
    """Switch off: the name stays listed, no event fires, and the prompt is byte-identical
    to prior behaviour (no BINDING TARGET for an empty list). SIMULATION scenario 5."""
    _name_only(tmp_path)
    assert _discover_entrypoints(tmp_path) == frozenset({"phantom_tool"})
    prompts, events = [], []
    _run(tmp_path, prompts, events)
    assert events == []
    payload = prompts[0]["user_payload"]
    assert "one of ['phantom_tool']" in payload
    assert "no entry point exists" not in payload
    empty = _author_prompt(_uc(1), program_id="prog",
                           entrypoints=frozenset())["user_payload"]
    assert "BINDING TARGET" not in empty
