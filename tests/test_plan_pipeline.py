"""B49b slice 2 — §6.4 planning pipeline: validate_plan + run_planning
(PROGRAM-PLANNER-SPEC.md §6.4).

SIMULATION nearest matrix row: scenario 5 (program/wave composition). Hermetic:
faked transport callables return canned ProgramPlan / PlanReviewVerdict JSON; the
_traps_block seam is faked; zero real CLI/model call, no I/O.
"""

from __future__ import annotations

import inspect
import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from loom.config import config, reset_config
from loom.core.events import (
	event_planner_repo_config_skipped,
	event_planning_deterministic_final_repair,
	event_planning_review_round,
)
from loom.jsonrepair import extract_balanced_json
from loom.plan.contracts import (
	DeclaredConstraints,
	IssueSpec,
	PlanReviewVerdict,
	ProgramBrief,
	ProgramPlan,
	UseCase,
)
from loom.plan.pipeline import (
	PlanEscalation,
	PlanValidation,
	run_planning,
	validate_plan,
)

_FIXTURE = Path(__file__).parent / "fixtures" / "planner_raw_sample.txt"
_REVIEWER_FIXTURE = Path(__file__).parent / "fixtures" / "reviewer_raw_sample.txt"

pytestmark = pytest.mark.unit


def _issue(title: str = "i", *, acceptance=("ruff",), scope_tag="core") -> IssueSpec:
	return IssueSpec(
		title=title,
		need="do the thing",
		complexity="standard",
		model_hint="opus",
		priority="high",
		acceptance=list(acceptance),
		estimate_pts=3,
		scope_tag=scope_tag,
	)


def _except_repo_config_skip(records: list[dict]):
	"""Ledger seam recording every event but the no-checkout repo-config skip."""
	return lambda r: (
		None if r.get("kind") == event_planner_repo_config_skipped else records.append(r))


def _brief() -> ProgramBrief:
	return ProgramBrief(goal="ship the planner")


def _plan(issues, edges) -> ProgramPlan:
	return ProgramPlan(brief=_brief(), issues=list(issues), edges=list(edges))


def _traps(_ws: str) -> str:
	return ""


class _Transport:
	"""Faked model transport: returns queued raw strings in call order, ignoring the
	prompt. Records every prompt handed to it for call-count assertions."""

	def __init__(self, *bodies: str) -> None:
		self._bodies = list(bodies)
		self.prompts: list[dict] = []

	def __call__(self, prompt) -> str:
		self.prompts.append(prompt)
		return self._bodies.pop(0)


def _uc(i: int) -> UseCase:
	return UseCase(id=f"uc{i}", actor="op", scenario=f"s{i}", expected_outcome=f"o{i}")


def _covered_issue(title, advances, *, acceptance=("ruff",), scope_tag="core") -> IssueSpec:
	return IssueSpec(
		title=title, need="do the thing", complexity="standard", model_hint="opus",
		priority="high", acceptance=list(acceptance), estimate_pts=3,
		scope_tag=scope_tag, advances=list(advances),
	)


def _brief_with_ucs(*ucs) -> ProgramBrief:
	return ProgramBrief(goal="ship the planner", use_cases=list(ucs))


def test_validate_plan_no_use_cases_skips_bijection():
	"""b60-plan-coverage-bijection (scenario 5) — a pre-B60 brief with no use_cases:
	bijection is vacuous, issues need no advances, plan validates unchanged."""
	v = validate_plan(_plan([_issue("a"), _issue("b")], [(0, 1)]))
	assert v.bijection_findings == []
	assert v.ok


def test_validate_plan_full_coverage_yields_no_bijection_findings():
	"""b60-plan-coverage-bijection (scenario 5) — every use case advanced and every
	issue advancing a known use case -> zero bijection findings, ok."""
	brief = _brief_with_ucs(_uc(1), _uc(2))
	plan = ProgramPlan(brief=brief, issues=[_covered_issue("a", ["uc1"]), _covered_issue("b", ["uc2"])], edges=[(0, 1)])
	v = validate_plan(plan)
	assert v.bijection_findings == []
	assert v.ok


def test_validate_plan_flags_uncovered_use_case_and_non_advancing_issue_high():
	"""b60-plan-coverage-bijection (scenario 5) — an uncovered use case and an issue
	with empty advances each yield a HIGH finding naming the specific id/index."""
	brief = _brief_with_ucs(_uc(1), _uc(2))
	plan = ProgramPlan(brief=brief, issues=[_covered_issue("a", ["uc1"]), _covered_issue("b", [])], edges=[])
	v = validate_plan(plan)
	assert not v.ok
	assert all(f.severity == "HIGH" for f in v.bijection_findings)
	texts = [f.text for f in v.bijection_findings]
	assert any("uc2" in t for t in texts)
	assert any("issue 1" in t for t in texts)


