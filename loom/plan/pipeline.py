"""§6.4 planning pipeline: validate_plan + run_planning (PROGRAM-PLANNER-SPEC.md §6.4).

Slice b49b-s2-pipeline completes build slice 2: the mechanical DAG validation and the
transport-driven orchestration that turns a ProgramBrief into an approved ProgramPlan
(or a typed escalation). The single injected ``transport`` callable is the ONLY path a
model invocation takes here — no run_agent import, no direct CLI call — so the whole
pipeline is hermetically testable with faked transports (canned ProgramPlan /
PlanReviewVerdict JSON). Any wait on the retry path goes through the injectable
``sleep=`` seam (real time.sleep default, mirroring the
``now=time.time`` convention); the unparseable-retry ledger is the injectable
``ledger=`` seam (no-op default). Reuses the shipped pure ``cycle_check`` and the
shipped role prompt-builders — never re-implemented, never modified.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from loom.config import config
from loom.core.events import (
	event_planner_repo_config_skipped,
	event_planner_repo_config_supplied,
	event_planner_repo_constraints_applied,
	event_planner_repo_constraints_skipped,
	event_planning_checkout_view_skipped,
	event_planning_deterministic_final_repair,
	event_planning_review_round,
)
from loom.jsonrepair import extract_balanced_json
from loom.plan.checkout_view import default_checkout_view
from loom.plan.contracts import PlanReviewVerdict, ProgramBrief, ProgramPlan, ReviewFinding
from loom.plan.drift_lessons import default_drift_lessons
from loom.plan.edges import Edge, cycle_check
from loom.plan.recorded_commands import (
	RecordedCommandsRead,
	bind_recorded_commands,
	binding_block,
	default_recorded_commands,
	recorded_commands_findings,
)
from loom.plan.repo_config_view import (
	NOTE_UNREADABLE,
	read_repo_config_view,
	render_repo_config_view,
)
from loom.plan.repo_constraints import (
	RepoConstraintsRead,
	constraints_block,
	default_repo_constraints,
)
from loom.plan.roles import build_plan_reviewer, build_planner

#: A role prompt is the {system_brief, user_payload} mapping the roles emit; the
#: transport turns one into raw model text (JSON of the role's output contract).
Transport = Callable[[dict[str, str]], str]

_PARSE_RETRIES = 1  # §6.6 S2: unparseable planner output gets ONE bounded re-ask.
_RETRY_BACKOFF_SEC = 0.0  # fixed; real wait routed through the injected sleep= seam.

_SCHEMA_ERROR_LIMIT = 10  # cap pydantic errors fed to the amend round (never a full dump).


def _schema_findings(exc: ValidationError) -> list[str]:
	"""Render a ProgramPlan schema ValidationError as capped amend findings — field
	path + error type only, never the full multi-error str(exc). Mirrors how
	_validation_findings feeds mechanical failures into the ONE amend round."""
	errors = exc.errors()
	findings = [
		f"schema error at '{'.'.join(str(p) for p in e['loc'])}': {e['type']}"
		for e in errors[:_SCHEMA_ERROR_LIMIT]
	]
	if len(errors) > _SCHEMA_ERROR_LIMIT:
		findings.append(f"(+{len(errors) - _SCHEMA_ERROR_LIMIT} more schema error(s))")
	return findings


class PlanValidation(BaseModel):
	"""Typed result of the mechanical DAG validation (§6.4.2: cycle check, edge
	resolvability, every issue has acceptance + scope_tag). Typed, not text — the
	hard rule forbids grepping. ``ok`` is True iff all four failure lists are empty."""

	model_config = ConfigDict(extra="forbid")

	ok: bool
	cycles: list[list[str]] = Field(default_factory=list)
	unresolved_edges: list[tuple[int, int]] = Field(default_factory=list)
	issues_missing_acceptance: list[int] = Field(default_factory=list)
	issues_missing_scope_tag: list[int] = Field(default_factory=list)
	bijection_findings: list[ReviewFinding] = Field(default_factory=list)
	cross_issue_file_findings: list[ReviewFinding] = Field(default_factory=list)
	boundary_acceptance_findings: list[ReviewFinding] = Field(default_factory=list)
	recorded_command_findings: list[ReviewFinding] = Field(default_factory=list)


class PlanEscalation(BaseModel):
	"""Typed non-approval outcome of run_planning (§6.4.3: unresolved -> operator
	escalation). The sibling of an approved ProgramPlan — never a prose marker."""

	model_config = ConfigDict(extra="forbid")

	reason: Literal[
		"planner_unparseable",
		"reviewer_unparseable",
		"review_rejected",
	]
	findings: list[str] = Field(default_factory=list)
	validation: PlanValidation | None = None
	last_plan: ProgramPlan | None = None


def _bijection_findings(plan: ProgramPlan) -> list[ReviewFinding]:
	"""B60 coverage bijection (§6.4.2): when the brief declares use_cases, every use
	case id must be advanced by >=1 issue and every issue must advance >=1 KNOWN use
	case id. Each violation is a typed HIGH ReviewFinding (the same severity semantics
	reviewer findings carry, never a hand-rolled error). Vacuous (returns []) when the
	brief declares no use_cases, so pre-B60 plans validate unchanged."""
	use_cases = plan.brief.use_cases
	if not use_cases:
		return []
	valid_ids = {uc.id for uc in use_cases}
	advanced: set[str] = set()
	for iss in plan.issues:
		advanced.update(iss.advances)
	findings: list[ReviewFinding] = []
	for uc in use_cases:
		if uc.id not in advanced:
			findings.append(
				ReviewFinding(text=f"use case '{uc.id}' is advanced by no issue", severity="HIGH")
			)
	for i, iss in enumerate(plan.issues):
		if not iss.advances or any(a not in valid_ids for a in iss.advances):
			findings.append(
				ReviewFinding(
					text=f"issue {i} ('{iss.title}') advances no known use case (advances={iss.advances})",
					severity="HIGH",
					issue_index=i,
				)
			)
	return findings


def _blocks_reachable(edges: list[tuple[int, int]], n: int) -> set[tuple[int, int]]:
	"""Transitive reachability over the plan's blocks edges (issue-index pairs):
	``(a, b)`` is in the returned set iff issue ``b`` is reachable from issue ``a`` along
	one or more edges. A per-source visited set guards against cycles, so no acyclicity
	is assumed. Pure, no I/O."""
	adj: dict[int, list[int]] = {}
	for a, b in edges:
		adj.setdefault(a, []).append(b)
	reach: set[tuple[int, int]] = set()
	for src in range(n):
		seen: set[int] = set()
		stack = list(adj.get(src, ()))
		while stack:
			node = stack.pop()
			if node in seen:
				continue
			seen.add(node)
			reach.add((src, node))
			stack.extend(adj.get(node, ()))
	return reach


def _cross_issue_file_findings(plan: ProgramPlan) -> list[ReviewFinding]:
	"""Rule (2) in code: a file in the typed file_census of two issues that are NOT
	ordered by a blocks edge (in EITHER direction) is a cross-issue file dependency
	running in parallel — a HIGH finding. read-or-exists pairs (neither writes) do
	not collide. The flat file_census cannot distinguish producer from reader for
	write-mode entries, so ANY blocks PATH (transitive, either direction) clears it (conservative:
	flag only unambiguous unordered shared-file pairs). Vacuous when no issue declares
	a file_census, so pre-B53 plans validate unchanged."""
	findings: list[ReviewFinding] = []
	n = len(plan.issues)
	reach = _blocks_reachable(plan.edges, n)
	for i in range(n):
		census_i = {e.path: e for e in plan.issues[i].declared_constraints.file_census}
		if not census_i:
			continue
		for j in range(i + 1, n):
			if (i, j) in reach or (j, i) in reach:
				continue
			census_j = {e.path: e for e in plan.issues[j].declared_constraints.file_census}
			shared = sorted(set(census_i) & set(census_j))
			for f in shared:
				if not (census_i[f].writes or census_j[f].writes):
					continue
				findings.append(
					ReviewFinding(
						text=(
							f"file '{f}' is in the file_census of parallel issues "
							f"{i} ('{plan.issues[i].title}') and {j} "
							f"('{plan.issues[j].title}') with no blocks edge between them"
						),
						severity="HIGH",
						issue_index=i,
					)
				)
	return findings


#: A boundary loom can prove an edit against is a FILE path or code SYMBOL — a single
#: whitespace-free token of identifier/path chars (e.g. 'tests/test_plan_cli.py',
#: 'loom.core.graph', '_boundary_acceptance_findings'). A boundary phrased as a prose
#: compliance RULE (e.g. 'no benchmark comparison in the new section') is NOT such a
#: token, and an acceptance criterion that restates it verbatim is legitimate compliance,
#: never a demand to edit a forbidden file. Pinned to captured boundary shapes.
_FILE_OR_SYMBOL_TOKEN_RE = re.compile(r"[\w./-]+")


def _is_file_or_symbol_token(boundary: str) -> bool:
	"""True iff a boundary names a single FILE path or code SYMBOL token (whitespace-free,
	identifier/path chars only) rather than a free-prose compliance RULE that an acceptance
	criterion may legitimately restate."""
	return bool(_FILE_OR_SYMBOL_TOKEN_RE.fullmatch(boundary.strip()))


def _boundary_acceptance_findings(plan: ProgramPlan) -> list[ReviewFinding]:
	"""plan-reviewer-forbidden-symbol-refusal: the internal contradiction that let run
	78dd3900 be dispatched to edit a file its own contract forbade. For each issue, an
	acceptance criterion that NAMES (verbatim substring) a token the issue's own
	``declared_constraints.boundaries`` forbids editing is a HIGH ReviewFinding — the
	criterion demands proving behavior in a module the plan itself walls off. Exact
	substring membership only (no regex symbol-shape heuristic); vacuous when an issue
	declares no boundaries, so pre-B53 plans validate unchanged."""
	findings: list[ReviewFinding] = []
	for i, iss in enumerate(plan.issues):
		boundaries = [b for b in iss.declared_constraints.boundaries if b]
		if not boundaries:
			continue
		for crit in iss.acceptance:
			for b in boundaries:
				if not _is_file_or_symbol_token(b):
					continue
				if b in crit:
					findings.append(
						ReviewFinding(
							text=(
								f"issue {i} ('{iss.title}') acceptance criterion names "
								f"'{b}', which its own boundaries forbid editing: {crit!r}"
							),
							severity="HIGH",
							issue_index=i,
						)
					)
	return findings


def validate_plan(
	plan: ProgramPlan, recorded_commands: dict[str, list[str]] | None = None,
) -> PlanValidation:
	"""Mechanical validation of a ProgramPlan (§6.4.2), reusing the shipped pure
	``cycle_check`` (never re-implemented). Node ids are the issue indices as
	strings; edges are (from_idx, to_idx) index pairs. An edge whose endpoint is not
	a valid issue index is unresolvable and excluded from the cycle scan."""
	n = len(plan.issues)
	unresolved = [(a, b) for (a, b) in plan.edges if not (0 <= a < n and 0 <= b < n)]
	unresolved_set = set(unresolved)
	edges = [
		Edge(program_id="", from_issue_id=str(a), to_issue_id=str(b))
		for (a, b) in plan.edges
		if (a, b) not in unresolved_set
	]
	cycles = cycle_check(edges)
	missing_acceptance = [i for i, iss in enumerate(plan.issues) if not iss.acceptance]
	missing_scope_tag = [i for i, iss in enumerate(plan.issues) if not iss.scope_tag]
	bijection = _bijection_findings(plan)
	cross_file = _cross_issue_file_findings(plan)
	boundary = _boundary_acceptance_findings(plan)
	recorded = recorded_commands_findings(plan, recorded_commands or {})
	return PlanValidation(
		ok=not (
			cycles or unresolved or missing_acceptance or missing_scope_tag
			or bijection or cross_file or boundary or recorded
		),
		cycles=cycles,
		unresolved_edges=unresolved,
		issues_missing_acceptance=missing_acceptance,
		issues_missing_scope_tag=missing_scope_tag,
		bijection_findings=bijection,
		cross_issue_file_findings=cross_file,
		boundary_acceptance_findings=boundary,
		recorded_command_findings=recorded,
	)


def _validation_findings(v: PlanValidation) -> list[str]:
	"""Render a PlanValidation's failures as the amend-round findings list."""
	out: list[str] = []
	if v.cycles:
		out.append(f"dependency cycle(s): {v.cycles}")
	if v.unresolved_edges:
		out.append(f"unresolvable edge(s): {v.unresolved_edges}")
	if v.issues_missing_acceptance:
		out.append(f"issues missing acceptance: {v.issues_missing_acceptance}")
	if v.issues_missing_scope_tag:
		out.append(f"issues missing scope_tag: {v.issues_missing_scope_tag}")
	if v.bijection_findings:
		out.extend(_ordered_finding_texts(v.bijection_findings))
	if v.cross_issue_file_findings:
		out.extend(_ordered_finding_texts(v.cross_issue_file_findings))
	if v.boundary_acceptance_findings:
		out.extend(_ordered_finding_texts(v.boundary_acceptance_findings))
	if v.recorded_command_findings:
		out.extend(_ordered_finding_texts(v.recorded_command_findings))
	return out


