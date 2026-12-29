"""§6.2 typed planner contracts (PROGRAM-PLANNER-SPEC.md §6.2).

Planner/reviewer hand-offs are these pydantic objects serialized — never prose
markers (hard rule: typed contracts, not markers). All models use
``extra='forbid'`` so an unknown field fails loud instead of being dropped.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class UseCase(BaseModel):
	"""B60 typed acceptance use case: one actor-driven scenario with its expected
	observable outcome. Additive on ProgramBrief — briefs without use_cases validate
	unchanged."""

	model_config = ConfigDict(extra="forbid")

	id: str
	actor: str
	scenario: str
	expected_outcome: str = Field(description="expected observable outcome")


class ProgramBrief(BaseModel):
	model_config = ConfigDict(extra="forbid")

	goal: str
	constraints: list[str] = Field(default_factory=list)
	config_answers: dict[str, Any] = Field(default_factory=dict)
	operator_notes: list[str] = Field(default_factory=list)
	use_cases: list[UseCase] = Field(default_factory=list)
	# frozen-files: exact repo-relative paths the program's runs must never change. Additive/
	# optional -- briefs without it validate to an equal object (empty list). Shape is
	# normalized at brief load by loom.plan.brief_shape.normalize_brief (typed event per fix).
	frozen_files: list[str] = Field(default_factory=list)
	# brief-library-deliverable-declaration: typed declaration that the program's deliverable
	# is a library. Additive/optional -- briefs without it validate to an equal object (False).
	library_deliverable: bool = False


class DownstreamNode(BaseModel):
	"""One program-DAG node downstream of a launched node — an issue this node's
	blocks-edge points at (edges where from_issue_id == the launched node). A
	program-DAG node id IS its Plane issue UUID in loom, so node_id == issue_id
	today; both are carried as distinct typed fields so the consuming wiring gate
	can match either. Additive/optional on RunBrief — briefs without it validate."""

	model_config = ConfigDict(extra="forbid")

	node_id: str
	issue_id: str


class RunBrief(BaseModel):
	"""Typed run-input carrier of the program slug + acceptance use cases threaded
	from a run's inputs to the graph_main call site (compression-safe: binding data
	rides a typed field, never prose). Absent brief == None end-to-end."""

	model_config = ConfigDict(extra="forbid")

	program: str = Field(description="program slug")
	use_cases: list[UseCase] = Field(default_factory=list)
	program_downstream: list[DownstreamNode] = Field(default_factory=list)
	# merge-policy-tier-per-project: the brief's config_answers.risk_tier, threaded as
	# a typed field so the ship-time merge tier is per project, never re-derived from
	# prose. None == the brief declared none (plan-config.yaml decides). Additive/
	# optional -- briefs without it validate.
	risk_tier: str | None = None
	# per-project-approval-policy: the brief's config_answers.approval_policy, threaded as
	# a typed field so the ship-approval decision is per project, never re-derived from
	# prose. None == the brief declared none (config().ship_approval decides). Additive/
	# optional -- briefs without it validate.
	approval_policy: str | None = None
	# frozen-files: the brief's frozen_files threaded as a typed field to the graph's
	# plan-time refusal + push guard. Additive/optional -- briefs without it validate.
	frozen_files: list[str] = Field(default_factory=list)
	# brief-library-deliverable-declaration: the brief's library_deliverable threaded as a typed
	# field to the wiring (dead-code) gate context. Additive/optional -- persisted runs validate.
	library_deliverable: bool = False
	# node-constraints-on-run-brief: THIS node's declared file census + boundaries
	# (DeclaredConstraints, B53) copied verbatim by runner_launch._launch from the
	# issue_declared_constraints row. Empty == the node declared none. Additive/optional --
	# briefs and persisted runs without them validate.
	declared_file_census: list[FileCensusEntry] = Field(default_factory=list)
	declared_boundaries: list[str] = Field(default_factory=list)


def risk_tier_of(config_answers: dict[str, Any]) -> str | None:
	"""The brief's declared merge risk tier (config_answers.risk_tier), stripped, or
	None when absent/empty -- the ONE reader every RunBrief construction site uses."""
	raw = config_answers.get("risk_tier")
	if raw is None:
		return None
	text = str(raw).strip()
	return text or None


def approval_policy_of(config_answers: dict[str, Any]) -> str | None:
	"""The brief's declared per-project ship-approval policy (config_answers.approval_policy),
	stripped, or None when absent/empty -- the ONE reader every RunBrief construction site uses."""
	raw = config_answers.get("approval_policy")
	if raw is None:
		return None
	text = str(raw).strip()
	return text or None


def run_brief_of(brief: ProgramBrief) -> RunBrief:
	"""The ONE ProgramBrief -> RunBrief builder every program launch path calls (CLI
	`execute`, CLI `tick`, server idle advance), so a brief field cannot be dropped by
	one path alone. program_downstream is per-node and stays runner_launch's to fill."""
	return RunBrief(
		program=str(brief.config_answers.get("program") or ""),
		use_cases=brief.use_cases,
		risk_tier=risk_tier_of(brief.config_answers),
		approval_policy=approval_policy_of(brief.config_answers),
		frozen_files=brief.frozen_files,
		library_deliverable=brief.library_deliverable,
	)


