"""Gate-state mapping — loom's graph gates materialized as Plane workflow states.

DESIGN §6: gate statuses are workflow states. Plane fixes the GROUP vocabulary
(backlog/unstarted/started/completed/cancelled); loom's gate states are custom
states within those groups, created per-project at provision time.

`Blocked` maps to group `backlog` deliberately: blocked work is *waiting*, not
cancelled — cancelling is a human decision, never a gate outcome.
"""

from __future__ import annotations

from html import escape

from loom.core.contracts import PlanContract, embed_contract, extract_contract
from loom.plane.schemas import IssueCreate, PlaneIssue, StateCreate

# Ordered gate progression (DESIGN §6 table). Name → Plane group.
#
# Plane seeds every new project with Backlog/Todo/In Progress/Done/Cancelled.
# Gate lookup is BY NAME, so a gate named "Backlog" would be ambiguous against
# the seeded one (red-review #14: provisioning produced 13 states with two
# `Backlog`s). loom therefore REUSES the seeded states where the meaning
# matches and only creates the names Plane does not already have.
SEEDED_STATES: dict[str, str] = {  # what Plane installs on project create
    "Backlog": "backlog",
    "Todo": "unstarted",
    "In Progress": "started",
    "Done": "completed",
    "Cancelled": "cancelled",
}
GATE_STATES: list[tuple[str, str]] = [
    ("Backlog", "backlog"),        # seeded — reused, never re-created
    ("Scoped", "unstarted"),
    ("Planned", "unstarted"),
    ("Implementing", "started"),
    ("In Review", "started"),
    ("Approved", "started"),
    ("Shipped", "completed"),
    ("Blocked", "backlog"),
]

APPROVAL_STATE = "Approved"  # the transition that resumes a paused graph

# Escalation issues (GRAPH-SPEC §3.1) are marked with this Plane LABEL — never an
# embedded contract token — so contract scans skip them structurally and
# issue_to_plan is never called on one. The label name is namespaced to avoid
# colliding with human-created labels.
ESCALATION_LABEL = "loom:escalation"
_ALLOWED: dict[str, set[str]] = {  # legal gate transitions (graph edges)
    "Backlog": {"Scoped", "Blocked"},
    "Scoped": {"Planned", "Blocked", "Done"},
    "Planned": {"Implementing", "Blocked"},
    # unchanged-workspace-decided-before-gates: an unchanged build whose named deliverables are
    # all present at HEAD ends Implementing->Done (only reachable with UNCHANGED_WORKSPACE_DECISION on).
    "Implementing": {"In Review", "Blocked", "Done"},
    "In Review": {"Approved", "Implementing", "Blocked"},
    "Approved": {"Shipped", "Blocked"},
    "Shipped": set(),
    # 'Done' (Plane-seeded, group `completed`) is the B25 satisfied-plan terminal:
    # a plan already done at HEAD goes Scoped→Done (widened above) and stops.
    # Terminal (empty successor set) and deliberately NOT reachable from Blocked —
    # parked/blocked work must re-enter the pipeline, never jump straight to Done.
    "Done": set(),
    # Blocked→Blocked is legal: a second gate failure on an already-blocked
    # item must be expressible, so escalation is idempotent (red-review #21).
    # Blocked→Approved is legal so a pause AT THE SHIP STEP (E8: push denied
    # after human approval) can resume to its recorded return_state and then
    # ship — without it the run would die at the moment it succeeded
    # (GRAPH-SPEC §5.2). Shipped stays unreachable from Blocked: a shipped
    # issue is never blocked, so no return path can target it.
    "Blocked": {"Backlog", "Scoped", "Planned", "Implementing", "In Review",
                "Approved", "Blocked"},
}


#: Gate-state colors — deterministic palette (real Plane REQUIRES color on
#: state creation; captured err-400-state-color.json).
GATE_STATE_COLORS: dict[str, str] = {
    "Scoped": "#a8a29e", "Planned": "#60a5fa", "Implementing": "#f59e0b",
    "In Review": "#a78bfa", "Approved": "#34d399", "Shipped": "#10b981",
    "Blocked": "#f87171",
}


def gate_state_creates() -> list[StateCreate]:
    """The states loom must CREATE — the gate set minus what Plane already
    seeds (#14). Never produces a name that collides with a seeded state."""
    return [StateCreate(name=n, group=g, color=GATE_STATE_COLORS[n])
            for n, g in GATE_STATES if n not in SEEDED_STATES]


def transition_allowed(from_state: str, to_state: str) -> bool:
    """Deterministic gate-edge check — set membership, no LLM, fail loud on
    unknown states (never guess a workflow)."""
    if from_state not in _ALLOWED:
        raise ValueError(f"unknown gate state: {from_state!r}")
    if to_state not in _ALLOWED:
        raise ValueError(f"unknown gate state: {to_state!r}")
    return to_state in _ALLOWED[from_state]


def plan_to_issue(plan: PlanContract, *, state_id: str | None = None) -> IssueCreate:
    """Materialize a PlanContract as a Plane issue.

    The contract rides as a single-line, entity-safe token (contracts.py) —
    NOT a newline-fenced block: Plane's rich-text serializer rewrites newlines
    and escapes entities inside the body (red-review Phase C #5). Human prose
    is HTML-escaped; the token's base64url alphabet is escape-invariant."""
    # Human-readable summary AND the machine token (red-review #13: a human
    # approving a gate must be able to read what they're approving; the base64
    # token alone made the issue body opaque). The prose is HTML-escaped; the
    # token's alphabet is escape-invariant.
    files = ", ".join(escape(f) for f in plan.allowed_files) or "(none)"
    forbidden = ", ".join(escape(f) for f in plan.forbidden_files) or "(none)"
    human = (
        f"<p>{escape(plan.objective)}</p>"
        f"<p><b>slug:</b> {escape(plan.slug)}<br>"
        f"<b>allowed:</b> {files}<br>"
        f"<b>forbidden:</b> {forbidden}</p>"
    )
    labels = [f"profile:{t.profile}" for t in plan.tasks]  # DESIGN §6 routing labels (#22)
    return IssueCreate(
        name=plan.title,
        description_html=f"{human}<p>{embed_contract(plan)}</p>",
        labels=sorted(set(labels)),
        state=state_id,
    )


def issue_to_plan(issue: PlaneIssue) -> PlanContract:
    """Extract the PlanContract back out of an issue body. Strict: a missing or
    duplicated token raises ContractError (SIMULATION E7) — the reconciler
    escalates to Blocked, never repairs silently. extract_contract itself
    absorbs transport damage (entities, markup, newline rewriting)."""
    plan = extract_contract(issue.description_html, PlanContract)
    plan.plane.issue_id = issue.id
    plan.plane.project_id = issue.project
    return plan