def _noop_ledger(record: dict[str, Any]) -> None:
	"""Default ledger seam — no-op. Tests/orchestrator inject a recording seam so the
	unparseable-retry is observable (§6.6 S2: unparseable -> ledgered retry)."""


def _amended_prompt(prompt: dict[str, str], findings: list[str]) -> dict[str, str]:
	"""Compose the ONE amend re-ask by appending the findings to the PLANNER's
	existing role prompt — reuses build_planner's text, never duplicates it."""
	addendum = (
		"\n\nAMEND — resolve these validation/review findings and re-emit the full "
		"ProgramPlan JSON:\n" + "\n".join(f"- {f}" for f in findings)
	)
	return {
		"system_brief": prompt["system_brief"],
		"user_payload": prompt["user_payload"] + addendum,
	}


def _plan_from_transport(
	transport: Transport,
	prompt: dict[str, str],
	*,
	sleep: Callable[[float], None],
	ledger: Callable[[dict[str, Any]], None],
) -> tuple[ProgramPlan | None, list[str] | None]:
	"""Invoke the transport for a ProgramPlan. Returns ``(plan, None)`` on a parse;
	``(None, findings)`` when a body EXTRACTS as JSON but fails ProgramPlan schema
	validation (amendable — the caller feeds the capped findings into the single amend
	round); ``(None, None)`` when still UNPARSEABLE after the ONE bounded retry (each
	unparseable body ledgered before the re-ask)."""
	for attempt in range(_PARSE_RETRIES + 1):
		raw = transport(prompt)
		try:
			return ProgramPlan.model_validate_json(raw), None
		except ValidationError:
			repaired = extract_balanced_json(raw)
			if repaired is not None:
				try:
					return ProgramPlan.model_validate_json(repaired), None
				except ValidationError as schema_exc:
					return None, _schema_findings(schema_exc)
			try:
				ProgramPlan.model_validate_json(raw)
			except ValidationError as parse_exc:
				ledger({"stage": "planner", "attempt": attempt, "error": str(parse_exc)})
			if attempt < _PARSE_RETRIES:
				sleep(_RETRY_BACKOFF_SEC)
	return None, None


