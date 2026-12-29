"""battery-author-constraints-and-siblings: every battery author prompt states the brief's
constraints verbatim and the test selectors the other scenarios already bind. Hermetic:
tmp_path checkouts, scripted fake transport + spy emit (never the real ledger), fake
verifier, no network. SIMULATION scenario 5 (the program-planner substrate).
"""
from __future__ import annotations

import json
import re

import pytest

from loom.battery.scenario import ScenarioResult
from loom.config import reset_config
from loom.core.events import event_battery_existing_selector_unreadable
from loom.plan.battery_author import _source_test_selectors, author_battery
from loom.plan.contracts import ProgramBrief, UseCase

pytestmark = pytest.mark.unit

_KNOBS = (
    "BATTERY_LIBRARY_TEST_BINDING",
    "BATTERY_DECLARED_COMMANDS_GATE",
    "BATTERY_DECLARED_COMMAND_RUNNER",
    "BATTERY_AUTHOR_REPORT_COMMAND_EVIDENCE",
)
_CONSTRAINTS = ["Python standard library only", "One module plus one test file"]
_CONSTRAINTS_HEADING = "BRIEF CONSTRAINTS"
_SIBLINGS_HEADING = "TEST SELECTORS ALREADY BOUND"
_REUSE_LINE = "already listed above"
_S1, _S2, _S3 = (f"tests/test_{n}.py::test_{n}" for n in (1, 2, 3))
_NEW = "tests/test_new.py::test_new"


@pytest.fixture(autouse=True)
def _default_knobs(monkeypatch):
    for knob in _KNOBS:
        monkeypatch.delenv(knob, raising=False)
    reset_config()
    yield
    reset_config()


def _module(uc_id, check, program="prog"):
    return ("from pathlib import Path\n"
            "from loom.battery.command_runner import run_declared_command\n"
            "from loom.battery.scenario import Scenario\n"
            f"SCENARIO = Scenario(program_id={program!r}, scenario_id={uc_id!r}, theme='t', "
            f"check=lambda path: {check})\n")


def _src(uc_id, selector, program="prog"):
    return _module(uc_id, f"run_declared_command(path, 'pytest', {selector!r}).returncode == 0",
                   program)