def test_validate_plan_flags_issue_advancing_unknown_use_case_id():
	"""b60-plan-coverage-bijection (scenario 5) — an issue whose advances names an id
	absent from the brief is a HIGH finding (unknown-id branch)."""
	brief = _brief_with_ucs(_uc(1))
	plan = ProgramPlan(brief=brief, issues=[_covered_issue("a", ["uc1"]), _covered_issue("b", ["uc9"])], edges=[])
	v = validate_plan(plan)
	assert not v.ok
	assert any("issue 1" in f.text and f.severity == "HIGH" for f in v.bijection_findings)


def test_validate_plan_accepts_acyclic_complete_plan():
	"""§6.4.2 — resolvable acyclic edges + acceptance/scope_tag per issue -> ok."""
	v = validate_plan(_plan([_issue("a"), _issue("b")], [(0, 1)]))
	assert isinstance(v, PlanValidation)
	assert v.ok
	assert v.cycles == [] and v.unresolved_edges == []


def test_validate_plan_flags_cycle():
	"""§6.4.2 — a dependency cycle is detected via the shipped cycle_check."""
	v = validate_plan(_plan([_issue("a"), _issue("b")], [(0, 1), (1, 0)]))
	assert not v.ok
	assert v.cycles


def test_validate_plan_flags_unresolvable_edge():
	"""§6.4.2 — an edge endpoint that names no issue index is unresolvable."""
	v = validate_plan(_plan([_issue("a")], [(0, 5)]))
	assert not v.ok
	assert v.unresolved_edges == [(0, 5)]


def test_validate_plan_flags_missing_acceptance_and_scope_tag():
	"""§6.4.2 — every issue must carry acceptance AND scope_tag."""
	v = validate_plan(_plan([_issue("a", acceptance=(), scope_tag="")], []))
	assert not v.ok
	assert v.issues_missing_acceptance == [0]
	assert v.issues_missing_scope_tag == [0]


def _bounded_issue(title, *, acceptance, boundaries) -> IssueSpec:
	return IssueSpec(
		title=title, need="do the thing", complexity="standard", model_hint="opus",
		priority="high", acceptance=list(acceptance), estimate_pts=3, scope_tag="core",
		declared_constraints=DeclaredConstraints(boundaries=list(boundaries)),
	)


def test_validate_plan_flags_acceptance_naming_forbidden_boundary_high():
	"""plan-reviewer-forbidden-symbol-refusal — reconstructs the run 78dd3900 shape: an
	acceptance criterion names a file the issue's OWN boundaries forbid editing -> HIGH
	finding, plan refused before any build token is spent."""
	iss = _bounded_issue(
		"a",
		acceptance=["a test in tests/test_plan_cli.py asserts the reviewer refuses"],
		boundaries=["tests/test_plan_cli.py"],
	)
	v = validate_plan(_plan([iss], []))
	assert not v.ok
	assert v.boundary_acceptance_findings
	f = v.boundary_acceptance_findings[0]
	assert f.severity == "HIGH" and f.issue_index == 0
	assert "tests/test_plan_cli.py" in f.text


def test_validate_plan_prose_boundary_restatement_not_flagged_but_file_still_high():
	"""gate-boundary-restatement-not-forbidden (SIMULATION scenario 5): an acceptance
	criterion that RESTATES the issue's own prose boundary rule verbatim validates clean
	(no false escalation), while a real forbidden FILE/SYMBOL contradiction still blocks
	HIGH — the guard cannot silently disable the forbidden check."""
	rule = "no benchmark comparison in the new section"
	prose = _bounded_issue(
		"a",
		acceptance=[f"the new section contains {rule}"],
		boundaries=[rule],
	)
	v_prose = validate_plan(_plan([prose, _issue("b")], [(0, 1)]))
	assert v_prose.boundary_acceptance_findings == []
	assert v_prose.ok

	file_conflict = _bounded_issue(
		"a",
		acceptance=["a test in tests/test_plan_cli.py asserts the reviewer refuses"],
		boundaries=["tests/test_plan_cli.py"],
	)
	v_file = validate_plan(_plan([file_conflict], []))
	assert not v_file.ok
	assert v_file.boundary_acceptance_findings
	assert v_file.boundary_acceptance_findings[0].severity == "HIGH"


def test_validate_plan_no_boundary_conflict_passes():
	"""plan-reviewer-forbidden-symbol-refusal — acceptance whose referenced files lie
	outside the issue's boundaries (and an issue declaring no boundaries) yields no
	false refusal."""
	iss = _bounded_issue(
		"a",
		acceptance=["a test in tests/test_plan_pipeline.py asserts X"],
		boundaries=["loom/core/graph.py"],
	)
	v = validate_plan(_plan([iss, _issue("b")], [(0, 1)]))
	assert v.boundary_acceptance_findings == []
	assert v.ok


