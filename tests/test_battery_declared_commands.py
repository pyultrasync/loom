"""battery-author-declared-commands: the battery author's typed AuthoredScenario
declared_commands field, its boundary normalizer, and the DARK
BATTERY_DECLARED_COMMANDS_GATE gate that refuses a scenario whose code never invokes a
declared program. Replays the round-4 greeter scenarios (tests/fixtures/greeter_r4/) as
fake-author output. Hermetic: tmp_path battery roots, fake transport + fake red verifier +
spy emit, no network. SIMULATION scenario 5 (planner substrate).
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from loom.battery.authoring_gate import (
    GateVerdict,
    normalize_declared_commands,
    scan_declared_programs,
    scan_scenario_source,
)
from loom.battery.scenario import ScenarioResult
from loom.bool_settings import BOOL_READER_RULES
from loom.config import Config, reset_config
from loom.core.events import (
    event_battery_declared_command_missing,
    event_battery_declared_commands_recorded,
    event_battery_declared_commands_unavailable,
)
from loom.plan.battery_author import (
    _DECLARED_COMMANDS_INSTRUCTION,
    AuthoredScenario,
    DeclaredCommandGateError,
    _author_prompt,
    author_battery,
)
from loom.plan.contracts import ProgramBrief, UseCase
from loom.switch_registry import SWITCH_REGISTRY

pytestmark = pytest.mark.unit

_KNOB = "BATTERY_DECLARED_COMMANDS_GATE"
_PROGRAM = "eval-greeter-cli-r4"
_FIX = Path(__file__).parent / "fixtures" / "greeter_r4"
_FIX_01 = _FIX / "scenario_01_uc-greet-default.py"
_FIX_02 = _FIX / "scenario_02_uc-greet-shout.py"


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


def _uc(uc_id):
    return UseCase(id=uc_id, actor="operator", scenario="s", expected_outcome="o")


def _brief():
    return ProgramBrief(goal="g", use_cases=[_uc("uc-greet-default"), _uc("uc-greet-shout")])


def _response(uc_id, source, declared):
    return json.dumps({"use_case_id": uc_id, "scenario_id": uc_id, "theme": "t",
                       "module_source": source, "declared_commands": declared})


def _fixture_transport(calls=None):
    responses = iter([
        _response("uc-greet-default", _FIX_01.read_text(encoding="utf-8"), ["greet Ada"]),
        _response("uc-greet-shout", _FIX_02.read_text(encoding="utf-8"),
                  ["greet Ada --shout"]),
    ])

    def _t(prompt):
        if calls is not None:
            calls.append(prompt)
        return next(responses)
    return _t


def _red(_path, _checkout):
    return ScenarioResult(program_id="p", scenario_id="s", theme="t", status="red",
                          detail="red detail")


def _run(root, transport, events, *, brief=None, verify=_red):
    checkout = root / "co"
    checkout.mkdir(parents=True, exist_ok=True)
    return author_battery(brief or _brief(), _PROGRAM, transport, checkout_path=checkout,
                          battery_root=root / "battery", verify=verify,
                          emit=lambda kind, detail: events.append((kind, detail)))


@pytest.mark.parametrize("raw", [None, "", "  ", "true", "1", "on"])
def test_default_on_unset_blank_and_on_words(monkeypatch, raw):
    """SIMULATION scenario 5: unset, blank and on words read on; the knob is unregistered."""
    if raw is None:
        monkeypatch.delenv(_KNOB, raising=False)
    else:
        monkeypatch.setenv(_KNOB, raw)
    assert Config().battery_declared_commands_gate is True
    assert _KNOB not in SWITCH_REGISTRY
    assert BOOL_READER_RULES[_KNOB].reads_on("") is True


@pytest.mark.parametrize("raw", ["0", "false", "no", "off", " OFF ", "False"])
def test_explicit_off_words(monkeypatch, raw):
    """SIMULATION scenario 5: an explicit off word reads off."""
    monkeypatch.setenv(_KNOB, raw)
    assert Config().battery_declared_commands_gate is False


def test_unset_applies_gate(monkeypatch, tmp_path):
    """SIMULATION scenario 5: with the knob unset the gate records and refuses."""
    monkeypatch.delenv(_KNOB, raising=False)
    monkeypatch.setenv("BATTERY_DECLARED_COMMAND_RUNNER", "false")
    reset_config()
    try:
        events = []
        _run(tmp_path / "rec", _fixture_transport(), events)
        recorded = [d["declared_commands"] for k, d in events
                    if k == event_battery_declared_commands_recorded]
        assert recorded == [["greet Ada"], ["greet Ada --shout"]]
        source = _FIX_01.read_text(encoding="utf-8")
        with pytest.raises(DeclaredCommandGateError):
            _run(tmp_path / "none", lambda _p: _response("uc-greet-default", source, []), [],
                 brief=ProgramBrief(goal="g", use_cases=[_uc("uc-greet-default")]))
    finally:
        reset_config()


def test_omitted_field_validates(switch_off):
    """SIMULATION scenario 5: a response omitting declared_commands validates as before."""
    scenario = AuthoredScenario.model_validate_json(json.dumps(
        {"use_case_id": "u", "scenario_id": "u", "theme": "t", "module_source": "x = 1"}))
    assert scenario.declared_commands == []
    assert scenario._declared_normalized is False


def test_normalizer_shapes():
    """SIMULATION scenario 5: the boundary normalizer's deterministic shapes."""
    assert normalize_declared_commands("greet Ada") == ["greet Ada"]
    assert normalize_declared_commands(["  greet   'Ada' "]) == ["greet Ada"]
    assert normalize_declared_commands([["greet", "Ada", "--shout"]]) == ["greet Ada --shout"]
    assert normalize_declared_commands(None) == []
    base = {"use_case_id": "u", "scenario_id": "u", "theme": "t", "module_source": "x = 1"}
    bare = AuthoredScenario.model_validate_json(
        json.dumps({**base, "declared_commands": "greet Ada"}))
    assert bare.declared_commands == ["greet Ada"]
    assert bare._declared_normalized is True
    exact = AuthoredScenario.model_validate_json(
        json.dumps({**base, "declared_commands": ["greet Ada"]}))
    assert exact.declared_commands == ["greet Ada"]
    assert exact._declared_normalized is False


