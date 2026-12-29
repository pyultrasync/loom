"""B49b slice 1 — §6.2 typed planner contracts (PROGRAM-PLANNER-SPEC.md §6.2).

SIMULATION nearest matrix row: scenario 5 (program/wave composition). Hermetic:
pure pydantic round-trips, no I/O.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from loom.plan.contracts import (
	IssueSpec,
	PlanReviewVerdict,
	ProgramBrief,
	ProgramPlan,
	ReviewFinding,
	UseCase,
)

pytestmark = pytest.mark.unit


def _brief():
	return ProgramBrief(
		goal="ship the planner",
		constraints=["no api keys"],
		config_answers={"paid_models": False},
		operator_notes=["decision #4"],
	)


def _issue():
	return IssueSpec(
		title="edges table",
		need="loom-owned DAG edges",
		complexity="standard",
		model_hint="strongest",
		priority="high",
		labels=["b49b"],
		acceptance=["ci green"],
		estimate_pts=3,
		scope_tag="plan-core",
	)


def _plan():
	return ProgramPlan(
		brief=_brief(),
		issues=[_issue()],
		edges=[(0, 0)],
		rationale="single slice",
	)


@pytest.mark.parametrize(
	"obj",
	[_brief(), _issue(), _plan(), PlanReviewVerdict(approved=True)],
)
def test_roundtrip(obj):
	restored = type(obj).model_validate(obj.model_dump())
	assert restored == obj


def test_verdict_with_amended_plan_roundtrips():
	v = PlanReviewVerdict(approved=False, findings=["cycle"], amended_plan=_plan())
	assert PlanReviewVerdict.model_validate(v.model_dump()) == v


@pytest.mark.parametrize(
	"model, kwargs",
	[
		(ProgramBrief, {"goal": "g", "junk": 1}),
		(
			IssueSpec,
			{
				"title": "t",
				"need": "n",
				"complexity": "standard",
				"model_hint": "m",
				"priority": "p",
				"estimate_pts": 1,
				"scope_tag": "s",
				"junk": 1,
			},
		),
		(PlanReviewVerdict, {"approved": True, "junk": 1}),
	],
)
def test_extra_fields_forbidden(model, kwargs):
	with pytest.raises(ValidationError):
		model(**kwargs)


def test_findings_coerce_bare_strings_to_high():
	"""b49h criterion 1 (SIMULATION scenario 5) — a bare-string findings list coerces to
	typed HIGH ReviewFindings; typed dict items pass through; the verdict round-trips."""
	v = PlanReviewVerdict(approved=False, findings=["boundary breach"])
	assert isinstance(v.findings[0], ReviewFinding)
	assert v.findings[0].text == "boundary breach"
	assert v.findings[0].severity == "HIGH"
	typed = PlanReviewVerdict(
		approved=False,
		findings=[{"text": "tighten wording", "severity": "LOW", "issue_index": 1}],
	)
	assert typed.findings[0].severity == "LOW"
	assert typed.findings[0].issue_index == 1
	assert PlanReviewVerdict.model_validate(v.model_dump()) == v


def test_use_cases_roundtrip_all_four_attrs():
	"""B60 success criterion 1/2 — a brief WITH use_cases round-trips all four attrs."""
	uc = UseCase(id="uc1", actor="operator", scenario="run the CLI", expected_outcome="exit 0")
	brief = ProgramBrief(goal="g", use_cases=[uc])
	restored = ProgramBrief.model_validate(brief.model_dump())
	assert restored == brief
	got = restored.use_cases[0]
	assert (got.id, got.actor, got.scenario, got.expected_outcome) == (
		"uc1",
		"operator",
		"run the CLI",
		"exit 0",
	)


def test_pre_b60_brief_without_use_cases_still_validates():
	"""B60 criterion 3 — additive/backward-compat: a payload with no use_cases key
	validates and defaults to an empty list."""
	brief = ProgramBrief.model_validate({"goal": "legacy", "constraints": ["no api keys"]})
	assert brief.use_cases == []


def test_malformed_use_case_missing_id_rejected():
	"""B60 criterion 4 — a use case missing required id raises ValidationError."""
	with pytest.raises(ValidationError):
		UseCase(actor="a", scenario="s", expected_outcome="o")


def test_issue_advances_defaults_empty_and_pre_b60_payload_validates():
	"""b60-plan-coverage-bijection criterion 1 (SIMULATION scenario 5) — additive: an
	IssueSpec payload with no `advances` key validates and defaults to an empty list."""
	base = {
		"title": "t", "need": "n", "complexity": "standard", "model_hint": "m",
		"priority": "p", "estimate_pts": 1, "scope_tag": "s",
	}
	assert IssueSpec.model_validate(base).advances == []
	assert IssueSpec.model_validate({**base, "advances": ["uc1"]}).advances == ["uc1"]