def test_planner_raw_sample_fixture_is_wrong_shape():
	"""b49 criterion 1 — the captured fixture: prose, a ```json fence with description on
	every issue and NO top-level brief key, trailing prose. Extracts as valid JSON that
	fails ProgramPlan schema."""
	text = _FIXTURE.read_text()
	assert "```json" in text and text.count("```") == 2
	assert text.rstrip().endswith(".")
	extracted = extract_balanced_json(text)
	obj = json.loads(extracted)
	assert "brief" not in obj
	assert obj["issues"] and all("description" in i for i in obj["issues"])
	with pytest.raises(ValidationError):
		ProgramPlan.model_validate_json(extracted)


def test_run_planning_schema_invalid_planner_body_amends_not_escalates():
	"""b49 criterion 3 — a body that extracts as JSON but fails ProgramPlan schema is
	amendable: exactly ONE amend round whose prompt carries the pydantic field errors (the
	forbidden-extra `description` and the missing `brief`), no first-pass escalation, and
	it is NOT ledgered as unparseable."""
	valid = _plan([_issue("a")], [])
	approve = PlanReviewVerdict(approved=True)
	t = _Transport(_FIXTURE.read_text(), valid.model_dump_json(), approve.model_dump_json())
	records: list[dict] = []
	out = run_planning(
		_brief(), t, traps=_traps, sleep=lambda _s: None, ledger=records.append
	)
	assert out == valid
	assert len(t.prompts) == 3
	amend_payload = t.prompts[1]["user_payload"]
	assert "AMEND" in amend_payload
	assert "schema error at 'brief'" in amend_payload
	assert "issues.0.description" in amend_payload
	assert not any(r.get("stage") == "planner" for r in records)


def test_run_planning_second_schema_failure_escalates():
	"""b49 criterion 5 — when the amended body ALSO extracts-but-fails-schema, the run
	escalates (planner_unparseable) after exactly one amend round; findings carry the
	first-pass pydantic errors."""
	wrong = _FIXTURE.read_text()
	t = _Transport(wrong, wrong)
	out = run_planning(_brief(), t, traps=_traps, sleep=lambda _s: None)
	assert isinstance(out, PlanEscalation)
	assert out.reason == "planner_unparseable"
	assert any("schema error at 'brief'" in f for f in out.findings)
	assert len(t.prompts) == 2


def test_run_planning_valid_first_pass_returns_plan():
	"""Scenario A — planner emits a valid plan, reviewer approves -> ProgramPlan."""
	plan = _plan([_issue("a"), _issue("b")], [(0, 1)])
	approve = PlanReviewVerdict(approved=True)
	t = _Transport(plan.model_dump_json(), approve.model_dump_json())
	out = run_planning(_brief(), t, traps=_traps)
	assert isinstance(out, ProgramPlan)
	assert out == plan
	assert len(t.prompts) == 2


def test_run_planning_cyclic_then_amended_returns_fixed_plan():
	"""Scenario B — first plan cycles (validation fails, reviewer skipped); the ONE
	amend round returns an acyclic plan the reviewer approves."""
	cyclic = _plan([_issue("a"), _issue("b")], [(0, 1), (1, 0)])
	fixed = _plan([_issue("a"), _issue("b")], [(0, 1)])
	approve = PlanReviewVerdict(approved=True)
	t = _Transport(
		cyclic.model_dump_json(), fixed.model_dump_json(), approve.model_dump_json()
	)
	out = run_planning(_brief(), t, traps=_traps)
	assert out == fixed
	assert len(t.prompts) == 3


def test_run_planning_unparseable_then_ledgered_retry(monkeypatch):
	"""Scenario C — planner's first body is unparseable; it is ledgered through the
	injected seam and re-asked ONCE, the retry parses, reviewer approves."""
	monkeypatch.setenv("PLAN_CHECK_RECORDED_COMMANDS", "false")
	monkeypatch.setenv("PLANNING_CHECKOUT_VIEW", "false")
	monkeypatch.setenv("PLANNER_REPO_CONSTRAINTS", "false")
	reset_config()
	plan = _plan([_issue("a")], [])
	approve = PlanReviewVerdict(approved=True)
	t = _Transport("<<not json>>", plan.model_dump_json(), approve.model_dump_json())
	records: list[dict] = []
	out = run_planning(
		_brief(), t, traps=_traps, sleep=lambda _s: None, ledger=_except_repo_config_skip(records)
	)
	assert out == plan
	assert len(records) == 1
	assert records[0]["stage"] == "planner"
	assert len(t.prompts) == 3


def test_run_planning_reviewer_rejects_then_escalates():
	"""Scenario D — reviewer rejects a valid plan; after the ONE bounded amend round
	the re-review still rejects -> typed PlanEscalation (no silent pass)."""
	plan = _plan([_issue("a")], [])
	amended = _plan([_issue("a"), _issue("b")], [(0, 1)])
	reject = PlanReviewVerdict(approved=False, findings=["needs more"])
	reject2 = PlanReviewVerdict(approved=False, findings=["still no"])
	t = _Transport(
		plan.model_dump_json(),
		reject.model_dump_json(),
		amended.model_dump_json(),
		reject2.model_dump_json(),
	)
	out = run_planning(_brief(), t, traps=_traps, max_rounds=1)
	assert isinstance(out, PlanEscalation)
	assert out.reason == "review_rejected"
	assert out.findings == ["[HIGH] still no"]
	assert len(t.prompts) == 4


