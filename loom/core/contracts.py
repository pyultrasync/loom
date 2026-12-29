"""Typed contracts — every agent hand-off is a pydantic-validated schema (V2 doctrine).

Contracts travel two ways:
1. Inside the LangGraph checkpointer (execution source of truth).
2. Embedded in Plane issue descriptions (work source of truth) —
   ``embed_contract`` / ``extract_contract`` are the ONLY codec.
   Extraction is strict and fails loud (SIMULATION E7): exactly one token,
   valid payload, schema-validated. Never guess, never repair silently.

**Transport-hostile encoding (red-review Phase C #5).** Plane's rich-text
serializer (TipTap/ProseMirror) rewrites ``description_html``: literal
newlines inside ``<pre>`` do not survive, and ``& < > "`` get entity-escaped.
A newline-anchored JSON fence therefore round-trips in a fake and detonates
against the live API. The wire form is instead a SINGLE-LINE, entity-safe
token::

    [loom-contract]:<urlsafe-base64 of the compact JSON>

base64url's alphabet (A–Z a–z 0–9 - _ =) contains nothing HTML-escapable and
no whitespace, so the payload survives escaping, entity round-trips, and
newline mangling. Extraction unescapes entities and strips inserted markup
before matching, so it also tolerates ``<br>``/``</p>`` injection.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from pydantic.json_schema import SkipJsonSchema

from loom.plan.contracts import FileCensusEntry

CONTRACT_TOKEN_PREFIX = "[loom-contract]:"
CONTRACT_TOKEN_SUFFIX = ":[/loom-contract]"
# Delimited on BOTH ends: after markup stripping, adjacent prose would
# otherwise fuse onto the payload (base64url's alphabet is alphanumeric, so
# there is no self-terminating boundary). `[ ] / :` are not HTML-escaped.
_TOKEN_RE = re.compile(r"\[loom-contract\]:([A-Za-z0-9_=-]+):\[/loom-contract\]")
_TAG_RE = re.compile(r"<[^>]+>")


class ContractError(ValueError):
    """A contract could not be embedded/extracted/validated. Always fatal."""


class PlaneRef(BaseModel):
    """Where this contract lives in Plane (empty until materialized)."""

    project_id: str = ""
    issue_id: str = ""


class TaskContract(BaseModel):
    """One implementer task — the smallest unit of delegated work."""

    plan_slug: str
    profile: str = "code-edit"  # code-edit | test-writer | refactor | docs
    instructions: str
    allowed_files: list[str]
    tests_to_pass: list[str] = Field(default_factory=list)
    plane: PlaneRef = Field(default_factory=PlaneRef)


class WiringConsumer(BaseModel):
    """How a NEW production symbol this plan introduces gets consumed — the
    binding TYPED declaration the wave gate and defer generator read (never
    prose a model could drop). Name the symbol, then declare its consumer as
    EITHER ``import_site`` (an existing/updated production module the diff
    creates or updates that imports it) OR ``inventory_tag`` (the future
    consumer plan slug that will import it). Both consumer forms are optional
    individually but at least one is required — an entry naming a symbol with no
    consumer is malformed and fails loud (``extra='forbid'`` too). Whether a
    plan NEEDS an entry is the gate's job, not this schema's; a contract with an
    empty list stays valid."""

    model_config = ConfigDict(extra="forbid")

    symbol: str = Field(min_length=1, description="new production symbol/module introduced")
    import_site: str | None = None
    inventory_tag: str | None = None

    @model_validator(mode="after")
    def _consumer_declared(self) -> WiringConsumer:
        if self.import_site is None and self.inventory_tag is None:
            raise ValueError(
                "wiring consumer must declare at least one of import_site or inventory_tag"
            )
        return self


class ParkRefusal(BaseModel):
    """park-refusal-routes-to-build: when a VP park claim is CONTRADICTED at
    HEAD, the plan re-enters the build path carrying this TYPED refutation so the
    implementer sees it in-context (never a prose marker a model hop could drop).
    ``extra='forbid'`` keeps the payload exact."""

    model_config = ConfigDict(extra="forbid")

    blocked_reason: str
    check_command: str
    check_output: str


class PlanContract(BaseModel):
    """One plan (Plane parent issue) — a scoped, bounded deliverable."""

    slug: str
    title: str
    objective: str
    allowed_files: list[str]
    forbidden_files: list[str] = Field(default_factory=list)
    depends_on: list[str] = Field(default_factory=list)
    tasks: list[TaskContract] = Field(default_factory=list)
    plane: PlaneRef = Field(default_factory=PlaneRef)
    wiring_consumers: list[WiringConsumer] = Field(default_factory=list)
    park_refusal: ParkRefusal | None = None
    file_census: list[FileCensusEntry] = Field(default_factory=list)
    # run-contract-seeded-from-node-census: the node's declared boundaries (prose compliance
    # constraints, B53) carried typed + verbatim. Hidden from the VP-facing schema and omitted
    # from every dump while empty, so an unseeded contract is byte-identical to today.
    declared_boundaries: SkipJsonSchema[list[str]] = Field(
        default_factory=list, exclude_if=lambda v: not v)

    @model_validator(mode="after")
    def _allowed_forbidden_disjoint(self) -> PlanContract:
        overlap = set(self.allowed_files) & set(self.forbidden_files)
        if overlap:
            raise ValueError(f"allowed_files ∩ forbidden_files must be empty, got: {sorted(overlap)}")
        return self


class SatisfiedPlan(BaseModel):
    """A roadmap entry the VP declares ALREADY DONE at HEAD (B25). Carries no
    work: the graph moves its issue Scoped→Done and never provisions a worktree.
    Satisfaction is this typed variant ONLY — never inferred from HEAD evidence.

    ``extra='forbid'`` makes the union DISJOINT for real: a payload carrying
    BOTH satisfied_reason and blocked_reason (models emit exactly this when
    uncertain) must fail validation loud, not silently resolve to the leftmost
    variant and mark a blocked plan terminally Done (red-review F-B25-1)."""

    model_config = ConfigDict(extra="forbid")

    slug: str
    satisfied_reason: str


class SatisfiedUnverified(BaseModel):
    """B60 verdict-gate ledger record: a satisfied-by-existing-machinery plan
    whose issue mapped to NO battery scenario, so the satisfied verdict could
    not be probed. Typed carriage (never a prose marker): the debt is visible in
    the EventLedger with the plan slug and why it went unverified."""

    model_config = ConfigDict(extra="forbid")

    slug: str
    reason: str = "no scenario mapped"


class SatisfiedVerdict(BaseModel):
    """loom-satisfied-verdict-ledger-row: durable, self-explaining trail of one
    satisfied-verdict resolution. Exactly the eight declared fields; extra fails
    loud. Appended once per resolution by _resolve_satisfied on every branch."""

    model_config = ConfigDict(extra="forbid")

    run_id: str
    slug: str
    probe_constructed: bool
    probe_verdict: str | None
    scenario_id_or_none: str | None
    battery_dir_resolved: bool
    has_use_cases: bool
    decision: Literal["refused", "passed", "not_constructed", "unmapped"]


class ParkedPlan(BaseModel):
    """A roadmap entry the VP declares BLOCKED (B25). The graph moves its issue
    to Blocked with the reason as a comment and records it in state.parked; the
    implementer is never invoked. No requeue/retry logic here (that is B26).
    ``extra='forbid'``: see SatisfiedPlan — keeps the union disjoint."""

    model_config = ConfigDict(extra="forbid")

    slug: str
    blocked_reason: str


class ParkCheckEvidence(BaseModel):
    """park-evidence-gate ledger detail: the park-claim verifier's verdict on a
    VP park, checked against the run's OWN clone. One typed row per park —
    kind=park_refused (CONTRADICTED, park routed to build), park_verified
    (CONFIRMED, output attached), or park_unverified (NO_CLAIM free-text debt).
    command/output are empty for NO_CLAIM. Never a prose marker."""

    model_config = ConfigDict(extra="forbid")

    slug: str
    blocked_reason: str
    verdict: str
    check_command: str = ""
    check_output: str = ""
    routed_to_build: bool = False


class RoadmapContract(BaseModel):
    """The VP's output — the full set of plans for a run.

    ``plans`` is a union: ordinary PlanContract work plus the B25 already-done
    (SatisfiedPlan) / blocked (ParkedPlan) variants. The three are DISJOINT by
    required fields (PlanContract requires title/objective/allowed_files; the
    variants require satisfied_reason / blocked_reason and share no such field),
    so pydantic's smart-union resolves an ordinary PlanContract payload to
    exactly a PlanContract — a plain-PlanContract roadmap deserializes to the
    identical objects as before B25."""

    need: str
    plans: list[PlanContract | SatisfiedPlan | ParkedPlan]

    @model_validator(mode="after")
    def _unique_slugs(self) -> RoadmapContract:
        slugs = [p.slug for p in self.plans]
        if len(slugs) != len(set(slugs)):
            raise ValueError(f"plan slugs must be unique, got: {slugs}")
        return self


def census_write_paths(file_census: list[FileCensusEntry]) -> list[str]:
    """Repo-relative paths of every WRITE-mode (create/modify) census entry, in
    order, deduplicated. On-disk existence is DELIBERATELY never consulted: a
    create-mode entry for a not-yet-existing file is INCLUDED (the node-7a6b42f4
    regression was exactly a create-mode file being dropped from allowed_files)."""
    seen: set[str] = set()
    out: list[str] = []
    for e in file_census:
        if e.writes and e.path not in seen:
            seen.add(e.path)
            out.append(e.path)
    return out


def census_dropped_entries(
    file_census: list[FileCensusEntry], allowed_files: list[str]
) -> list[dict[str, str]]:
    """Every census entry NOT contributed to allowed_files, with the exact reason
    it was dropped — the No-silent-seams diagnostic payload. read-or-exists is
    dropped as non-write; a write entry is only reported if it is (defensively)
    absent from allowed_files."""
    allowed = set(allowed_files)
    dropped: list[dict[str, str]] = []
    for e in file_census:
        if e.path in allowed:
            continue
        reason = (
            "write-mode census entry absent from allowed_files"
            if e.writes
            else "mode read-or-exists is non-write; census entry not added to allowed_files"
        )
        dropped.append({"path": e.path, "mode": e.mode, "reason": reason})
    return dropped


def census_absent_deliverables(
    file_census: list[FileCensusEntry], changed_files: list[str]
) -> list[str]:
    """named-deliverable-diff-guard: every WRITE-mode (create/modify) census path a
    plan declared that does NOT appear in the run's changed-file set, in declared
    order, deduplicated. A dropped deliverable (7-of-8 partial delivery) passes
    gate2 (fewer files than allowed is legal) and the wiring gate (no orphan) yet is
    an INCOMPLETE delivery. Pure set membership over census_write_paths vs the diff
    changeset -- never regex, never on-disk existence. read-or-exists entries are not
    deliverables and are excluded (via census_write_paths), so an action whose
    deliverable is not a concrete write path never yields a false positive."""
    changed = set(changed_files)
    return [p for p in census_write_paths(file_census) if p not in changed]


def parallel_eligible(a: PlanContract, b: PlanContract) -> bool:
    """Deterministic wave-composition rule (V2 §5, SIMULATION E2): two plans may run
    in parallel iff no dependency edge links them and their allowed_files are
    disjoint. Pure set arithmetic — no LLM involvement, ever."""
    if a.slug in b.depends_on or b.slug in a.depends_on:
        return False
    return not (set(a.allowed_files) & set(b.allowed_files))


def embed_contract(model: BaseModel) -> str:
    """Render a contract as the single-line token carried in a Plane issue
    description. Survives HTML escaping and newline rewriting (see module doc)."""
    payload = model.model_dump_json()  # compact: no newlines even pre-encoding
    encoded = base64.urlsafe_b64encode(payload.encode()).decode()
    return f"{CONTRACT_TOKEN_PREFIX}{encoded}{CONTRACT_TOKEN_SUFFIX}"


def extract_contract[M: BaseModel](text: str, model_type: type[M]) -> M:
    """Parse the single contract token out of issue-description text.

    Tolerant of TRANSPORT damage (entity escaping, inserted markup, newline
    rewriting) but strict about CONTENT: zero tokens, multiple tokens, an
    undecodable payload, or schema violations all raise ContractError
    (fail loud — SIMULATION E7)."""
    # Strip inserted markup only. Deliberately NOT html.unescape() first:
    # the token's alphabet is escape-invariant, so unescaping buys nothing —
    # but it WOULD let prose-visible entities (`&#91;loom-contract&#93;:...`,
    # which a human reads as literal text) forge a live contract
    # (red-review Phase C #11). Delimiters are matched as authored.
    cleaned = _TAG_RE.sub("", text)
    matches = _TOKEN_RE.findall(cleaned)
    if len(matches) == 0:
        raise ContractError("no loom-contract token found")
    if len(matches) > 1:
        raise ContractError(f"expected exactly one loom-contract token, found {len(matches)}")
    try:
        raw = base64.urlsafe_b64decode(matches[0]).decode()
    except (binascii.Error, UnicodeDecodeError, ValueError) as e:
        raise ContractError(f"contract token is not decodable base64: {e}") from e
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        raise ContractError(f"contract payload is not valid JSON: {e}") from e
    try:
        return model_type.model_validate(data)
    except Exception as e:  # pydantic ValidationError — re-domain it
        raise ContractError(f"contract failed {model_type.__name__} validation: {e}") from e
