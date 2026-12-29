"""§6.4 the three planning roles as pure prompt-builders (PROGRAM-PLANNER-SPEC.md §6.4).

Each role is a pure function returning a ``{system_brief, user_payload}`` mapping —
no transport, no model call, no I/O beyond the injected ``_traps_block`` seam. The
pipeline (sibling slice b49b-s2-pipeline) drives any transport with these typed
prompts. Roles are config-independent by design (b49b-s2-plan-config is a separate
slice): the interviewer receives ALREADY-resolved standing answers; it does not read
plan-config.yaml here.

- INTERVIEWER (strongest tier): operator conversation -> ProgramBrief; runs on the
  operator surface, asks only what the standing config has not answered.
- PLANNER (strongest tier): ProgramBrief -> ProgramPlan; the prompt embeds the
  workspace TRAPS block (via the existing ``_traps_block`` seam), the
  constructor-census rule, the no-whole-repo-lint rule (or, when the target's CI runs a
  lint command, the CI-matched lint rule), and CI-derived acceptance doctrine.
- PLAN_REVIEWER (strongest tier, fresh context): red-review lenses over the plan
  (claims / dependency-completeness / contract-vs-CI / boundary census) ->
  PlanReviewVerdict; one bounded amend round back to the PLANNER.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from loom.context import SIMPLE_CODE_RULES
from loom.core.graph import _traps_block
from loom.plan.contracts import PlanReviewVerdict, ProgramBrief, ProgramPlan
from loom.plan.shape_prompt import render_shape_rules

#: Doctrine blocks the PLANNER prompt carries (§6.4). Sourced from the shipped
#: doctrine files — NOT paraphrased from the roadmap — so the planner reproduces the
#: exact rules the cascade already enforces: docs/TRAPS.md constructor-census, the
#: changed-files-only lint scope (the B9 wave-lint gate), and CI-derived acceptance
#: (docs/GRAPH-SPEC.md CI-derived-criteria doctrine).
_CONSTRUCTOR_CENSUS_RULE = (
	"CONSTRUCTOR-CENSUS RULE: adding a field to a shared deps/config dataclass "
	"breaks every constructor. If an issue's change adds a field to a structure "
	"other files construct, either default the new field so old call sites keep "
	"working, or make its allowed_files cover the full constructor census "
	"(grep -rln 'TheClass(' tests/) before it starts. Editing an un-listed test to "
	"fix the breakage it caused is a drift block, not a fix."
)

_NO_WHOLE_REPO_LINT_RULE = (
	"NO-WHOLE-REPO-LINT RULE: acceptance and gates lint ONLY the files an issue "
	"changes, never `ruff check .` over the whole repo — a whole-repo lint fails on "
	"pre-existing errors the issue did not introduce and blames the work for the "
	"environment. Scope every lint step to the issue's changed files."
)

#: Takes the place of _NO_WHOLE_REPO_LINT_RULE when the target's own CI runs a lint command.
_CI_MATCHED_LINT_RULE = (
	"CI-MATCHED LINT RULE: the target repo's own CI runs the lint commands listed under "
	"CI LINT COMMANDS in the user input. Acceptance and gates may verify with those same "
	"commands at the same scope, including a lint of the whole repository when CI runs "
	"one; a lint of only the issue's changed files is also allowed. Never require a lint "
	"that is wider than, or different from, what CI runs. This rule replaces any other "
	"text in this input that limits lint to changed files or forbids a whole-repo lint "
	"(for example a KNOWN TRAPS line)."
)

_CI_DERIVED_ACCEPTANCE = (
	"CI-DERIVED ACCEPTANCE DOCTRINE: every issue's acceptance criteria are derived "
	"from the target repo's own CI (existing doctrine), never invented. Each issue "
	"must carry acceptance + scope_tag; a plan whose issues lack CI-grounded "
	"acceptance is incomplete."
)

_COVERAGE_BIJECTION_RULE = (
	"COVERAGE BIJECTION RULE: the brief's `use_cases` each carry an `id`. Every use "
	"case id MUST be advanced by at least one issue, and every issue MUST declare "
	"`advances`: a non-empty list of the brief use_case ids it advances (only ids "
	"that appear in the brief). Uncovered use cases and issues with empty or unknown "
	"`advances` are HIGH validation findings that block the plan."
)

_DISCOVERY_GREP_DERIVATION_RULE = (
	"DISCOVERY-GREP DERIVATION RULE: every discovery/census grep an issue "
	"declares MUST be DERIVED from the target repo's observed framework "
	"vocabulary (the tokens that repo actually uses), and declared with the "
	"expectation that it returns non-empty. A mandatory census/discovery grep "
	"that can return zero results silently is void — it must instead block "
	"loud (fail the issue with a typed reason), never pass silently on an empty "
	"match."
)

_CROSS_ISSUE_FILE_DEP_RULE = (
	"CROSS-ISSUE FILE-DEPENDENCY RULE: any acceptance test in one issue that "
	"reads a file produced by another issue forces a blocks edge serializing it "
	"behind the producer — cross-issue file dependencies and parallelism are "
	"mutually exclusive. Two issues cannot both carry a cross-issue file "
	"dependency and be scheduled in parallel."
)

_BOUNDARIES_PURPOSE_RULE = (
	"BOUNDARIES-PURPOSE RULE: an issue's `boundaries` field states COMPLIANCE "
	"CONSTRAINTS — things the plan must NOT change — not a checklist of edits to "
	"perform. A boundary is a thing to respect and leave untouched. Do NOT author an "
	"acceptance criterion that merely restates a boundary as a task; acceptance "
	"criteria describe the change to make, boundaries describe what stays unchanged."
)

_PROGRAM_PLAN_SCHEMA = (
	render_shape_rules(ProgramPlan) + "\n"
	"The top-level `brief` key is REQUIRED. `edges` are INTEGER index pairs into "
	"issues[]. There is NO `issues[].description` key and NO `issues[].idx` key — "
	"put the issue text in `need`. Minimal VALID example:\n"
	'{"brief": {"goal": "ship X"}, "issues": [{"title": "do X", "need": "why "'
	'"X", "complexity": "standard", "model_hint": "opus", "priority": "high", '
	'"acceptance": ["ci green"], "estimate_pts": 3, "scope_tag": "core"}], '
	'"edges": [], "rationale": "single atomic slice"}'
)

_PLAN_REVIEW_VERDICT_SCHEMA = (
	render_shape_rules(PlanReviewVerdict) + "\n"
	"`approved` is REQUIRED. `findings` is a list of strings (empty when approved). "
	"`amended_plan` is optional (null unless you rewrite the plan yourself). Minimal "
	"VALID example (approved):\n"
	'{"approved": true, "findings": []}\n'
	"Minimal VALID example (rejected with findings):\n"
	'{"approved": false, "findings": ["issue 2 has no acceptance criteria"]}\n'
	"Each finding may instead be a TYPED object {\"text\": str, \"severity\": "
	"\"HIGH\"|\"MEDIUM\"|\"LOW\", \"issue_index\": int|null}; a bare string "
	"defaults to severity HIGH. SEVERITY RUBRIC: HIGH = acceptance unreachable or "
	"boundary breach; MEDIUM = verifiability gap an implementer could exploit; LOW "
	"= tightening. Set issue_index to the 0-based issues[] index a MEDIUM finding "
	"concerns. Typed example:\n"
	'{"approved": false, "findings": [{"text": "issue 2 acceptance is not '
	'CI-checkable", "severity": "MEDIUM", "issue_index": 2}]}'
)


def _pair(system_brief: str, user_payload: str) -> dict[str, str]:
	"""The role return shape (§6.4): a ``{system_brief, user_payload}`` mapping."""
	return {"system_brief": system_brief, "user_payload": user_payload}


def build_interviewer(
	conversation: str, config_answers: dict[str, Any] | None = None
) -> dict[str, str]:
	"""INTERVIEWER (§6.4.1): operator conversation -> ProgramBrief. Pure — no
	transport. ``config_answers`` are the ALREADY-resolved standing answers; the
	interviewer asks the operator only what they do not cover."""
	answered = config_answers or {}
	system_brief = (
		"You are the INTERVIEWER, the strongest-tier planning role. Turn the "
		"operator conversation into a single ProgramBrief. Read the standing config "
		"answers FIRST and ask ONLY questions they do not already answer. You run on "
		"the operator surface, never in a sandbox. Emit exactly one ProgramBrief as "
		"JSON: {goal, constraints[], config_answers{}, operator_notes[]}."
	)
	user_payload = (
		f"STANDING CONFIG ANSWERS:\n{answered}\n\n"
		f"OPERATOR CONVERSATION:\n{conversation}\n\n"
		"Produce the ProgramBrief JSON now."
	)
	return _pair(system_brief, user_payload)


def build_planner(
	brief: ProgramBrief, ws_path: str, *, traps: Callable[[str], str] = _traps_block,
	checkout_view: str = "", ci_runs_lint: bool = False,
) -> dict[str, str]:
	"""PLANNER (§6.4.2): ProgramBrief -> ProgramPlan. The system brief embeds the
	three doctrine blocks; the user payload embeds the workspace TRAPS block sourced
	through the injected ``_traps_block`` seam (``traps=`` overridable in tests, so no
	live workspace read is required). ``ci_runs_lint`` (the target's CI runs a lint command)
	swaps the no-whole-repo-lint rule for the CI-matched one; exactly one is ever present."""
	lint_rule = _CI_MATCHED_LINT_RULE if ci_runs_lint else _NO_WHOLE_REPO_LINT_RULE
	bijection_block = f"{_COVERAGE_BIJECTION_RULE}\n\n" if brief.use_cases else ""
	system_brief = (
		"You are the PLANNER, the strongest-tier planning role. Decompose the "
		"ProgramBrief into a ProgramPlan: issues (each with complexity, model_hint, "
		"priority, labels, acceptance, estimate_pts, scope_tag), edges as "
		"(from_idx, to_idx) prerequisite pairs, and a rationale. Honor these binding "
		"doctrine rules:\n\n"
		f"{_CONSTRUCTOR_CENSUS_RULE}\n\n"
		f"{lint_rule}\n\n"
		f"{_CI_DERIVED_ACCEPTANCE}\n\n"
		f"{bijection_block}"
		f"{_DISCOVERY_GREP_DERIVATION_RULE}\n\n"
		f"{_CROSS_ISSUE_FILE_DEP_RULE}\n\n"
		f"{_BOUNDARIES_PURPOSE_RULE}\n\n"
		f"{SIMPLE_CODE_RULES}\n\n"
		f"{_PROGRAM_PLAN_SCHEMA}\n\n"
		"Emit exactly one ProgramPlan as JSON. DAG validation (cycle check, edge "
		"resolvability, acceptance+scope_tag per issue) runs mechanically after you."
	)
	user_payload = (
		f"PROGRAM BRIEF:\n{brief.model_dump_json()}\n"
		f"{traps(ws_path)}\n\n"
		f"{checkout_view}"
		"Produce the ProgramPlan JSON now."
	)
	return _pair(system_brief, user_payload)


def build_plan_reviewer(plan: ProgramPlan) -> dict[str, str]:
	"""PLAN_REVIEWER (§6.4.3): fresh-context adversarial pass over the plan ->
	PlanReviewVerdict. Pure — no transport."""
	system_brief = (
		"You are the PLAN_REVIEWER, the strongest-tier planning role, running in a "
		"FRESH context. Adversarially red-review the ProgramPlan through four lenses: "
		"claims, dependency-completeness, contract-vs-CI, and file-boundary census "
		"(per the constructor-census trap). Emit exactly one PlanReviewVerdict as "
		"JSON.\n\n"
		f"{_PLAN_REVIEW_VERDICT_SCHEMA}\n\n"
		"Unresolved findings get one bounded amend round back to the PLANNER, then "
		"operator escalation per config."
	)
	user_payload = (
		f"PROGRAM PLAN:\n{plan.model_dump_json()}\n\n"
		"Produce the PlanReviewVerdict JSON now."
	)
	return _pair(system_brief, user_payload)