def test_pipeline_transport_is_the_only_model_seam():
	"""Hard rule — the transport is the ONLY model-invocation path: the module never
	imports or calls run_agent / the transports CLI wrapper directly."""
	import loom.plan.pipeline as mod

	src = inspect.getsource(mod)
	assert "run_agent(" not in src
	assert "loom.core.transports" not in src


def test_run_planning_prose_prefixed_planner_body_is_repaired(monkeypatch):
	"""b41 (SIMULATION scenario 5) — a prose-prefixed planner body (2026-08-09 shape) is
	deterministically repaired via loom.jsonrepair BEFORE any unparseable disposition:
	no ledger record, no escalation, the repaired plan is returned."""
	monkeypatch.setenv("PLAN_CHECK_RECORDED_COMMANDS", "false")
	monkeypatch.setenv("PLANNING_CHECKOUT_VIEW", "false")
	monkeypatch.setenv("PLANNER_REPO_CONSTRAINTS", "false")
	reset_config()
	plan = _plan([_issue("a")], [])
	approve = PlanReviewVerdict(approved=True)
	t = _Transport("Here is the plan:\n" + plan.model_dump_json(), approve.model_dump_json())
	records: list[dict] = []
	out = run_planning(_brief(), t, traps=_traps, sleep=lambda _s: None, ledger=_except_repo_config_skip(records))
	assert out == plan
	assert records == []
	assert len(t.prompts) == 2


def test_run_planning_eof_truncated_planner_body_is_repaired(monkeypatch):
	"""b41 (SIMULATION scenario 5) — an EOF-truncated planner body (unclosed outer brace) is
	repaired before the ledger/retry disposition fires: repaired plan returned, ledger empty."""
	monkeypatch.setenv("PLAN_CHECK_RECORDED_COMMANDS", "false")
	monkeypatch.setenv("PLANNING_CHECKOUT_VIEW", "false")
	monkeypatch.setenv("PLANNER_REPO_CONSTRAINTS", "false")
	reset_config()
	plan = _plan([_issue("a"), _issue("b")], [(0, 1)])
	approve = PlanReviewVerdict(approved=True)
	truncated = plan.model_dump_json()[:-1]  # drop the outer closing brace -> EOF-truncated
	t = _Transport(truncated, approve.model_dump_json())
	records: list[dict] = []
	out = run_planning(_brief(), t, traps=_traps, sleep=lambda _s: None, ledger=_except_repo_config_skip(records))
	assert out == plan
	assert records == []
	assert len(t.prompts) == 2


def test_run_planning_eof_truncated_verdict_is_repaired():
	"""b41 (SIMULATION scenario 5) — the verdict parse seam (_review) also repairs an
	EOF-truncated body before the reviewer_unparseable disposition: repaired approving
	verdict returns the plan."""
	plan = _plan([_issue("a")], [])
	truncated_verdict = PlanReviewVerdict(approved=True).model_dump_json()[:-1]
	t = _Transport(plan.model_dump_json(), truncated_verdict)
	out = run_planning(_brief(), t, traps=_traps, sleep=lambda _s: None)
	assert out == plan
	assert len(t.prompts) == 2


def test_reviewer_raw_sample_fixture_is_wrong_shape():
	"""b49f-reviewer criterion 2 — the constructed reviewer fixture: prose, a ```json
	fence, trailing prose; extracts as valid JSON that fails PlanReviewVerdict schema."""
	text = _REVIEWER_FIXTURE.read_text()
	assert "```json" in text and text.count("```") == 2
	extracted = extract_balanced_json(text)
	obj = json.loads(extracted)
	assert "approved" not in obj
	with pytest.raises(ValidationError):
		PlanReviewVerdict.model_validate_json(extracted)


def test_run_planning_midbody_corrupt_planner_body_still_escalates(monkeypatch):
	"""b41 (SIMULATION scenario 5) — a genuinely unrepairable (mid-body mismatched-delimiter)
	body is NOT repaired; the existing planner_unparseable disposition is byte-for-byte
	untouched — both attempts ledger, escalation reason unchanged."""
	monkeypatch.setenv("PLAN_CHECK_RECORDED_COMMANDS", "false")
	monkeypatch.setenv("PLANNING_CHECKOUT_VIEW", "false")
	monkeypatch.setenv("PLANNER_REPO_CONSTRAINTS", "false")
	reset_config()
	corrupt = '{"brief": {"goal": "x"}, "issues": ]}'
	t = _Transport(corrupt, corrupt)
	records: list[dict] = []
	out = run_planning(_brief(), t, traps=_traps, sleep=lambda _s: None, ledger=_except_repo_config_skip(records))
	assert isinstance(out, PlanEscalation)
	assert out.reason == "planner_unparseable"
	assert len(records) == 2
	assert [r["attempt"] for r in records] == [0, 1]
	assert len(t.prompts) == 2


