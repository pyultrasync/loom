"""plan-check-recorded-battery-commands (DARK, PLAN_CHECK_RECORDED_COMMANDS).

SIMULATION scenario 5 (planner substrate). Hermetic: round 4's approved plan and its
recorded battery commands are committed fixtures; a fake transport re-emits the r4 plan
for the PLANNER and approves for the PLAN_REVIEWER; no real CLI/model call.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from loom.config import Config, reset_config
from loom.core.events import (
	event_plan_recorded_commands_bound,
	event_plan_recorded_commands_skipped,
)
from loom.plan.contracts import ProgramPlan, UseCase
from loom.plan.pipeline import (
	PlanEscalation,
	_validation_findings,
	run_planning,
	validate_plan,
)
from loom.plan.recorded_commands import (
	BindingRecordedCommands,
	RecordedCommandsRead,
	read_recorded_commands,
)
from loom.plan.roles import build_planner

pytestmark = pytest.mark.unit

_FIX = Path(__file__).parent / "fixtures" / "greeter_r4"
_PLAN_PATH = _FIX / "approved_plan.json"
_RECORD_PATH = _FIX / "declared_commands_recorded.jsonl"
_PROGRAM = "eval-greeter-cli-r4"
_EXPECTED = {"uc-greet-default": ["greet Ada"], "uc-greet-shout": ["greet Ada --shout"]}
_KNOB = "PLAN_CHECK_RECORDED_COMMANDS"


@pytest.fixture
def knob_off(monkeypatch: pytest.MonkeyPatch):
	monkeypatch.setenv(_KNOB, "false")
	reset_config()
	yield
	reset_config()


@pytest.fixture
def knob_on(monkeypatch: pytest.MonkeyPatch):
	monkeypatch.setenv(_KNOB, "true")
	reset_config()
	yield
	reset_config()


def _r4() -> ProgramPlan:
	return ProgramPlan.model_validate_json(_PLAN_PATH.read_text(encoding="utf-8"))


class _Transport:
	"""Re-emits the r4 plan for the PLANNER, approves for the reviewer; records prompts."""

	def __init__(self) -> None:
		self.prompts: list[dict[str, str]] = []
		self._plan_json = _PLAN_PATH.read_text(encoding="utf-8")

	def __call__(self, prompt: dict[str, str]) -> str:
		self.prompts.append(prompt)
		if prompt["system_brief"].startswith("You are the PLANNER"):
			return self._plan_json
		return '{"approved": true, "findings": []}'

	def planner_prompts(self) -> list[dict[str, str]]:
		return [p for p in self.prompts if p["system_brief"].startswith("You are the PLANNER")]


def _raising_reader(_brief: Any) -> RecordedCommandsRead:
	raise AssertionError("recorded-commands reader must not be called with the knob off")


def _run(reader: Any, brief: Any = None) -> tuple[Any, _Transport, list[dict[str, Any]]]:
	spy: list[dict[str, Any]] = []
	transport = _Transport()
	out = run_planning(
		brief if brief is not None else _r4().brief, transport,
		recorded_commands=reader, drift_lessons=lambda: "", ledger=spy.append,
	)
	return out, transport, spy


def test_knob_default_on(monkeypatch: pytest.MonkeyPatch) -> None:
	"""SIMULATION scenario 5 (planner substrate): unset or blank reads on; each explicit
	off word reads off."""
	monkeypatch.delenv(_KNOB, raising=False)
	assert Config().plan_check_recorded_commands is True
	monkeypatch.setenv(_KNOB, "")
	assert Config().plan_check_recorded_commands is True
	for word in ("false", "0", "no", "off", "OFF"):
		monkeypatch.setenv(_KNOB, word)
		assert Config().plan_check_recorded_commands is False, word


def test_knob_unset_checks_recorded_commands(monkeypatch: pytest.MonkeyPatch) -> None:
	"""SIMULATION scenario 5 (planner substrate): with the knob unset the recorded commands
	are bound into the planner input and the r4 plan lacking them is refused."""
	monkeypatch.delenv(_KNOB, raising=False)
	reset_config()
	out, transport, spy = _run(lambda _b: read_recorded_commands(_PROGRAM, _RECORD_PATH))
	segment = BindingRecordedCommands(use_cases=_EXPECTED).model_dump_json()
	assert segment in transport.planner_prompts()[0]["user_payload"]
	assert [e["use_case_ids"] for e in spy if e.get("kind") == event_plan_recorded_commands_bound] \
		== [["uc-greet-default", "uc-greet-shout"]]
	assert isinstance(out, PlanEscalation)
	assert out.reason == "review_rejected"


def test_knob_off_r4_inert(knob_off: None) -> None:
	"""SIMULATION scenario 5 (planner substrate): knob off never calls the reader, emits
	no plan_recorded_commands_* event and leaves validation verdicts untouched."""
	out, _t, spy = _run(_raising_reader)
	assert isinstance(out, ProgramPlan)
	assert not [e for e in spy if str(e.get("kind", "")).startswith("plan_recorded_commands")]
	assert validate_plan(_r4()).recorded_command_findings == []


def test_knob_off_planner_input_byte_identical(knob_off: None) -> None:
	"""SIMULATION scenario 5 (planner substrate): knob off, the first PLANNER prompt is
	byte-identical to build_planner's output."""
	r4 = _r4()
	_out, transport, _spy = _run(_raising_reader, r4.brief)
	assert transport.planner_prompts()[0] == build_planner(r4.brief, "", checkout_view="")


