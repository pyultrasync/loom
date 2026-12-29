"""battery-scenario-red-command-evidence: a scenario check may return ScenarioOutcome
(passed, exit_code, output) so a RED completion battery carries the failing command's exit
code and captured output in its red_status.jsonl row and its program_completion_battery_red
event; bare-bool and green shapes stay key-for-key unchanged. Behind the DARK
BATTERY_AUTHOR_REPORT_COMMAND_EVIDENCE knob the battery author prompt asks for that shape
and emits one typed event. Hermetic: tmp_path battery roots/ledgers, a real local python
subprocess for the real error text, spy transport + spy emit, fake red verifier, no network.
SIMULATION program-execution matrix: P-EXEC; nearest planner row: scenario 5.
"""
from __future__ import annotations

import json
from contextlib import contextmanager

import pytest

from loom.battery.__main__ import run_program
from loom.battery.scenario import (
    COMMAND_OUTPUT_MAX,
    Scenario,
    ScenarioOutcome,
    ScenarioResult,
    record_red_status,
    run_scenario,
)
from loom.config import Config, reset_config
from loom.core.events import (
    EventLedger,
    event_battery_author_command_evidence_requested,
    event_program_completion_battery_red,
)
from loom.plan.battery_author import (
    _COMMAND_EVIDENCE_INSTRUCTION,
    SCENARIO_FILE_CONTRACT,
    _author_prompt,
    author_battery,
)
from loom.plan.contracts import ProgramBrief, UseCase
from loom.programs.completion_on_idle import _run_worker

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _declared_commands_gate_off(monkeypatch):
    """BATTERY_DECLARED_COMMANDS_GATE is default-on; these scenarios declare no commands,
    so the gate is pinned off here (its on behaviour: test_battery_declared_commands.py)."""
    monkeypatch.setenv("BATTERY_DECLARED_COMMANDS_GATE", "false")
    reset_config()
    yield
    reset_config()

_KNOB = "BATTERY_AUTHOR_REPORT_COMMAND_EVIDENCE"

_BASE_ROW_KEYS = {"program_id", "scenario_id", "theme", "status", "detail",
                  "schema_version"}

_FAILING_CHECK = (
    "def _check(path):\n"
    "    proc = subprocess.run([sys.executable, '-c', 'import loom_no_such_module_b60'],\n"
    "                          capture_output=True)\n"
    "    return ScenarioOutcome(passed=proc.returncode == 0, exit_code=proc.returncode,\n"
    "                           output=proc.stderr)\n"
)


@pytest.fixture
def switch_on(monkeypatch):
    monkeypatch.setenv(_KNOB, "true")
    reset_config()
    yield
    reset_config()


@pytest.fixture
def switch_off(monkeypatch):
    monkeypatch.setenv(_KNOB, "false")
    monkeypatch.setenv("BATTERY_DECLARED_COMMAND_RUNNER", "false")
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


def _spy_transport(prompts):
    source = _scenario_src("prog", "uc1")

    def _t(prompt):
        prompts.append(prompt)
        return _json_for("uc1", source)
    return _t


def _author(checkout, events):
    brief = ProgramBrief(goal="g", use_cases=[_uc(1)])
    return author_battery(
        brief, "prog", _spy_transport([]),
        checkout_path=checkout, battery_root=checkout / "battery", verify=_red,
        emit=lambda k, d: events.append((k, d)))


def _run_completion(tmp_path, scenario_source):
    """Drive the real completion worker with the real run_program over one scenario."""
    root = tmp_path / "battery"
    (root / "bat").mkdir(parents=True)
    (root / "bat" / "scenario_01_uc-1.py").write_text(scenario_source, encoding="utf-8")
    co = tmp_path / "co"
    co.mkdir()

    @contextmanager
    def _checkout(_repo_url, _user_id):
        yield co

    ledger = EventLedger(tmp_path / "events.jsonl")
    outcome = _run_worker(
        ledger=ledger, pid="p", name="bat", repo_url="/r", user_id="u",
        declared=["uc-1"], state_dir=tmp_path / "state", proof_dir=tmp_path / "proofs",
        battery_root=root, checkout=_checkout, run_battery=run_program,
        head_sha=lambda _p: "sha1", now=lambda: 0.0)
    lines = (root / "bat" / "red_status.jsonl").read_text(encoding="utf-8").splitlines()
    rows = [json.loads(line) for line in lines if line.strip()]
    reds = [e for e in ledger.read() if e["kind"] == event_program_completion_battery_red]
    return outcome, rows, reds