def _verdict_reask_prompt(prompt: dict[str, str], findings: list[str]) -> dict[str, str]:
	"""Compose the ONE reviewer schema-repair re-ask by appending the capped pydantic
	errors to the PLAN_REVIEWER's existing prompt — reuses build_plan_reviewer's text,
	mirroring the planner's _amended_prompt routing shape."""
	addendum = (
		"\n\nSCHEMA REPAIR — your previous response failed PlanReviewVerdict "
		"validation. Fix these errors and re-emit ONLY the PlanReviewVerdict JSON:\n"
		+ "\n".join(f"- {f}" for f in findings)
	)
	return {
		"system_brief": prompt["system_brief"],
		"user_payload": prompt["user_payload"] + addendum,
	}


def _verdict_from_transport(
	prompt: dict[str, str], transport: Transport
) -> tuple[PlanReviewVerdict | None, list[str] | None]:
	"""Invoke the transport for a PlanReviewVerdict. Returns ``(verdict, None)`` on a
	parse; ``(None, findings)`` when the body EXTRACTS as JSON but fails PlanReviewVerdict
	schema (re-askable — capped pydantic errors); ``(None, None)`` when the body does not
	extract as JSON at all (unparseable — escalate, no re-ask)."""
	raw = transport(prompt)
	try:
		return PlanReviewVerdict.model_validate_json(raw), None
	except ValidationError:
		repaired = extract_balanced_json(raw)
		if repaired is not None:
			try:
				return PlanReviewVerdict.model_validate_json(repaired), None
			except ValidationError as schema_exc:
				return None, _schema_findings(schema_exc)
		return None, None


