"""Shape rules render from the schema: the prompt-facing OUTPUT-SCHEMA text is
derived from the pydantic contract's model_json_schema(), never a hand-typed key
list that drifts. Cases 5-7 are the anti-drift lock: each prompt site must consume
render_shape_rules(<Model>) verbatim. Hermetic: throwaway models + pure prompt
builders with an injected traps seam — no I/O, no transport, no network.
SIMULATION nearest matrix row: scenario 5 (the program-planner substrate).
"""

from __future__ import annotations

import pytest
from pydantic import BaseModel, ConfigDict

from loom.plan.contracts import PlanReviewVerdict, ProgramBrief, ProgramPlan, UseCase
from loom.plan.shape_prompt import render_shape_rules

pytestmark = pytest.mark.unit


def test_render_derives_field_names():
	class M(BaseModel):
		model_config = ConfigDict(extra="forbid")

		alpha: str
		beta: int

	rendered = render_shape_rules(M)
	assert '"alpha"' in rendered
	assert '"beta"' in rendered
	assert "extra='forbid'" in rendered


def test_render_reflects_added_field():
	class M1(BaseModel):
		model_config = ConfigDict(extra="forbid")

		alpha: str

	class M2(BaseModel):
		model_config = ConfigDict(extra="forbid")

		alpha: str
		gamma: str

	assert '"gamma"' not in render_shape_rules(M1)
	assert '"gamma"' in render_shape_rules(M2)


def test_render_omits_forbid_clause_when_extra_allowed():
	class Open(BaseModel):
		alpha: str

	assert "extra='forbid'" not in render_shape_rules(Open)


def test_render_recurses_nested_model():
	class Inner(BaseModel):
		model_config = ConfigDict(extra="forbid")

		nested_field: str

	class Outer(BaseModel):
		model_config = ConfigDict(extra="forbid")

		inner: Inner

	assert '"nested_field"' in render_shape_rules(Outer)


def test_planner_prompt_consumes_renderer():
	from loom.plan.roles import build_planner

	prompt = build_planner(ProgramBrief(goal="g"), "", traps=lambda p: "")
	assert render_shape_rules(ProgramPlan) in prompt["system_brief"]


def test_reviewer_prompt_consumes_renderer():
	from loom.plan.roles import build_plan_reviewer

	prompt = build_plan_reviewer(ProgramPlan(brief=ProgramBrief(goal="g")))
	assert render_shape_rules(PlanReviewVerdict) in prompt["system_brief"]


def test_battery_prompt_consumes_renderer():
	from loom.plan.battery_author import AuthoredScenario, _author_prompt

	uc = UseCase(id="uc-x", actor="a", scenario="s", expected_outcome="o")
	prompt = _author_prompt(uc, program_id="p", entrypoints=frozenset())
	assert (
		render_shape_rules(AuthoredScenario, title="AUTHORED SCENARIO")
		in prompt["system_brief"]
	)
