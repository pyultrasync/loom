"""drift-lesson-injected-into-planning-prompt — planning-stage drift-lesson injection.

SIMULATION nearest matrix row: scenario 5 (program/wave composition) — the planning
stage consumes cross-run drift-review lessons via the ``drift_lessons=`` seam of
``run_planning``; an empty record renders to "" and leaves the planner prompt
byte-identical to no injection. Hermetic: faked transport returns canned
ProgramPlan / PlanReviewVerdict JSON, ``drift_lessons`` and ``traps`` are injected,
no network, no filesystem beyond tmp_path.
"""

from __future__ import annotations

import pytest

from loom.plan.contracts import IssueSpec, PlanReviewVerdict, ProgramBrief, ProgramPlan
from loom.plan.drift_lessons import (
	DriftLesson,
	DriftLessonsLedger,
	default_drift_lessons,
	read_drift_lessons_tolerant,
	render_drift_lessons,
)
from loom.plan.pipeline import run_planning
from loom.plan.roles import build_planner

pytestmark = pytest.mark.unit


def _brief() -> ProgramBrief:
	return ProgramBrief(goal="ship X")


def _plan(brief: ProgramBrief) -> ProgramPlan:
	issue = IssueSpec(
		title="do the thing",
		need="do the thing",
		complexity="standard",
		model_hint="opus",
		priority="high",
		acceptance=["ruff"],
		estimate_pts=3,
		scope_tag="core",
	)
	return ProgramPlan(brief=brief, issues=[issue], edges=[], rationale="minimal")


def _traps(_ws: str) -> str:
	return ""


class _CapturingTransport:
	"""Pure-function transport: records every prompt, answers the PLAN_REVIEWER with
	a canned approving verdict and every other role with a canned valid plan."""

	def __init__(self, plan: ProgramPlan) -> None:
		self.captured: list[dict] = []
		self._plan_json = plan.model_dump_json()
		self._verdict_json = PlanReviewVerdict(approved=True).model_dump_json()

	def __call__(self, prompt: dict) -> str:
		self.captured.append(prompt)
		if "PLAN_REVIEWER" in prompt["system_brief"]:
			return self._verdict_json
		return self._plan_json


def test_render_empty_is_noop():
	"""Empty lesson list renders to "" — the structural no-op guarantee."""
	assert render_drift_lessons([]) == ""


def test_lesson_text_appears_in_planner_prompt():
	"""A rendered lesson block rides the planner prompt's user_payload verbatim."""
	block = render_drift_lessons(
		[DriftLesson(ts=1.0, slug="loom-abc", lesson="do not grep output")]
	)
	assert "do not grep output" in block
	brief = _brief()
	transport = _CapturingTransport(_plan(brief))
	out = run_planning(brief, transport, traps=_traps, drift_lessons=lambda: block)
	assert isinstance(out, ProgramPlan)
	assert transport.captured[0]["user_payload"].endswith(block)
	assert "do not grep output" in transport.captured[0]["user_payload"]


def test_empty_record_prompt_byte_identical():
	"""An empty record appends literally nothing: the captured planner prompt equals
	build_planner's output EXACTLY (string equality, not a substring heuristic)."""
	brief = _brief()
	transport = _CapturingTransport(_plan(brief))
	out = run_planning(brief, transport, traps=_traps, drift_lessons=lambda: "")
	assert isinstance(out, ProgramPlan)
	expected = build_planner(brief, "", traps=_traps)["user_payload"]
	assert transport.captured[0]["user_payload"] == expected


def test_tolerant_reader_round_trip(tmp_path):
	"""Ledger append -> tolerant read round-trips; a malformed row is skipped, a
	missing path reads as []; the production default seam is callable."""
	path = tmp_path / "drift_lessons.jsonl"
	ledger = DriftLessonsLedger(path, now=lambda: 1.0)
	ledger.append(slug="loom-abc", lesson="lesson one")
	rows = read_drift_lessons_tolerant(path)
	assert len(rows) == 1
	assert rows[0].ts == 1.0
	assert rows[0].slug == "loom-abc"
	assert rows[0].lesson == "lesson one"
	with path.open("a", encoding="utf-8") as fh:
		fh.write("not json\n")
	assert len(read_drift_lessons_tolerant(path)) == 1
	assert read_drift_lessons_tolerant(tmp_path / "missing.jsonl") == []
	assert callable(default_drift_lessons)