def test_read_r4_record() -> None:
	"""SIMULATION scenario 5 (planner substrate): the r4 recorded rows read back exactly."""
	read = read_recorded_commands(_PROGRAM, _RECORD_PATH)
	assert read.skip_reason is None
	assert read.commands == _EXPECTED


def test_knob_on_r4_refused() -> None:
	"""SIMULATION scenario 5 (planner substrate): round 4's approved plan lacks both
	recorded commands verbatim, so the deterministic check refuses it with two HIGHs."""
	v = validate_plan(_r4(), _EXPECTED)
	assert v.ok is False
	assert len(v.recorded_command_findings) == 2
	assert all(f.severity == "HIGH" for f in v.recorded_command_findings)
	first, second = (f.text for f in v.recorded_command_findings)
	assert "uc-greet-default" in first and "'greet Ada'" in first
	assert "uc-greet-shout" in second and "'greet Ada --shout'" in second
	rendered = _validation_findings(v)
	for f in v.recorded_command_findings:
		assert f"[HIGH] {f.text}" in rendered


def test_verbatim_acceptance_passes() -> None:
	"""SIMULATION scenario 5 (planner substrate): verbatim commands in acceptance pass."""
	plan = _r4()
	plan.issues[0].acceptance.extend([
		"Running `greet Ada` prints Hello, Ada!",
		"Running `greet Ada --shout` prints HELLO, ADA!",
	])
	assert validate_plan(plan, _EXPECTED).recorded_command_findings == []


def test_single_char_difference_refused() -> None:
	"""SIMULATION scenario 5 (planner substrate): exact substring only — one changed
	character is a miss."""
	plan = _r4()
	plan.issues[0].acceptance.append("Running `greet Adb` prints Hello, Adb!")
	findings = validate_plan(plan, {"uc-greet-default": ["greet Ada"]}).recorded_command_findings
	assert len(findings) == 1
	assert findings[0].severity == "HIGH"
	assert "'greet Ada'" in findings[0].text


def test_absent_and_unreadable_record(tmp_path: Path, knob_on: None) -> None:
	"""SIMULATION scenario 5 (planner substrate): absent/unreadable record reads carry a
	typed skip reason; knob on, run_planning emits it and binds no planner block."""
	absent = read_recorded_commands(_PROGRAM, tmp_path / "missing.jsonl")
	assert absent.skip_reason == "recorded_battery_ledger_absent"
	bad = tmp_path / "bad.jsonl"
	bad.write_text("not json\n", encoding="utf-8")
	assert read_recorded_commands(_PROGRAM, bad).skip_reason.startswith(
		"recorded_battery_ledger_unreadable")
	_out, transport, spy = _run(lambda _b: absent)
	skipped = [e for e in spy if e.get("kind") == event_plan_recorded_commands_skipped]
	assert [e["reason"] for e in skipped] == ["recorded_battery_ledger_absent"]
	assert "RECORDED BATTERY COMMANDS" not in transport.planner_prompts()[0]["user_payload"]


def test_knob_on_planner_input_binding(knob_on: None) -> None:
	"""SIMULATION scenario 5 (planner substrate): knob on, the recorded commands ride the
	planner input as typed binding JSON; the r4 plan (re-emitted every round) escalates
	review_rejected carrying both missing commands."""
	out, transport, spy = _run(lambda _b: read_recorded_commands(_PROGRAM, _RECORD_PATH))
	payload = transport.planner_prompts()[0]["user_payload"]
	segment = BindingRecordedCommands(use_cases=_EXPECTED).model_dump_json()
	assert segment in payload
	parsed = json.loads(segment)
	assert parsed["binding"] is True
	assert parsed["use_cases"] == _EXPECTED
	bound = [e for e in spy if e.get("kind") == event_plan_recorded_commands_bound]
	assert [e["use_case_ids"] for e in bound] == [["uc-greet-default", "uc-greet-shout"]]
	assert isinstance(out, PlanEscalation)
	assert out.reason == "review_rejected"
	joined = "\n".join(out.findings)
	assert "'greet Ada'" in joined and "'greet Ada --shout'" in joined


def test_use_case_without_record_skipped(knob_on: None) -> None:
	"""SIMULATION scenario 5 (planner substrate): a brief use case with no recorded row
	emits a typed skipped event naming it."""
	brief = _r4().brief.model_copy(deep=True)
	brief.use_cases.append(UseCase(
		id="uc-extra", actor="user", scenario="runs greet", expected_outcome="prints usage",
	))
	_out, _t, spy = _run(lambda _b: read_recorded_commands(_PROGRAM, _RECORD_PATH), brief)
	skipped = [e for e in spy if e.get("kind") == event_plan_recorded_commands_skipped]
	assert {"kind": event_plan_recorded_commands_skipped,
			"reason": "no_recorded_commands_for_use_case",
			"use_case_ids": ["uc-extra"]} in skipped