def test_run_planning_reviewer_schema_invalid_reasks_then_approves():
	"""b49f-reviewer criterion 2 — a reviewer body that extracts as JSON but fails
	PlanReviewVerdict schema gets exactly ONE re-ask carrying the pydantic field errors; a
	valid verdict on the re-ask returns the plan (no reviewer_unparseable escalation)."""
	plan = _plan([_issue("a")], [])
	approve = PlanReviewVerdict(approved=True)
	wrong = _REVIEWER_FIXTURE.read_text()
	t = _Transport(plan.model_dump_json(), wrong, approve.model_dump_json())
	out = run_planning(_brief(), t, traps=_traps, sleep=lambda _s: None)
	assert out == plan
	assert len(t.prompts) == 3
	reask = t.prompts[2]["user_payload"]
	assert "SCHEMA REPAIR" in reask
	assert "schema error at 'approved'" in reask


def test_run_planning_valid_reviewer_first_pass_no_reask():
	"""b49f-reviewer criterion 3 — a valid verdict on the first reviewer response
	short-paths: zero re-asks (exactly one reviewer prompt, two prompts total)."""
	plan = _plan([_issue("a")], [])
	approve = PlanReviewVerdict(approved=True)
	t = _Transport(plan.model_dump_json(), approve.model_dump_json())
	out = run_planning(_brief(), t, traps=_traps, sleep=lambda _s: None)
	assert out == plan
	assert len(t.prompts) == 2


def test_run_planning_reviewer_reask_also_fails_escalates():
	"""b49f-reviewer criterion 4 — when the ONE re-ask also extracts-but-fails-schema, the
	run ends in reviewer_unparseable after exactly one re-ask (never two)."""
	plan = _plan([_issue("a")], [])
	wrong = _REVIEWER_FIXTURE.read_text()
	t = _Transport(plan.model_dump_json(), wrong, wrong)
	out = run_planning(_brief(), t, traps=_traps, sleep=lambda _s: None)
	assert isinstance(out, PlanEscalation)
	assert out.reason == "reviewer_unparseable"
	assert out.last_plan == plan
	assert len(t.prompts) == 3


def test_run_planning_first_pass_medium_low_approves_no_second_planner():
	"""first-pass-review-medium-low-approves (SIMULATION scenario 5) — a FIRST-pass
	reviewer verdict with only MEDIUM/LOW findings approves with carriage, matching
	the amend-loop path: MEDIUM rides on the affected issue's need, LOW on rationale,
	and NO second planner call is issued (exactly two prompts; a wasted amend round
	would need a third queued body)."""
	plan = _plan([_issue("a")], [])
	soft = PlanReviewVerdict(
		approved=False,
		findings=[
			{"text": "acceptance not CI-checkable", "severity": "MEDIUM", "issue_index": 0},
			{"text": "tighten the rationale", "severity": "LOW"},
		],
	)
	t = _Transport(plan.model_dump_json(), soft.model_dump_json())
	out = run_planning(_brief(), t, traps=_traps, sleep=lambda _s: None)
	assert isinstance(out, ProgramPlan)
	assert "[reviewer:MEDIUM] acceptance not CI-checkable" in out.issues[0].need
	assert "[reviewer:LOW] tighten the rationale" in out.rationale
	assert len(t.prompts) == 2


def test_run_planning_first_pass_high_still_amends():
	"""first-pass-review-medium-low-approves — a HIGH finding on the FIRST pass is NOT
	approved: it still triggers the amend round (second planner call), then approves."""
	plan = _plan([_issue("a")], [])
	amended = _plan([_issue("a"), _issue("b")], [(0, 1)])
	high = PlanReviewVerdict(
		approved=False,
		findings=[{"text": "acceptance unreachable", "severity": "HIGH"}],
	)
	approve = PlanReviewVerdict(approved=True)
	t = _Transport(
		plan.model_dump_json(),
		high.model_dump_json(),
		amended.model_dump_json(),
		approve.model_dump_json(),
	)
	out = run_planning(_brief(), t, traps=_traps, sleep=lambda _s: None, max_rounds=1)
	assert out == amended
	assert len(t.prompts) == 4