def _review(transport: Transport, plan: ProgramPlan) -> PlanReviewVerdict | None:
	"""Invoke the transport for a PlanReviewVerdict over ``plan``. A body that EXTRACTS
	as JSON but fails PlanReviewVerdict schema gets exactly ONE bounded re-ask carrying
	the capped pydantic errors (mirroring the planner amend round) before the
	reviewer_unparseable escalation. Returns None when the first body does not extract as
	JSON at all (no re-ask) or when the single re-ask still fails (schema or extraction)."""
	prompt = build_plan_reviewer(plan)
	verdict, findings = _verdict_from_transport(prompt, transport)
	if verdict is not None:
		return verdict
	if findings is None:
		return None
	verdict2, _ = _verdict_from_transport(_verdict_reask_prompt(prompt, findings), transport)
	return verdict2


_SEVERITY_RANK = {"HIGH": 0, "MEDIUM": 1, "LOW": 2}


def _ordered_finding_texts(findings: list[ReviewFinding]) -> list[str]:
	"""Render reviewer findings HIGH-first as severity-tagged strings for the amend
	prompt (b49h — the amend round leads with the blocking findings). Stable sort keeps
	within-severity order; each line is ``[SEVERITY] text``."""
	ordered = sorted(findings, key=lambda f: _SEVERITY_RANK[f.severity])
	return [f"[{f.severity}] {f.text}" for f in ordered]


