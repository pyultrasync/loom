"""Battery authoring gate: behavior-not-text detector rejects source-grep scenarios.
Hermetic: the gate is a pure AST scan over scenario source strings; the wiring test
drives author_battery with a fake transport + verify seam under tmp_path. Offender/
compliant fixtures are shape-pinned to the captured program-3452da34 scenarios. No
network, no real model. SIMULATION scenario 5 (program-planner substrate).
"""
from __future__ import annotations

import json

import pytest

from loom.battery.authoring_gate import scan_scenario_source
from loom.battery.scenario import ScenarioResult
from loom.config import reset_config
from loom.plan.battery_author import AuthoringGateError, author_battery
from loom.plan.contracts import ProgramBrief, UseCase

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _command_evidence_off(monkeypatch):
    """Pin BATTERY_AUTHOR_REPORT_COMMAND_EVIDENCE off: these tests lock exact author event
    lists, and the switch is now default-on. SIMULATION scenario 5."""
    monkeypatch.setenv("BATTERY_AUTHOR_REPORT_COMMAND_EVIDENCE", "false")
    reset_config()
    yield
    reset_config()

_OFFENDER = (
    "from pathlib import Path\n"
    "from loom.battery.scenario import Scenario\n"
    "def _check(path):\n"
    "    for f in path.rglob('*.py'):\n"
    "        if 'battery_status' in f.read_text(errors='ignore'):\n"
    "            return True\n"
    "    for f in path.rglob('*.html'):\n"
    "        f.read_text(errors='ignore')\n"
    "    return False\n"
    "SCENARIO = Scenario(program_id='p', scenario_id='s', theme='t', check=_check)\n"
)

_COMPLIANT = (
    "import subprocess, sys\n"
    "from loom.battery.scenario import Scenario\n"
    "def _check(path):\n"
    "    r = subprocess.run([sys.executable, '-m', 'loom.plan', 'status', '--help'],\n"
    "                       capture_output=True, text=True, cwd=str(path))\n"
    "    return r.returncode == 0 and '--program' in r.stdout\n"
    "SCENARIO = Scenario(program_id='p', scenario_id='s', theme='t', check=_check)\n"
)

_MIXED = (
    "import subprocess, sys\n"
    "from loom.battery.scenario import Scenario\n"
    "def _check(path):\n"
    "    subprocess.run([sys.executable, '-m', 'loom.plan', 'status'], cwd=str(path))\n"
    "    for f in path.rglob('*.py'):\n"
    "        if 'status' in f.read_text(errors='ignore'):\n"
    "            return True\n"
    "    return False\n"
    "SCENARIO = Scenario(program_id='p', scenario_id='s', theme='t', check=_check)\n"
)

_DEGENERATE = (
    "from loom.battery.scenario import Scenario\n"
    "SCENARIO = Scenario(program_id='p', scenario_id='s', theme='t', "
    "check=lambda path: (path / 'loom').is_dir())\n"
)


def test_gate_rejects_pure_source_grep_offender():
    """Criterion 1: the captured token-pinning shape (rglob *.py/*.html + read_text, no
    entrypoint) is rejected. SIMULATION scenario 5."""
    verdict = scan_scenario_source(_OFFENDER)
    assert verdict.ok is False
    assert "without executing a target entrypoint" in verdict.reason


def test_gate_passes_subprocess_behavior_scenario():
    """Criterion 2: a subprocess CLI scenario asserting on stdout/exit code passes.
    SIMULATION scenario 5."""
    assert scan_scenario_source(_COMPLIANT).ok is True


def test_gate_passes_mixed_subprocess_and_grep_bound():
    """Bounded detector: any executed entrypoint exempts the module (plan out_of_scope:
    no general static-analysis engine). SIMULATION scenario 5."""
    assert scan_scenario_source(_MIXED).ok is True


def test_gate_passes_degenerate_no_file_reads():
    """Risk note: a scenario that reads no source files at all passes. SIM scenario 5."""
    assert scan_scenario_source(_DEGENERATE).ok is True


def test_gate_passes_unparseable_source():
    """A non-parseable scenario is not this gate's concern (ok); red-verify import
    handles broken modules. SIMULATION scenario 5."""
    assert scan_scenario_source("def _check(path:\n").ok is True


def _uc(i):
    return UseCase(id=f"uc{i}", actor="operator", scenario=f"do {i}",
                   expected_outcome=f"observable {i}")


def test_author_battery_blocks_source_grep_scenario(tmp_path):
    """grounding-gate-bounded-reauthor-round: a PERSISTENT source-grep scenario is fed
    back for BATTERY_GROUNDING_REAUTHOR_MAX bounded re-author rounds (one typed event
    each) then ESCALATES loud with AuthoringGateError naming file + use-case; the
    red-verifier is never reached. SIMULATION scenario 5."""
    from loom.core.events import event_grounding_gate_reauthor

    body = json.dumps({"use_case_id": "uc1", "scenario_id": "s", "theme": "t",
                       "module_source": _OFFENDER})
    verified = []
    events = []

    def _verify(path, checkout):
        verified.append(path)
        return ScenarioResult(program_id="p", scenario_id="s", theme="t", status="red")

    brief = ProgramBrief(goal="g", use_cases=[_uc(1)])
    with pytest.raises(AuthoringGateError) as exc:
        author_battery(brief, "prog", lambda prompt: body,
                       checkout_path=tmp_path, battery_root=tmp_path / "battery",
                       verify=_verify, emit=lambda k, d: events.append((k, d)))
    assert "scenario_01_uc1.py" in str(exc.value)
    assert "uc1" in str(exc.value)
    assert verified == []                                   # red-verify never reached
    assert events and all(k == event_grounding_gate_reauthor for k, _ in events)
