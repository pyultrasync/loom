"""planner-standing-repo-constraints (default-on, PLANNER_REPO_CONSTRAINTS).

SIMULATION scenario 5 (planner substrate). Hermetic: round 4's approved plan is a committed
fixture; a fake transport re-emits it for the PLANNER and approves for the PLAN_REVIEWER;
constraint files live under tmp_path or the conftest-isolated state dir; no real CLI/model call.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from loom import switch_registry
from loom.config import Config, config, reset_config
from loom.core.events import (
	event_planner_repo_constraints_applied,
	event_planner_repo_constraints_skipped,
)
from loom.plan.contracts import ProgramBrief, ProgramPlan
from loom.plan.pipeline import run_planning
from loom.plan.repo_constraints import (
	RepoConstraintsRead,
	default_repo_constraints,
	read_repo_constraints,
)
from loom.plan.roles import build_planner

pytestmark = pytest.mark.unit

_FIX = Path(__file__).parent / "fixtures" / "greeter_r4"
_PLAN_PATH = _FIX / "approved_plan.json"
_KNOB = "PLANNER_REPO_CONSTRAINTS"
_R = "https://github.com/amiramir99/loom"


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


def _brief() -> ProgramBrief:
	orig = _r4().brief
	return orig.model_copy(update={"config_answers": {**orig.config_answers, "repo": _R}})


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


def _raising_reader(_brief: Any) -> RepoConstraintsRead:
	raise AssertionError("repo-constraints reader must not be called with the knob off")


def _run(reader: Any, brief: ProgramBrief) -> tuple[Any, _Transport, list[dict[str, Any]]]:
	spy: list[dict[str, Any]] = []
	transport = _Transport()
	out = run_planning(
		brief, transport, repo_constraints=reader, drift_lessons=lambda: "", ledger=spy.append,
	)
	return out, transport, spy


def _ours(spy: list[dict[str, Any]]) -> list[dict[str, Any]]:
	return [e for e in spy if str(e.get("kind", "")).startswith("planner_repo_constraints")]


def test_knob_default_on(monkeypatch: pytest.MonkeyPatch) -> None:
	"""SIMULATION scenario 5 (planner substrate): the knob is on by default (unset = True)."""
	monkeypatch.delenv(_KNOB, raising=False)
	reset_config()
	assert Config().planner_repo_constraints is True
	reset_config()


@pytest.mark.parametrize("raw", ["", "   ", "true", "TRUE", " on ", "1", "yes"])
def test_knob_reads_on(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
	"""SIMULATION scenario 5 (planner substrate): blank, whitespace and any non-off word
	read as on."""
	monkeypatch.setenv(_KNOB, raw)
	reset_config()
	assert Config().planner_repo_constraints is True
	reset_config()


@pytest.mark.parametrize("raw", ["false", "FALSE", " false ", "0", "no", "off", "Off"])
def test_knob_reads_off(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
	"""SIMULATION scenario 5 (planner substrate): an explicit false/0/no/off word (any case,
	surrounding whitespace ignored) reads as off."""
	monkeypatch.setenv(_KNOB, raw)
	reset_config()
	assert Config().planner_repo_constraints is False
	reset_config()


def test_knob_on_list_injected(knob_on: None) -> None:
	"""SIMULATION scenario 5 (planner substrate): knob on with a list on record appends the
	BINDING block carrying each constraint verbatim and emits one applied event."""
	constraints = ["Never edit pyproject.toml", "Keep the CLI seam single"]
	out, transport, spy = _run(
		lambda _b: RepoConstraintsRead(repo=_R, constraints=constraints), _brief())
	assert isinstance(out, ProgramPlan)
	payload = transport.planner_prompts()[0]["user_payload"]
	assert "STANDING REPOSITORY CONSTRAINTS (BINDING guidance" in payload
	for c in constraints:
		assert c in payload
	assert _ours(spy) == [
		{"kind": event_planner_repo_constraints_applied, "repo": _R, "count": 2}]


@pytest.mark.parametrize("content", [None, {"https://other/repo": ["x"]}, {_R: []}])
def test_knob_on_no_list_byte_identical_silent(
	knob_on: None, tmp_path: Path, content: Any,
) -> None:
	"""SIMULATION scenario 5 (planner substrate): no file, no key for the repo, or an empty
	list leaves the planner prompt byte-identical and writes no event."""
	path = tmp_path / "repo_constraints.json"
	if content is not None:
		path.write_text(json.dumps(content), encoding="utf-8")
	brief = _brief()
	_out, transport, spy = _run(lambda _b: read_repo_constraints(_R, path), brief)
	assert transport.planner_prompts()[0] == build_planner(brief, "", checkout_view="")
	assert _ours(spy) == []


@pytest.mark.parametrize(("text", "reason"), [
	("{not json", "repo_constraints_file_unreadable: JSONDecodeError"),
	('["a"]', "repo_constraints_file_not_object"),
	(json.dumps({_R: "not a list"}), "repo_constraints_entry_malformed"),
	(json.dumps({_R: ["ok", 3]}), "repo_constraints_entry_malformed"),
])
def test_knob_on_unreadable_one_skip_event(
	knob_on: None, tmp_path: Path, text: str, reason: str,
) -> None:
	"""SIMULATION scenario 5 (planner substrate): an unusable file emits exactly one typed
	skipped event and planning continues with the no-list prompt."""
	path = tmp_path / "repo_constraints.json"
	path.write_text(text, encoding="utf-8")
	brief = _brief()
	out, transport, spy = _run(lambda _b: read_repo_constraints(_R, path), brief)
	assert isinstance(out, ProgramPlan)
	ours = _ours(spy)
	assert len(ours) == 1
	assert ours[0]["kind"] == event_planner_repo_constraints_skipped
	assert ours[0]["reason"] == reason
	assert ours[0]["repo"] == _R
	assert transport.planner_prompts()[0] == build_planner(brief, "", checkout_view="")


def test_knob_off_inert_with_list_on_record(knob_off: None) -> None:
	"""SIMULATION scenario 5 (planner substrate): knob off never calls the reader, leaves
	the planner prompt byte-identical and writes no event."""
	brief = _brief()
	_out, transport, spy = _run(_raising_reader, brief)
	assert transport.planner_prompts()[0] == build_planner(brief, "", checkout_view="")
	assert _ours(spy) == []


def test_default_reader_reads_state_dir_by_brief_repo() -> None:
	"""SIMULATION scenario 5 (planner substrate): the production reader looks up the brief's
	repo id in <state dir>/repo_constraints.json."""
	path = Path(config().graph_checkpoint_path).parent / "repo_constraints.json"
	path.parent.mkdir(parents=True, exist_ok=True)
	path.write_text(json.dumps({_R: ["c1"]}), encoding="utf-8")
	try:
		assert default_repo_constraints(_brief()) == RepoConstraintsRead(repo=_R, constraints=["c1"])
	finally:
		path.unlink(missing_ok=True)


def test_default_reader_brief_without_repo() -> None:
	"""SIMULATION scenario 5 (planner substrate): a brief with no repo id is a typed skip."""
	orig = _r4().brief
	answers = {k: v for k, v in orig.config_answers.items() if k != "repo"}
	brief = orig.model_copy(update={"config_answers": answers})
	assert default_repo_constraints(brief).skip_reason == "brief_has_no_repo"


def test_switch_registered() -> None:
	"""SIMULATION scenario 5 (planner substrate): the knob is registered with its fire event."""
	record = switch_registry.SWITCH_REGISTRY["PLANNER_REPO_CONSTRAINTS"]
	assert record.fire_event == event_planner_repo_constraints_applied