def test_run_planning_medium_low_after_amend_approves_with_carriage():
	"""b49h criterion 3 (SIMULATION scenario 5) — only MEDIUM/LOW survive the bounded
	amend round -> APPROVE: MEDIUM rides on the affected issue's need, LOW on rationale."""
	plan = _plan([_issue("a")], [])
	amended = _plan([_issue("a"), _issue("b")], [(0, 1)])
	reject = PlanReviewVerdict(approved=False, findings=["needs work"])
	soft = PlanReviewVerdict(
		approved=False,
		findings=[
			{"text": "acceptance not CI-checkable", "severity": "MEDIUM", "issue_index": 0},
			{"text": "tighten the rationale", "severity": "LOW"},
		],
	)
	t = _Transport(
		plan.model_dump_json(),
		reject.model_dump_json(),
		amended.model_dump_json(),
		soft.model_dump_json(),
	)
	out = run_planning(_brief(), t, traps=_traps, sleep=lambda _s: None)
	assert isinstance(out, ProgramPlan)
	assert "[reviewer:MEDIUM] acceptance not CI-checkable" in out.issues[0].need
	assert "[reviewer:LOW] tighten the rationale" in out.rationale
	assert len(t.prompts) == 4


def test_run_planning_surviving_high_after_amend_escalates_high_first():
	"""b49h criterion 4 (SIMULATION scenario 5) — a HIGH finding surviving the amend round
	escalates exactly as today (review_rejected, plain texts); the amend prompt is HIGH-first."""
	plan = _plan([_issue("a")], [])
	amended = _plan([_issue("a"), _issue("b")], [(0, 1)])
	first = PlanReviewVerdict(
		approved=False,
		findings=[
			{"text": "soft nit", "severity": "MEDIUM"},
			{"text": "acceptance unreachable", "severity": "HIGH"},
		],
	)
	still_high = PlanReviewVerdict(approved=False, findings=["boundary breach"])
	t = _Transport(
		plan.model_dump_json(),
		first.model_dump_json(),
		amended.model_dump_json(),
		still_high.model_dump_json(),
	)
	out = run_planning(_brief(), t, traps=_traps, sleep=lambda _s: None, max_rounds=1)
	assert isinstance(out, PlanEscalation)
	assert out.reason == "review_rejected"
	assert out.findings == ["[HIGH] boundary breach"]
	amend_payload = t.prompts[2]["user_payload"]
	assert amend_payload.index("[HIGH] acceptance unreachable") < amend_payload.index(
		"[MEDIUM] soft nit"
	)


def test_binary_findings_free_verdict_is_byte_identical():
	"""b49h criterion 5 (SIMULATION scenario 5) — the findings-free binary-verdict path is
	unchanged: approving verdict returns the plan and keeps its exact serialized byte shape."""
	plan = _plan([_issue("a")], [])
	approve = PlanReviewVerdict(approved=True)
	assert approve.model_dump_json() == '{"approved":true,"findings":[],"amended_plan":null}'
	t = _Transport(plan.model_dump_json(), approve.model_dump_json())
	out = run_planning(_brief(), t, traps=_traps, sleep=lambda _s: None)
	assert out == plan
	assert len(t.prompts) == 2


def test_run_planning_reviewer_unextractable_escalates_without_reask():
	"""b49f-reviewer criterion 4 — a reviewer body that fails JSON extraction outright
	escalates reviewer_unparseable with NO re-ask (two prompts total)."""
	plan = _plan([_issue("a")], [])
	t = _Transport(plan.model_dump_json(), "<<not json at all>>")
	out = run_planning(_brief(), t, traps=_traps, sleep=lambda _s: None)
	assert isinstance(out, PlanEscalation)
	assert out.reason == "reviewer_unparseable"
	assert len(t.prompts) == 2


def test_run_planning_stamps_loaded_brief_over_model_dropped_use_cases():
	"""b53-brief-stamp-typed-carrier (SIMULATION scenario 5) — the model echoes a brief
	that DROPPED use_cases (displaced into config_answers); run_planning code-stamps the
	LOADED ProgramBrief before validate_plan, so the bijection runs against the loaded
	use_cases and the returned plan carries them, not the model's echo."""
	loaded = _brief_with_ucs(_uc(1), _uc(2))
	echoed = ProgramBrief(goal="ship the planner", config_answers={"use_cases": ["uc1", "uc2"]})
	plan = ProgramPlan(
		brief=echoed,
		issues=[_covered_issue("a", ["uc1"]), _covered_issue("b", ["uc2"])],
		edges=[],
	)
	approve = PlanReviewVerdict(approved=True)
	t = _Transport(plan.model_dump_json(), approve.model_dump_json())
	out = run_planning(loaded, t, traps=_traps, sleep=lambda _s: None)
	assert isinstance(out, ProgramPlan)
	assert out.brief == loaded
	assert out.brief.use_cases == loaded.use_cases
	assert out.brief.config_answers == {}


def test_planning_max_rounds_default_is_3(monkeypatch):
	"""planner-reviewer-bounded-rounds crit.1 — the amend-loop cap defaults to 3, .env-overridable."""
	monkeypatch.delenv("PLANNING_MAX_ROUNDS", raising=False)
	reset_config()
	try:
		assert config().planning_max_rounds == 3
	finally:
		reset_config()