def _run(tmp_path, *, on_disk=None, selectors=None, library=True, constraints=_CONSTRAINTS,
         statuses=()):
    """Author uc1..uc3; returns (authored use-case ids, user_payloads, events, paths).
    `on_disk` maps n -> pre-written source, `selectors` overrides the replies' selectors and
    `statuses` scripts the first verdicts (red once exhausted)."""
    (tmp_path / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\ntestpaths = ["tests"]\n', encoding="utf-8")
    battery_dir = tmp_path / "battery" / "prog"
    for n, source in (on_disk or {}).items():
        battery_dir.mkdir(parents=True, exist_ok=True)
        (battery_dir / f"scenario_{n:02d}_uc{n}.py").write_text(source, encoding="utf-8")
    replies = {"uc1": _S1, "uc2": _S2, "uc3": _S3, **(selectors or {})}
    verdicts = iter(statuses)
    asked, payloads, events = [], [], []

    def _transport(prompt):
        payload = prompt["user_payload"]
        uc_id = re.search(r'"id":"(uc\d)"', payload).group(1)
        asked.append(uc_id)
        payloads.append(payload)
        return json.dumps({"use_case_id": uc_id, "scenario_id": uc_id, "theme": "t",
                           "module_source": _src(uc_id, replies[uc_id]),
                           "declared_commands": [f"pytest {replies[uc_id]}"]})

    def _verify(_path, _checkout):
        return ScenarioResult(program_id="prog", scenario_id="s", theme="t",
                              status=next(verdicts, "red"), detail="d")

    brief = ProgramBrief(
        goal="g", constraints=constraints, library_deliverable=library,
        use_cases=[UseCase(id=f"uc{n}", actor="operator", scenario=f"do {n}",
                           expected_outcome=f"observable {n}") for n in (1, 2, 3)])
    paths = author_battery(brief, "prog", _transport, checkout_path=tmp_path,
                           battery_root=tmp_path / "battery", verify=_verify,
                           emit=lambda kind, detail: events.append((kind, detail)))
    return asked, payloads, events, paths


def _listed(payload):
    """The sibling selectors a prompt lists, in order."""
    return re.findall(r"^- (\S+) \(use case 'uc\d'\)$", payload, flags=re.MULTILINE)


def _has_constraints(payload):
    return all(f"\n- {c}\n" in payload for c in _CONSTRAINTS)


def test_fresh_library_prompts_carry_constraints_and_earlier_selectors(tmp_path):
    """Each fresh prompt states every constraint verbatim and the selectors bound so far.
    SIMULATION scenario 5."""
    asked, payloads, _events, _paths = _run(tmp_path)
    assert asked == ["uc1", "uc2", "uc3"]
    assert all(_has_constraints(p) for p in payloads)
    assert [_listed(p) for p in payloads] == [[], [_S1], [_S1, _S2]]
    assert [_SIBLINGS_HEADING in p for p in payloads] == [False, True, True]
    assert [_REUSE_LINE in p for p in payloads] == [False, True, True]


def test_reused_files_on_disk_are_listed_for_the_missing_scenario(tmp_path):
    """Non-library battery: only the absent scenario is authored and it lists both reused
    ones. SIMULATION scenario 5."""
    asked, payloads, _events, _paths = _run(
        tmp_path, library=False, on_disk={1: _src("uc1", _S1), 3: _src("uc3", _S3)})
    assert asked == ["uc2"]
    assert _has_constraints(payloads[0])
    assert _listed(payloads[0]) == [_S1, _S3]


def test_rebound_selector_replaces_the_on_disk_one(tmp_path):
    """Library re-authoring: once uc1 is re-bound, later prompts list its new selector and
    never its old one. SIMULATION scenario 5."""
    asked, payloads, _events, _paths = _run(
        tmp_path, selectors={"uc1": _NEW},
        on_disk={1: _src("uc1", _S1), 2: _src("uc2", _S2), 3: _src("uc3", _S3)})
    assert asked == ["uc1", "uc2", "uc3"]
    assert [[s for s in _listed(p) if s != _NEW] for p in payloads] == [[_S2, _S3], [_S3], [_S2]]
    assert [_NEW in p for p in payloads] == [False, True, True]


def test_red_gate_reauthor_prompt_keeps_context(tmp_path, monkeypatch):
    """The red-gate re-author prompt states the constraints and the other scenarios'
    selectors, never its own. SIMULATION scenario 5."""
    monkeypatch.setenv("BATTERY_RED_REAUTHOR_MAX", "1")
    reset_config()
    asked, payloads, _events, _paths = _run(tmp_path, statuses=["green"])
    assert asked == ["uc1", "uc2", "uc3", "uc1"]
    assert "RED-GREEN REPAIR" in payloads[3]
    assert _has_constraints(payloads[3])
    assert _listed(payloads[3]) == [_S2, _S3]
    assert _S1 not in payloads[3]


def test_grounding_reauthor_prompt_keeps_context(tmp_path):
    """The grounding re-author prompt of a reused source-reading scenario states the
    constraints and the other scenarios' selectors. SIMULATION scenario 5."""
    source = _module("uc2", "any('x' in f.read_text() for f in Path(path).glob('*.py'))")
    _asked, payloads, _events, _paths = _run(tmp_path, library=False, on_disk={2: source})
    repairs = [p for p in payloads if "GROUNDING REPAIR" in p]
    assert len(repairs) == 1
    assert _has_constraints(repairs[0])
    assert _listed(repairs[0]) == [_S1, _S3]


@pytest.mark.parametrize("constraints", [[], ["  "]])
def test_empty_constraints_state_nothing(tmp_path, constraints):
    """No constraint to state: no constraints heading and no reuse line in any prompt.
    SIMULATION scenario 5."""
    _asked, payloads, _events, paths = _run(tmp_path, constraints=constraints)
    assert len(paths) == len(payloads) == 3
    assert not [p for p in payloads if _CONSTRAINTS_HEADING in p or _REUSE_LINE in p]
    assert _SIBLINGS_HEADING not in payloads[0]


def test_foreign_file_ignored_and_unreadable_selector_is_typed(tmp_path):
    """A file owned by another program is not a sibling; this program's file with no readable
    selector emits exactly one typed event. SIMULATION scenario 5."""
    _asked, payloads, events, _paths = _run(
        tmp_path, on_disk={2: _src("uc2", _S2, program="other"), 3: _module("uc3", "False")})
    assert _listed(payloads[0]) == []
    assert _SIBLINGS_HEADING not in payloads[0]
    assert [d for k, d in events if k == event_battery_existing_selector_unreadable] == [{
        "program_id": "prog", "scenario_file": "scenario_03_uc3.py", "use_case_id": "uc3",
        "reason": "no_statically_readable_test_selector",
    }]


@pytest.mark.parametrize(("source", "expected"), [
    (f"run_declared_command(path, 'pytest', '{_S1}')\n", [_S1]),
    (f"SEL = '{_S1}'\nsubprocess.run([sys.executable, '-m', 'pytest', SEL])\n", [_S1]),
    (f"def check(path):\n    sel = '{_S1}'\n    return subprocess.run(('pytest', sel))\n", [_S1]),
    ("subprocess.run(['pytest', '-k', 'tests/a.py', unknown])\n", []),
    (f"subprocess.run(['greet', '{_S1}'])\n", []),
    ("def broken(:\n", []),
], ids=["runner-call", "list-module-constant", "tuple-local-constant", "k-value-unresolved",
        "non-pytest", "unparseable"])
def test_source_test_selectors(source, expected):
    """The static scan reads selectors from runner calls and argv literals only, and yields
    nothing it cannot resolve. SIMULATION scenario 5."""
    assert _source_test_selectors(source) == expected