def _scenario(check):
    return Scenario(program_id="p", scenario_id="s1", theme="t", check=check)


def test_failing_command_evidence_in_record_and_event(tmp_path):
    """A real failing command's exit code and stderr reach the red_status.jsonl row and
    the single program_completion_battery_red event. SIMULATION P-EXEC."""
    src = ("import subprocess\nimport sys\n"
           "from loom.battery.scenario import Scenario, ScenarioOutcome\n"
           + _FAILING_CHECK +
           "SCENARIO = Scenario(program_id='p', scenario_id='uc-1', theme='t', "
           "check=_check)\n")
    outcome, rows, reds = _run_completion(tmp_path, src)
    assert outcome == "red"
    assert len(rows) == 1
    row = rows[0]
    assert row["exit_code"] == 1
    assert "No module named 'loom_no_such_module_b60'" in row["output"]
    assert len(reds) == 1
    assert reds[0]["detail"]["evidence"] == {
        "uc-1": {"exit_code": 1, "output": row["output"]}}


def test_bare_bool_red_shape_unchanged(tmp_path):
    """A bare-bool red keeps the exact prior row and event key sets. SIMULATION P-EXEC."""
    outcome, rows, reds = _run_completion(tmp_path, _scenario_src("p", "uc-1"))
    assert outcome == "red"
    assert len(rows) == 1 and set(rows[0]) == _BASE_ROW_KEYS
    assert len(reds) == 1
    assert set(reds[0]["detail"]) == {"program_id", "battery", "sha", "red", "green",
                                      "total"}


@pytest.mark.parametrize("check", [
    lambda _p: True,
    lambda _p: ScenarioOutcome(passed=True, exit_code=0, output="ok"),
])
def test_green_record_unchanged(tmp_path, check):
    """Green never carries evidence: result and recorded row are unchanged.
    SIMULATION P-EXEC."""
    result = run_scenario(_scenario(check), checkout_path=tmp_path)
    assert result == ScenarioResult(program_id="p", scenario_id="s1", theme="t",
                                    status="green", detail="")
    ledger = record_red_status(result, battery_dir=tmp_path / "bat")
    row = json.loads(ledger.read_text(encoding="utf-8").splitlines()[0])
    assert set(row) == _BASE_ROW_KEYS
    assert row["detail"] == ""


def test_output_bounded_tail_preserving(tmp_path):
    """Output is bounded to its last COMMAND_OUTPUT_MAX chars; bytes decode with
    replacement. SIMULATION P-EXEC."""
    long_out = ScenarioOutcome(passed=False, exit_code=2, output="x" * 5000 + "TAIL")
    result = run_scenario(_scenario(lambda _p: long_out), checkout_path=tmp_path)
    assert COMMAND_OUTPUT_MAX == 2000
    assert len(result.output) == COMMAND_OUTPUT_MAX
    assert result.output.endswith("TAIL")
    raw = ScenarioOutcome(passed=False, exit_code=2, output=b"\xff" + b"No module named z")
    result = run_scenario(_scenario(lambda _p: raw), checkout_path=tmp_path)
    assert "�" in result.output
    assert result.output.endswith("No module named z")


def test_outcome_false_is_red(tmp_path):
    """ScenarioOutcome(passed=False) is RED (never dataclass truthiness) and its row
    omits the empty evidence keys. SIMULATION P-EXEC."""
    result = run_scenario(_scenario(lambda _p: ScenarioOutcome(passed=False)),
                          checkout_path=tmp_path)
    assert result.status == "red"
    assert result.exit_code is None
    assert result.output == ""
    ledger = record_red_status(result, battery_dir=tmp_path / "bat")
    row = json.loads(ledger.read_text(encoding="utf-8").splitlines()[0])
    assert "exit_code" not in row and "output" not in row