def test_planning_distinct_findings_loop_to_cap_no_early_escalate():
	"""crit.2/4 — distinct new HIGH findings each round: NO escalation until the cap; one
	typed event per round, all repeat=False; escalates review_rejected only at round 3."""
	plan = _plan([_issue("a")], [])
	def _rej(text):
		return PlanReviewVerdict(approved=False, findings=[text])
	t = _Transport(
		plan.model_dump_json(), _rej("f0").model_dump_json(),
		plan.model_dump_json(), _rej("f1").model_dump_json(),
		plan.model_dump_json(), _rej("f2").model_dump_json(),
		plan.model_dump_json(), _rej("f3").model_dump_json(),
	)
	records: list[dict] = []
	out = run_planning(
		_brief(), t, traps=_traps, sleep=lambda _s: None, ledger=records.append, max_rounds=3
	)
	assert isinstance(out, PlanEscalation)
	assert out.reason == "review_rejected"
	assert out.findings == ["[HIGH] f3"]
	rounds = [r for r in records if r["kind"] == event_planning_review_round]
	assert [r["round"] for r in rounds] == [1, 2, 3]
	assert all(r["repeat"] is False for r in rounds)
	assert len(t.prompts) == 8


def test_planning_verbatim_repeat_escalates_immediately_before_cap():
	"""crit.4 — findings that repeat the prior round verbatim escalate at once (round 2 < cap 3);
	the round event carries repeat=True."""
	plan = _plan([_issue("a")], [])
	rej = PlanReviewVerdict(approved=False, findings=["same"])
	t = _Transport(
		plan.model_dump_json(), rej.model_dump_json(),
		plan.model_dump_json(), rej.model_dump_json(),
	)
	records: list[dict] = []
	out = run_planning(
		_brief(), t, traps=_traps, sleep=lambda _s: None, ledger=records.append, max_rounds=3
	)
	assert isinstance(out, PlanEscalation)
	assert out.reason == "review_rejected"
	assert out.findings == ["[HIGH] same"]
	rounds = [r for r in records if r["kind"] == event_planning_review_round]
	assert [r["round"] for r in rounds] == [1, 2]
	assert rounds[0]["repeat"] is False and rounds[1]["repeat"] is True
	assert len(t.prompts) == 4


def test_planning_multi_round_amend_then_approve():
	"""crit.2/3 — the loop iterates >1 round feeding severity-tagged findings back, then the
	planner's third plan is approved (no escalation); two round events emitted."""
	plan = _plan([_issue("a")], [])
	fixed = _plan([_issue("a"), _issue("b")], [(0, 1)])
	r0 = PlanReviewVerdict(approved=False, findings=["f0"])
	r1 = PlanReviewVerdict(approved=False, findings=["f1"])
	approve = PlanReviewVerdict(approved=True)
	t = _Transport(
		plan.model_dump_json(), r0.model_dump_json(),
		plan.model_dump_json(), r1.model_dump_json(),
		fixed.model_dump_json(), approve.model_dump_json(),
	)
	records: list[dict] = []
	out = run_planning(
		_brief(), t, traps=_traps, sleep=lambda _s: None, ledger=records.append, max_rounds=3
	)
	assert out == fixed
	rounds = [r for r in records if r["kind"] == event_planning_review_round]
	assert [r["round"] for r in rounds] == [1, 2]
	assert t.prompts[2]["user_payload"].count("[HIGH] f0") == 1
	assert len(t.prompts) == 6


def _cyclic() -> ProgramPlan:
	return _plan([_issue("a"), _issue("b")], [(0, 1), (1, 0)])


def _acyclic() -> ProgramPlan:
	return _plan([_issue("a"), _issue("b")], [(0, 1)])


def test_deterministic_final_finding_grants_one_repair_pass(monkeypatch):
	"""deterministic-final-finding-repair-pass (scenario 5) -- a final round whose only
	finding is from the deterministic validator earns ONE extra amend instead of escalating
	with zero repair attempted; the extra amend fixes it and the reviewer approves."""
	monkeypatch.setenv("PLANNING_DETERMINISTIC_FINAL_REPAIR", "true")
	reset_config()
	try:
		fixed = _acyclic()
		approve = PlanReviewVerdict(approved=True)
		t = _Transport(
			_cyclic().model_dump_json(), _cyclic().model_dump_json(),
			fixed.model_dump_json(), approve.model_dump_json(),
		)
		records: list[dict] = []
		out = run_planning(
			_brief(), t, traps=_traps, sleep=lambda _s: None,
			ledger=records.append, max_rounds=1,
		)
		assert isinstance(out, ProgramPlan)
		assert out == fixed
		assert len(t.prompts) == 4
		assert any(r["kind"] == event_planning_deterministic_final_repair for r in records)
	finally:
		reset_config()


