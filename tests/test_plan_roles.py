"""B49b slice 2 — §6.4 the three planning roles as pure prompt-builders
(PROGRAM-PLANNER-SPEC.md §6.4).

SIMULATION nearest matrix row: scenario 5 (program/wave composition). Hermetic:
pure prompt construction, the _traps_block seam is faked, no I/O and no transport.
"""

from __future__ import annotations

import pytest

from loom.context import SIMPLE_CODE_RULES
from loom.plan.contracts import IssueSpec, PlanReviewVerdict, ProgramBrief, ProgramPlan, UseCase
from loom.plan.roles import (
	build_interviewer,
	build_plan_reviewer,
	build_planner,
)

pytestmark = pytest.mark.unit

#: Literal wording every planning/building prompt must carry (also used by test_ctx_wiring).
SIMPLE_CODE_LINES = (
	"Write the least code that works.",
	"Edit existing code before adding new code.",
	"Add no setting, wrapper or file the task does not need.",
	"Leave other code alone.",
	"Write a test for each new behaviour.",
	"The plan contract comes first: no rule here excuses dropping a promised test, ",
	"an acceptance check or a file the change needs.",
	"Deliver a working change even when a tidier one is out of reach.",
)


def _brief() -> ProgramBrief:
	return ProgramBrief(goal="ship the planner", constraints=["no api keys"])


def _plan() -> ProgramPlan:
	return ProgramPlan(
		brief=_brief(),
		issues=[
			IssueSpec(
				title="t",
				need="n",
				complexity="standard",
				model_hint="opus",
				priority="high",
				acceptance=["ci green"],
				estimate_pts=3,
				scope_tag="core",
			)
		],
		edges=[],
	)


def _assert_pair(out: dict) -> None:
	assert set(out) == {"system_brief", "user_payload"}
	assert out["system_brief"].strip()
	assert out["user_payload"].strip()


def test_interviewer_shape():
	out = build_interviewer("we want X", {"paid_models": False})
	_assert_pair(out)
	assert "INTERVIEWER" in out["system_brief"]


def test_planner_shape():
	out = build_planner(_brief(), "/ws", traps=lambda p: "")
	_assert_pair(out)
	assert "PLANNER" in out["system_brief"]


def test_plan_reviewer_shape():
	out = build_plan_reviewer(_plan())
	_assert_pair(out)
	assert "PLAN_REVIEWER" in out["system_brief"]


def test_planner_embeds_traps_via_seam():
	"""The workspace TRAPS block is sourced through the injected _traps_block seam
	(faked here — never a live workspace read)."""
	marker = "KNOWN-TRAP-XYZZY do not repeat"
	calls: list[str] = []

	def fake_traps(ws_path: str) -> str:
		calls.append(ws_path)
		return f"\n\nKNOWN TRAPS:\n{marker}"

	out = build_planner(_brief(), "/some/ws", traps=fake_traps)
	assert calls == ["/some/ws"]
	assert marker in out["user_payload"]


def test_planner_embeds_doctrine_blocks():
	out = build_planner(_brief(), "/ws", traps=lambda p: "")
	prompt = out["system_brief"] + out["user_payload"]
	assert "CONSTRUCTOR-CENSUS RULE" in prompt
	assert "NO-WHOLE-REPO-LINT RULE" in prompt
	assert "CI-DERIVED ACCEPTANCE DOCTRINE" in prompt
	# constructor-census sourced from docs/TRAPS.md wording, not paraphrased
	assert "constructor census" in prompt


def test_planner_states_program_plan_schema_verbatim():
	"""b49 — the PLANNER prompt states the exact ProgramPlan/IssueSpec field names, a
	minimal valid example, and the no-other-keys instruction, so the model cannot invent
	issues[].description or omit brief (the captured B49 planner_unparseable shape)."""
	out = build_planner(_brief(), "/ws", traps=lambda p: "")
	prompt = out["system_brief"] + out["user_payload"]
	for field in list(ProgramPlan.model_fields) + list(IssueSpec.model_fields):
		assert field in prompt, field
	assert "NO other keys" in prompt
	assert "description" in prompt and "idx" in prompt
	assert '"goal"' in prompt and '"estimate_pts"' in prompt


def test_planner_uses_real_traps_seam_by_default(tmp_path):
	"""Default traps= is the shipped _traps_block seam: given a workspace with
	docs/TRAPS.md, its content reaches the prompt; absent -> fail-soft empty."""
	(tmp_path / "docs").mkdir()
	(tmp_path / "docs" / "TRAPS.md").write_text("REAL-TRAP-LINE")
	out = build_planner(_brief(), str(tmp_path))
	assert "REAL-TRAP-LINE" in out["user_payload"]