def test_setting_default_on(monkeypatch):
    """The knob is default-on: unset or blank resolves to True; an explicit
    false/0/no/off resolves to False. SIMULATION scenario 5."""
    monkeypatch.delenv(_KNOB, raising=False)
    assert Config().battery_author_report_command_evidence is True
    monkeypatch.setenv(_KNOB, "")
    assert Config().battery_author_report_command_evidence is True
    for token in ("false", "0", "no", "off", " OFF "):
        monkeypatch.setenv(_KNOB, token)
        assert Config().battery_author_report_command_evidence is False, token


def _render():
    return _author_prompt(_uc(1), program_id="prog", entrypoints=frozenset({"pkg"}))


def test_setting_off_prompt_regression_lock(monkeypatch, switch_off):
    """Knob='false' and knob='off' render byte-identical prompts with no evidence
    instruction (the pre-flip prompt). SIMULATION scenario 5."""
    unset = _render()
    monkeypatch.setenv(_KNOB, "off")
    reset_config()
    explicit = _render()
    assert unset == explicit
    assert unset["system_brief"] == (
        "You are the BATTERY SCENARIO AUTHOR. Turn ONE acceptance use case into one "
        "executable battery scenario file whose check encodes the use case's expected "
        "observable outcome.\n\n" + SCENARIO_FILE_CONTRACT)
    assert _COMMAND_EVIDENCE_INSTRUCTION not in unset["system_brief"]


def test_setting_on_prompt_carries_instruction(monkeypatch, switch_off):
    """Knob on appends exactly the evidence instruction to system_brief; user_payload is
    identical. SIMULATION scenario 5."""
    off = _render()
    monkeypatch.setenv(_KNOB, "true")
    reset_config()
    on = _render()
    assert on["system_brief"] == off["system_brief"] + _COMMAND_EVIDENCE_INSTRUCTION
    assert on["user_payload"] == off["user_payload"]
    assert "ScenarioOutcome" in on["system_brief"]
    assert "exit_code" in on["system_brief"]


def test_setting_resolution_emits_typed_event(tmp_path, monkeypatch, switch_off):
    """Knob on: exactly one typed evidence-requested event per authoring call; off: none.
    SIMULATION scenario 5."""
    off_dir = tmp_path / "off"
    off_dir.mkdir()
    off_events = []
    _author(off_dir, off_events)
    assert [k for k, _ in off_events
            if k == event_battery_author_command_evidence_requested] == []

    monkeypatch.setenv(_KNOB, "true")
    reset_config()
    on_dir = tmp_path / "on"
    on_dir.mkdir()
    on_events = []
    _author(on_dir, on_events)
    assert [(k, d) for k, d in on_events
            if k == event_battery_author_command_evidence_requested] == [
        (event_battery_author_command_evidence_requested,
         {"program_id": "prog", "use_case_count": 1})]


def test_setting_unset_prompt_carries_instruction(monkeypatch, switch_off):
    """Knob unset (default-on) appends exactly the evidence instruction to system_brief.
    SIMULATION scenario 5."""
    off = _render()
    monkeypatch.delenv(_KNOB, raising=False)
    reset_config()
    on = _render()
    assert on["system_brief"] == off["system_brief"] + _COMMAND_EVIDENCE_INSTRUCTION
    assert on["user_payload"] == off["user_payload"]


def test_setting_unset_emits_typed_event(tmp_path, monkeypatch, switch_off):
    """Knob unset (default-on): exactly one typed evidence-requested event per authoring
    call. SIMULATION scenario 5."""
    monkeypatch.delenv(_KNOB, raising=False)
    reset_config()
    events = []
    _author(tmp_path, events)
    assert [(k, d) for k, d in events
            if k == event_battery_author_command_evidence_requested] == [
        (event_battery_author_command_evidence_requested,
         {"program_id": "prog", "use_case_count": 1})]
