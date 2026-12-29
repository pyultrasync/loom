"""drift-lesson-prompt-cap — the planning prompt renders only the newest lessons.

SIMULATION nearest matrix row: scenario 5 (program/wave composition) — the drift-lesson
planning seam (``drift_lessons=`` of ``run_planning``). Only the newest
DRIFT_LESSONS_PROMPT_CAP lessons, in ledger append order, reach the planner prompt;
the tolerant reader stays uncapped; an empty or absent ledger leaves the planner prompt
byte-identical to build_planner. Hermetic: faked transport, tmp_path ledgers, no network.
"""

from __future__ import annotations

import pytest

from loom.plan.contracts import IssueSpec, PlanReviewVerdict, ProgramBrief, ProgramPlan
from loom.plan.drift_lessons import (
	DRIFT_LESSONS_PROMPT_CAP,
	DriftLessonsLedger,
	read_drift_lessons_tolerant,
	render_drift_lessons,
)
from loom.plan.pipeline import run_planning
from loom.plan.roles import build_planner

pytestmark = pytest.mark.unit

HEADER = "DRIFT-REVIEW LESSONS FROM PAST RUNS (avoid repeating these):"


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


def _seed(path, n, ts=lambda i: float(i)):
	counter = {"i": 0}
	ledger = DriftLessonsLedger(path, now=lambda: ts(counter["i"]))
	for i in range(n):
		counter["i"] = i
		ledger.append(slug=f"s{i}", lesson=f"lesson {i}")


def _lesson_lines(payload: str) -> list[str]:
	return [ln for ln in payload.split(HEADER, 1)[1].splitlines() if ln.startswith("- [")]


def _planner_payload(path) -> str:
	brief = _brief()
	transport = _CapturingTransport(_plan(brief))
	out = run_planning(
		brief,
		transport,
		traps=lambda _ws: "",
		drift_lessons=lambda: render_drift_lessons(read_drift_lessons_tolerant(path)),
	)
	assert isinstance(out, ProgramPlan)
	return transport.captured[0]["user_payload"]


def test_over_cap_renders_newest_cap(tmp_path):
	"""Over the cap, the planner prompt carries exactly the newest CAP lessons."""
	path = tmp_path / "drift_lessons.jsonl"
	n = DRIFT_LESSONS_PROMPT_CAP + 3
	_seed(path, n)
	lines = _lesson_lines(_planner_payload(path))
	assert lines == [f"- [s{i}] lesson {i}" for i in range(3, n)]
	assert len(lines) == DRIFT_LESSONS_PROMPT_CAP


def test_cap_keeps_ledger_append_order(tmp_path):
	"""Newest means ledger append order, not ts: decreasing ts still keeps the tail."""
	path = tmp_path / "drift_lessons.jsonl"
	n = DRIFT_LESSONS_PROMPT_CAP + 3
	_seed(path, n, ts=lambda i: 1000.0 - i)
	lines = _lesson_lines(_planner_payload(path))
	assert lines == [f"- [s{i}] lesson {i}" for i in range(n - DRIFT_LESSONS_PROMPT_CAP, n)]


def test_under_cap_renders_all_unchanged(tmp_path):
	"""Under the cap, every lesson renders exactly as before the cap existed."""
	path = tmp_path / "drift_lessons.jsonl"
	n = DRIFT_LESSONS_PROMPT_CAP - 1
	_seed(path, n)
	expected = HEADER + "\n" + "\n".join(f"- [s{i}] lesson {i}" for i in range(n)) + "\n\n"
	assert render_drift_lessons(read_drift_lessons_tolerant(path)) == expected


def test_empty_ledger_no_section(tmp_path):
	"""An empty ledger leaves the planner prompt byte-identical to build_planner."""
	path = tmp_path / "drift_lessons.jsonl"
	path.write_text("", encoding="utf-8")
	payload = _planner_payload(path)
	assert payload == build_planner(_brief(), "", traps=_traps)["user_payload"]
	assert HEADER not in payload


def test_absent_ledger_no_section(tmp_path):
	"""An absent ledger leaves the planner prompt byte-identical to build_planner."""
	path = tmp_path / "missing.jsonl"
	payload = _planner_payload(path)
	assert payload == build_planner(_brief(), "", traps=_traps)["user_payload"]
	assert HEADER not in payload


def test_reader_stays_uncapped(tmp_path):
	"""The tolerant reader returns every row; only the render is capped."""
	path = tmp_path / "drift_lessons.jsonl"
	_seed(path, DRIFT_LESSONS_PROMPT_CAP + 3)
	assert len(read_drift_lessons_tolerant(path)) == DRIFT_LESSONS_PROMPT_CAP + 3