def test_greeter_r4_switch_on_records_exact_commands(switch_on, tmp_path):
    """SIMULATION scenario 5: the round-4 greeter battery records its exact commands."""
    events = []
    paths = _run(tmp_path, _fixture_transport(), events)
    recorded = [d["declared_commands"] for k, d in events
                if k == event_battery_declared_commands_recorded]
    assert recorded == [["greet Ada"], ["greet Ada --shout"]]
    assert not [k for k, _ in events if k == event_battery_declared_command_missing]
    assert [p.read_bytes() for p in paths] == [_FIX_01.read_bytes(), _FIX_02.read_bytes()]


def test_gate_refuses_undeclared_program(switch_on, tmp_path):
    """SIMULATION scenario 5: a scenario that never invokes its declared program (only a
    comment names it) is refused typed, before red-verify."""
    source = (
        "import subprocess\n"
        "from loom.battery.scenario import Scenario\n"
        "\n"
        "\n"
        "def _check(path):\n"
        "    # greet Ada\n"
        "    proc = subprocess.run([\"hello\"], capture_output=True)\n"
        "    return proc.returncode == 0\n"
        "\n"
        "\n"
        f"SCENARIO = Scenario(program_id={_PROGRAM!r}, scenario_id='uc-greet-default', "
        "theme='t', check=_check)\n"
    )
    verified = []

    def _verify(path, checkout):
        verified.append(path)
        return _red(path, checkout)

    events = []
    with pytest.raises(DeclaredCommandGateError) as exc:
        _run(tmp_path, lambda _p: _response("uc-greet-default", source, ["greet Ada"]),
             events, brief=ProgramBrief(goal="g", use_cases=[_uc("uc-greet-default")]),
             verify=_verify)
    assert exc.value.missing_programs == ("greet",)
    missing = [d for k, d in events if k == event_battery_declared_command_missing]
    assert len(missing) == 1
    assert missing[0]["missing_programs"] == ["greet"]
    assert verified == []