FileCensusMode =Literal["create", "modify", "read-or-exists"]
_WRITE_MODES = frozenset({"create", "modify"})


class FileCensusEntry(BaseModel):
	"""One typed file-census entry (B53 extension): repo-relative path + the mode an
	issue touches it in. read-or-exists = read/existence-check only (no write);
	create/modify are writes. Absent mode defaults to modify — WRITE-conservative so
	pre-migration bare-string censuses stay collision-conservative."""

	model_config = ConfigDict(extra="forbid")

	path: str
	mode: FileCensusMode = "modify"

	@property
	def writes(self) -> bool:
		return self.mode in _WRITE_MODES


class DeclaredConstraints(BaseModel):
	"""Operator/planner-declared constraints that must survive every model hop as
	TYPED data (B53): a file census, boundary list, and acceptance pins. Prose may
	summarize them, but this typed field is the lossless carrier."""

	model_config = ConfigDict(extra="forbid")

	file_census: list[FileCensusEntry] = Field(default_factory=list)
	boundaries: list[str] = Field(default_factory=list)
	acceptance_pins: list[str] = Field(default_factory=list)

	@field_validator("file_census", mode="before")
	@classmethod
	def _coerce_census(cls, v: Any) -> Any:
		"""Bare-string entry (legacy) -> FileCensusEntry with WRITE-conservative default
		mode. Dicts / FileCensusEntry items pass through. Mirrors ReviewFinding._coerce_findings."""
		if isinstance(v, list):
			return [{"path": item} if isinstance(item, str) else item for item in v]
		return v


class IssueSpec(BaseModel):
	model_config = ConfigDict(extra="forbid")

	title: str
	need: str
	complexity: Literal["mechanical", "standard", "hard"]
	model_hint: str
	priority: str
	labels: list[str] = Field(default_factory=list)
	acceptance: list[str] = Field(default_factory=list)
	estimate_pts: int
	scope_tag: str
	advances: list[str] = Field(default_factory=list)
	declared_constraints: DeclaredConstraints = Field(default_factory=DeclaredConstraints)


class ProgramPlan(BaseModel):
	model_config = ConfigDict(extra="forbid")

	brief: ProgramBrief
	issues: list[IssueSpec] = Field(default_factory=list)
	edges: list[tuple[int, int]] = Field(default_factory=list)
	rationale: str = ""
	planned_against_commit: str = ""


class ReviewFinding(BaseModel):
	"""A single plan-review finding carrying a typed severity (b49h). HIGH blocks
	(acceptance unreachable / boundary breach); MEDIUM/LOW are non-blocking and ride
	forward onto the plan. ``issue_index`` names the 0-based issues[] entry a MEDIUM
	finding concerns so it can be appended to that issue's need."""

	model_config = ConfigDict(extra="forbid")

	text: str
	severity: Literal["HIGH", "MEDIUM", "LOW"] = "HIGH"
	issue_index: int | None = None


class PlanReviewVerdict(BaseModel):
	model_config = ConfigDict(extra="forbid")

	approved: bool
	findings: list[ReviewFinding] = Field(default_factory=list)
	amended_plan: ProgramPlan | None = None

	@field_validator("findings", mode="before")
	@classmethod
	def _coerce_findings(cls, v: Any) -> Any:
		"""Accept a bare-string findings list (legacy + reviewer shorthand): each str
		becomes a HIGH ReviewFinding. Non-str items (dict / ReviewFinding) pass through."""
		if isinstance(v, list):
			return [{"text": item} if isinstance(item, str) else item for item in v]
		return v