def _carry_nonblocking(plan: ProgramPlan, findings: list[ReviewFinding]) -> ProgramPlan:
	"""Approve ``plan`` while carrying its non-blocking (MEDIUM/LOW) findings forward so
	they are never lost (b49h): a MEDIUM finding naming a valid issue_index is appended to
	that issue's need as a typed reviewer-note; every other MEDIUM/LOW finding rides on
	plan.rationale. Returns a deep copy — the input plan is not mutated."""
	out = plan.model_copy(deep=True)
	notes: list[str] = []
	for f in findings:
		note = f"[reviewer:{f.severity}] {f.text}"
		if (
			f.severity == "MEDIUM"
			and f.issue_index is not None
			and 0 <= f.issue_index < len(out.issues)
		):
			issue = out.issues[f.issue_index]
			issue.need = f"{issue.need}\n{note}"
		else:
			notes.append(note)
	if notes:
		joined = "\n".join(notes)
		out.rationale = f"{out.rationale}\n{joined}" if out.rationale else joined
	return out


def _repo_config_block(
	ws_path: str, head_commit: str, ledger: Callable[[dict[str, Any]], None],
) -> tuple[str, bool]:
	"""(the target head commit and repository configuration block, whether the target's CI
	runs a lint command); one typed event per call."""
	view = read_repo_config_view(ws_path, head_commit)
	if view.skip_reason is not None:
		ledger({"kind": event_planner_repo_config_skipped, "reason": view.skip_reason,
				"checkout": ws_path, "error": view.error})
		return "", False
	files = [*view.test_files, *view.ci_files]
	ledger({"kind": event_planner_repo_config_supplied, "head_commit": view.head_commit,
			"test_files": [f.path for f in view.test_files],
			"ci_files": [f.path for f in view.ci_files],
			"truncated": [f.path for f in files if f.truncated],
			"unreadable": [f.path for f in files if f.note == NOTE_UNREADABLE]})
	return render_repo_config_view(view), bool(view.ci_lint_commands)