def test_plan_reviewer_states_verdict_schema_verbatim():
	"""b49f-reviewer — the PLAN_REVIEWER prompt states the exact PlanReviewVerdict field
	names, two minimal valid examples (approved:true, approved:false-with-findings), and
	the no-other-keys rule, so the model cannot emit the captured wrong-shape verdict."""
	out = build_plan_reviewer(_plan())
	prompt = out["system_brief"] + out["user_payload"]
	for field in PlanReviewVerdict.model_fields:
		assert field in prompt, field
	assert "NO other keys" in prompt
	assert '"approved": true' in prompt
	assert '"approved": false' in prompt


def test_plan_reviewer_states_severity_rubric():
	"""b49h criterion 2 (SIMULATION scenario 5) — the PLAN_REVIEWER prompt carries the
	verbatim severity rubric and the typed finding shape."""
	out = build_plan_reviewer(_plan())
	prompt = out["system_brief"] + out["user_payload"]
	assert (
		"HIGH = acceptance unreachable or boundary breach; MEDIUM = verifiability "
		"gap an implementer could exploit; LOW = tightening"
	) in prompt
	assert '"severity"' in prompt
	assert '"issue_index"' in prompt


def _brief_with_use_cases() -> ProgramBrief:
	return ProgramBrief(
		goal="ship the planner",
		use_cases=[
			UseCase(id="uc-x", actor="op", scenario="do x", expected_outcome="x done")
		],
	)


def test_planner_prompt_states_coverage_bijection_when_use_cases_present():
	"""conditional-usecase-bijection-in-planner-prompt (SIMULATION scenario 5) — with a
	NON-EMPTY use_cases brief the coverage-bijection demand IS present, so the fix
	narrows rather than removes the rule."""
	out = build_planner(_brief_with_use_cases(), "/ws", traps=lambda p: "")
	brief_text = out["system_brief"]
	assert "COVERAGE BIJECTION RULE" in brief_text
	assert "advances" in brief_text


def test_planner_prompt_omits_coverage_bijection_when_no_use_cases():
	"""conditional-usecase-bijection-in-planner-prompt (SIMULATION scenario 5) — an
	empty use_cases brief (_brief() carries none) renders NO coverage-bijection demand,
	ending the self-inflicted loop where the planner invents ids the reviewer rejects."""
	out = build_planner(_brief(), "/ws", traps=lambda p: "")
	assert "COVERAGE BIJECTION RULE" not in out["system_brief"]


def test_planner_prompt_states_standing_grep_and_parallelism_doctrine():
	"""loom-planner-doctrine-prompt-lines (SIMULATION scenario 5) — build_planner's
	prompt carries the two standing planner-doctrine lines generalized from the
	loom-program-observability brief: discovery greps must return non-empty else
	block loud, and a cross-issue file read forces a blocks edge (parallelism
	excluded)."""
	out = build_planner(_brief(), "/ws", traps=lambda p: "")
	prompt = out["system_brief"]
	assert "returns non-empty" in prompt
	assert "block loud" in prompt
	assert "forces a blocks edge" in prompt
	assert "mutually exclusive" in prompt


def test_planner_prompt_states_boundaries_field_purpose():
	"""planner-prompt-boundaries-field-purpose (SIMULATION scenario 5) — build_planner's
	prompt defines the boundaries field as a compliance constraint (a thing NOT to
	change), not a checklist of edits, so acceptance criteria stop restating boundaries."""
	out = build_planner(_brief(), "/ws", traps=lambda p: "")
	prompt = out["system_brief"]
	assert "BOUNDARIES-PURPOSE RULE" in prompt
	assert "must NOT change" in prompt
	assert "restates a boundary" in prompt


def test_planner_carries_simple_code_rules_and_keeps_existing_content():
	"""The planner prompt carries the rules block once and drops no existing content."""
	out = build_planner(_brief(), "/ws", traps=lambda p: "\n\nKNOWN TRAPS:\ntrap-line")
	brief_text = out["system_brief"]
	assert brief_text.count(SIMPLE_CODE_RULES) == 1
	for line in SIMPLE_CODE_LINES:
		assert line in brief_text
	for existing in (
		"CONSTRUCTOR-CENSUS RULE",
		"NO-WHOLE-REPO-LINT RULE",
		"CI-DERIVED ACCEPTANCE DOCTRINE",
		"DISCOVERY-GREP DERIVATION RULE",
		"CROSS-ISSUE FILE-DEPENDENCY RULE",
		"BOUNDARIES-PURPOSE RULE",
		"Emit exactly one ProgramPlan as JSON.",
	):
		assert existing in brief_text
	assert "ship the planner" in out["user_payload"]
	assert "trap-line" in out["user_payload"]