def test_scan_declared_programs_exact_match():
    """SIMULATION scenario 5: program detection is exact string-literal equality."""
    verdict = scan_declared_programs("x = 'greeter'\n", ["greet Ada"])
    assert verdict.ok is False
    assert verdict.missing == ("greet",)
    assert scan_declared_programs(_FIX_01.read_text(encoding="utf-8"), ["greet Ada"]).ok
    assert scan_declared_programs("x = 'greet'\n", []).ok is False


def test_reused_file_emits_unavailable(switch_on, tmp_path):
    """SIMULATION scenario 5: a reused scenario file has no authored declaration — a
    typed unavailable event, never a silent skip, never a refusal."""
    battery_dir = tmp_path / "battery" / _PROGRAM
    battery_dir.mkdir(parents=True)
    (battery_dir / _FIX_01.name).write_bytes(_FIX_01.read_bytes())

    def _no_transport(_prompt):
        raise AssertionError("transport must not be called for a reused file")

    events = []
    _run(tmp_path, _no_transport, events,
         brief=ProgramBrief(goal="g", use_cases=[_uc("uc-greet-default")]))
    unavailable = [d for k, d in events if k == event_battery_declared_commands_unavailable]
    assert len(unavailable) == 1
    assert unavailable[0]["reason"] == "reused_existing_scenario"


def test_switch_off_regression_lock(switch_off, tmp_path, monkeypatch):
    """SIMULATION scenario 5: switch off == byte-identical files, no declared events,
    unchanged gate verdicts; switch on writes the same bytes."""
    events = []
    off_paths = _run(tmp_path / "off", _fixture_transport(), events)
    assert [p.name for p in off_paths] == [_FIX_01.name, _FIX_02.name]
    off_bytes = [p.read_bytes() for p in off_paths]
    assert off_bytes == [_FIX_01.read_bytes(), _FIX_02.read_bytes()]
    assert not [k for k, _ in events if k.startswith("battery_declared_")]
    for fixture in (_FIX_01, _FIX_02):
        assert scan_scenario_source(fixture.read_text(encoding="utf-8")) == GateVerdict(True, "")

    monkeypatch.setenv(_KNOB, "true")
    reset_config()
    on_paths = _run(tmp_path / "on", _fixture_transport(), [])
    assert [p.read_bytes() for p in on_paths] == off_bytes


def test_prompt_instruction_only_when_on(monkeypatch):
    """SIMULATION scenario 5: the declared-commands instruction is appended only when on."""
    uc = _uc("uc-greet-default")
    monkeypatch.setenv(_KNOB, "false")
    monkeypatch.setenv("BATTERY_DECLARED_COMMAND_RUNNER", "false")
    reset_config()
    off =_author_prompt(uc, program_id=_PROGRAM, entrypoints=frozenset())
    monkeypatch.setenv(_KNOB, "true")
    reset_config()
    try:
        on = _author_prompt(uc, program_id=_PROGRAM, entrypoints=frozenset())
    finally:
        monkeypatch.setenv(_KNOB, "false")
        reset_config()
    assert _DECLARED_COMMANDS_INSTRUCTION not in off["system_brief"]
    assert on["system_brief"] == off["system_brief"] + _DECLARED_COMMANDS_INSTRUCTION
    assert on["user_payload"] == off["user_payload"]
