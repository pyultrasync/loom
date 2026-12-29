"""Human-readable completion proof for a FINISHED program (read-only render).

An outsider who did not build loom reads this proof and understands, in order:
(1) what the program set out to do, (2) what it produced (per-node deliverables /
merged PRs), and (3) what checked those claims. Pure and side-effect free: reads
already-fetched read_model rows, never a live DB, clock or subprocess.

Completion gate: a proof is rendered ONLY for a program every one of whose nodes
reached RunStatus.done ('done'). Any node not 'done', or no nodes, yields None --
no partial proof. That None is this renderer's DOCUMENTED contract, not a silent
run-path seam: it is a presentation helper off the execution graph, not a gate edge.

Inventory (P43): the /ui/programs program page (battery loom-program-observability
scenario_04 uc-completion-proof) is the future consumer that will call
render_program_completion_proof -- no runtime importer yet by design.
"""

from __future__ import annotations

from loom.programs.read_model import (
    BatteryResultRow,
    BatterySentinel,
    ProgramNodeRow,
    ProgramRow,
)
from loom.storage import RunStatus

_COMPLETE_STATUS = RunStatus.done.value  # "done" -- the per-node completion signal


def render_program_completion_proof(
    program: ProgramRow,
    nodes: list[ProgramNodeRow],
    battery: list[BatteryResultRow] | BatterySentinel,
) -> str | None:
    """Render the ordered intent -> produced -> checked-by proof for a COMPLETED
    program, or None when it has not completed.

    Complete iff the program has at least one node and EVERY node's status equals
    RunStatus.done ('done'). Any other case (empty nodes, or any node not done)
    returns None (no partial proof)."""
    if not nodes or any(n.status != _COMPLETE_STATUS for n in nodes):
        return None

    lines = [
        f"# Completion proof — program {program.program_id}",
        "",
        "## What this program set out to do",
        program.need or "(no stated goal recorded)",
        "",
        "## What it produced",
    ]
    for n in nodes:
        label = n.need or n.issue_id
        deliverable = n.pr_url or "(no pull request recorded)"
        lines.append(f"- {label}: {deliverable}")
    lines.append("")
    lines.append("## What checked these claims")
    lines.append(
        f"- Every step reached the done state: {len(nodes)} of {len(nodes)} completed"
    )
    if isinstance(battery, BatterySentinel):
        lines.append("- Acceptance battery: no results recorded")
    else:
        greens = sum(1 for r in battery if r.status == "green")
        lines.append(
            f"- Acceptance battery scenarios passed: {greens} of {len(battery)} green"
        )
    lines.append("")
    return "\n".join(lines)