def test_final_round_model_finding_still_escalates(monkeypatch):
	"""deterministic-final-finding-repair-pass (scenario 5) -- a final round carrying a
	model-authored HIGH finding is NOT eligible for the extra pass even with the knob on: it
	escalates as before and the extra-pass event is never emitted."""
	monkeypatch.setenv("PLANNING_DETERMINISTIC_FINAL_REPAIR", "true")
	reset_config()
	try:
		plan = _plan([_issue("a")], [])
		amended = _acyclic()
		reject = PlanReviewVerdict(approved=False, findings=["needs more"])
		reject2 = PlanReviewVerdict(approved=False, findings=["still no"])
		t = _Transport(
			plan.model_dump_json(), reject.model_dump_json(),
			amended.model_dump_json(), reject2.model_dump_json(),
		)
		records: list[dict] = []
		out = run_planning(
			_brief(), t, traps=_traps, sleep=lambda _s: None,
			ledger=records.append, max_rounds=1,
		)
		assert isinstance(out, PlanEscalation)
		assert out.reason == "review_rejected"
		assert len(t.prompts) == 4
		assert not any(
			r["kind"] == event_planning_deterministic_final_repair for r in records
		)
	finally:
		reset_config()


def test_deterministic_final_repair_pass_is_bounded_to_one(monkeypatch):
	"""deterministic-final-finding-repair-pass (scenario 5) -- the granted pass is exactly
	one: a still-failing deterministic-only plan after the extra amend escalates and does not
	loop (only ONE extra planner prompt is consumed)."""
	monkeypatch.setenv("PLANNING_DETERMINISTIC_FINAL_REPAIR", "true")
	reset_config()
	try:
		t = _Transport(
			_cyclic().model_dump_json(), _cyclic().model_dump_json(),
			_cyclic().model_dump_json(),
		)
		out = run_planning(
			_brief(), t, traps=_traps, sleep=lambda _s: None, max_rounds=1,
		)
		assert isinstance(out, PlanEscalation)
		assert out.reason == "review_rejected"
		assert len(t.prompts) == 3
	finally:
		reset_config()


def test_deterministic_final_repair_explicit_off_is_inert(monkeypatch):
	"""deterministic-final-finding-repair-pass (scenario 5) -- inertness lock for explicit
	off: with the knob set to false the round cap escalates on the deterministic finding
	exactly as before, consuming NO extra planner prompt (two bodies queued; a spurious pass
	would IndexError)."""
	monkeypatch.setenv("PLANNING_DETERMINISTIC_FINAL_REPAIR", "false")
	reset_config()
	try:
		t = _Transport(_cyclic().model_dump_json(), _cyclic().model_dump_json())
		records: list[dict] = []
		out = run_planning(
			_brief(), t, traps=_traps, sleep=lambda _s: None,
			ledger=records.append, max_rounds=1,
		)
		assert isinstance(out, PlanEscalation)
		assert out.reason == "review_rejected"
		assert len(t.prompts) == 2
		assert not any(
			r["kind"] == event_planning_deterministic_final_repair for r in records
		)
	finally:
		reset_config()


def test_deterministic_final_repair_default_on_when_unset(monkeypatch):
	"""deterministic-final-finding-repair-pass (scenario 5) -- default-on: with the knob
	unset the round cap on a deterministic-only finding grants the ONE extra amend, the
	fixed plan is approved, and the typed event is ledgered."""
	monkeypatch.delenv("PLANNING_DETERMINISTIC_FINAL_REPAIR", raising=False)
	reset_config()
	try:
		fixed = _acyclic()
		t = _Transport(
			_cyclic().model_dump_json(), _cyclic().model_dump_json(),
			fixed.model_dump_json(), PlanReviewVerdict(approved=True).model_dump_json(),
		)
		records: list[dict] = []
		out = run_planning(
			_brief(), t, traps=_traps, sleep=lambda _s: None,
			ledger=records.append, max_rounds=1,
		)
		assert out == fixed
		assert len(t.prompts) == 4
		assert any(
			r["kind"] == event_planning_deterministic_final_repair for r in records
		)
	finally:
		reset_config()


@pytest.mark.parametrize(
	("raw", "expected"),
	[
		(None, True), ("", True), ("  ", True), ("true", True), ("1", True),
		("false", False), ("0", False), ("no", False), ("off", False), (" OFF ", False),
	],
)
def test_deterministic_final_repair_reader_default_on(monkeypatch, raw, expected):
	"""deterministic-final-finding-repair-pass (scenario 5) -- the reader is default-on:
	unset or blank = on, an explicit false/0/no/off (any case, padded) = off."""
	if raw is None:
		monkeypatch.delenv("PLANNING_DETERMINISTIC_FINAL_REPAIR", raising=False)
	else:
		monkeypatch.setenv("PLANNING_DETERMINISTIC_FINAL_REPAIR", raw)
	reset_config()
	try:
		assert config().planning_deterministic_final_repair is expected
	finally:
		reset_config()