def run_planning(
	brief: ProgramBrief,
	transport: Transport,
	*,
	ws_path: str = "",
	traps: Callable[[str], str] | None = None,
	sleep: Callable[[float], None] | None = None,
	ledger: Callable[[dict[str, Any]], None] | None = None,
	max_rounds: int | None = None,
	checkout_view: Callable[[ProgramBrief, str], str] = default_checkout_view,
	drift_lessons: Callable[[], str] = default_drift_lessons,
	recorded_commands: Callable[[ProgramBrief], RecordedCommandsRead] = default_recorded_commands,
	repo_constraints: Callable[[ProgramBrief], RepoConstraintsRead] = default_repo_constraints,
	head_commit: str = "",
) -> ProgramPlan | PlanEscalation:
	"""Drive PLANNER -> validate_plan -> PLAN_REVIEWER through a BOUNDED, repeatable
	amend loop (planner-reviewer-bounded-rounds): up to ``max_rounds`` planner⇄reviewer
	rounds (default config().planning_max_rounds == 3) feed each round's findings —
	severity-tagged, HIGH-first — back to the PLANNER. One typed
	``event_planning_review_round`` is emitted per round through the ``ledger=`` seam.
	Escalation to a human fires ONLY when a round's findings repeat the prior round's
	verbatim (no forward progress) or the round cap is exhausted; an approving verdict
	returns the plan and a post-amend review with only MEDIUM/LOW findings approves
	with carriage (b49h). ``transport`` is the ONLY model-invocation path.
	``sleep=`` / ``ledger=`` / ``traps=`` are the injectable seams."""
	_sleep = sleep or time.sleep
	_ledger = ledger or _noop_ledger
	_rounds = max_rounds if max_rounds is not None else config().planning_max_rounds
	view_text = ""
	if config().planning_checkout_view:
		if ws_path:
			view_text = checkout_view(brief, ws_path)
		else:
			_ledger({
				"kind": event_planning_checkout_view_skipped,
				"reason": "no target-repo checkout path provided to the planning stage",
			})
	config_block, ci_runs_lint = _repo_config_block(ws_path, head_commit, _ledger)
	view_text += config_block
	planner_prompt = (
		build_planner(
			brief, ws_path, traps=traps, checkout_view=view_text, ci_runs_lint=ci_runs_lint)
		if traps is not None
		else build_planner(brief, ws_path, checkout_view=view_text, ci_runs_lint=ci_runs_lint)
	)
	lessons_block = drift_lessons()
	if lessons_block:
		planner_prompt = {
			"system_brief": planner_prompt["system_brief"],
			"user_payload": planner_prompt["user_payload"] + lessons_block,
		}
	recorded: dict[str, list[str]] = {}
	if config().plan_check_recorded_commands:
		recorded = bind_recorded_commands(brief, recorded_commands, _ledger)
		recorded_block = binding_block(recorded)
		if recorded_block:
			planner_prompt = {
				"system_brief": planner_prompt["system_brief"],
				"user_payload": planner_prompt["user_payload"] + recorded_block,
			}
	if config().planner_repo_constraints:
		read = repo_constraints(brief)
		if read.skip_reason is not None:
			_ledger({"kind": event_planner_repo_constraints_skipped,
					"reason": read.skip_reason, "repo": read.repo})
		elif read.constraints:
			_ledger({"kind": event_planner_repo_constraints_applied,
					"repo": read.repo, "count": len(read.constraints)})
			planner_prompt = {
				"system_brief": planner_prompt["system_brief"],
				"user_payload": planner_prompt["user_payload"]
				+ constraints_block(read.repo, read.constraints),
			}

	plan, schema_findings = _plan_from_transport(
		transport, planner_prompt, sleep=_sleep, ledger=_ledger
	)
	if plan is None and schema_findings is None:
		return PlanEscalation(reason="planner_unparseable")

	# First-pass findings: the state the planner must fix in round 1.
	if plan is None:
		# Extractable-but-schema-invalid: feed the capped pydantic errors into the loop.
		findings = schema_findings
	else:
		plan.brief = brief  # B53 typed-carrier stamp (authoritative loaded brief).
		validation = validate_plan(plan, recorded)
		if validation.ok:
			verdict = _review(transport, plan)
			if verdict is None:
				return PlanEscalation(reason="reviewer_unparseable", last_plan=plan)
			if verdict.approved:
				return plan
			if not any(f.severity == "HIGH" for f in verdict.findings):
				# First-pass review with only MEDIUM/LOW findings approves with
				# carriage, matching the amend-loop path (no wasted amend round).
				return _carry_nonblocking(plan, verdict.findings)
			findings = _ordered_finding_texts(verdict.findings)
		else:
			findings = _validation_findings(validation)
	last_plan: ProgramPlan | None = plan

	# Bounded, repeatable planner⇄reviewer amend loop.
	prev_findings: list[str] | None = None
	for round_index in range(1, _rounds + 1):
		repeat = prev_findings is not None and findings == prev_findings
		_ledger({
			"kind": event_planning_review_round,
			"round": round_index,
			"findings": findings,
			"repeat": repeat,
		})
		if repeat:
			return PlanEscalation(
				reason="review_rejected", findings=findings, last_plan=last_plan
			)
		prev_findings = findings

		amended, _ = _plan_from_transport(
			transport, _amended_prompt(planner_prompt, findings), sleep=_sleep, ledger=_ledger
		)
		if amended is None:
			return PlanEscalation(
				reason="planner_unparseable", findings=findings, last_plan=last_plan
			)
		amended.brief = brief  # B53 typed-carrier stamp (mirrors the first-pass stamp).
		last_plan = amended
		validation = validate_plan(amended, recorded)
		if not validation.ok:
			findings = _validation_findings(validation)
			continue
		verdict = _review(transport, amended)
		if verdict is None:
			return PlanEscalation(reason="reviewer_unparseable", last_plan=amended)
		if verdict.approved:
			return amended
		if not any(f.severity == "HIGH" for f in verdict.findings):
			# Only MEDIUM/LOW survive: approve carrying the non-blocking findings (b49h).
			return _carry_nonblocking(amended, verdict.findings)
		findings = _ordered_finding_texts(verdict.findings)

	# Round cap exhausted with blocking findings still outstanding. When the ONLY
	# outstanding findings are deterministic (validate_plan, not the model reviewer), they
	# never reached the planner as an amend round -- the loop would escalate with zero
	# repair attempted. Grant ONE bounded extra amend before escalating, gated behind a
	# default-off knob (deterministic-final-finding-repair-pass). Typed predicate, not text:
	# validate_plan(last_plan).ok is False iff the final round ended on a validation failure;
	# model-authored HIGH findings only reach here with a plan that PASSED validation, so
	# they are excluded (criterion 2). Bounded to exactly one pass -- no loop (criterion 3).
	if (
		config().planning_deterministic_final_repair
		and last_plan is not None
		and not validate_plan(last_plan, recorded).ok
	):
		_ledger({"kind": event_planning_deterministic_final_repair, "findings": findings})
		amended, _ = _plan_from_transport(
			transport, _amended_prompt(planner_prompt, findings), sleep=_sleep, ledger=_ledger
		)
		if amended is None:
			return PlanEscalation(
				reason="planner_unparseable", findings=findings, last_plan=last_plan
			)
		amended.brief = brief
		last_plan = amended
		validation = validate_plan(amended, recorded)
		if validation.ok:
			verdict = _review(transport, amended)
			if verdict is None:
				return PlanEscalation(reason="reviewer_unparseable", last_plan=amended)
			if verdict.approved:
				return amended
			if not any(f.severity == "HIGH" for f in verdict.findings):
				return _carry_nonblocking(amended, verdict.findings)
			findings = _ordered_finding_texts(verdict.findings)
		else:
			findings = _validation_findings(validation)

	return PlanEscalation(reason="review_rejected", findings=findings, last_plan=last_plan)
