"""§6.5 read-side projection — the launch-ready view (PROGRAM-PLANNER-SPEC.md §6.5).

The drive queue is DERIVED, never stored: ``launch_ready`` computes, over the
program's ``issue_edges`` rows and the current Plane issue states, the ordered
list of issue ids whose blockers are all in a *done* (\"completed\" group) state
and which are not themselves done. It is READ/COMPUTE ONLY — no writes to Plane
or to ``issue_edges`` — and the ordering reuses the shipped pure
``topological_order`` (slice 1) unchanged. ACTING on this view is B49c, not here.

"Done" is the ``completed`` Plane state group (schemas.STATE_GROUPS). A
``cancelled`` blocker is NOT counted as satisfied: a prerequisite that never
shipped does not unblock its dependents. Plane issue states are read through the
injected ``PlaneClientProtocol`` seam (the Plane fake in tests, the real client
in prod); there is NO live-call fallback path.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable

from sqlmodel import Session

from loom.plan.edges import Edge, list_edges, list_program_issue_ids, topological_order

_DONE_GROUP = "completed"  # the one Plane state group that satisfies a blocker
_BLOCKS = "blocks"  # only "blocks" edges impose a dependency (edges.IssueEdge.kind)


def ready_order(edges: Iterable[Edge], done: set[str], *, nodes: Iterable[str] | None = None) -> list[str]:
    """PURE — the ordered launch-ready ids over plain ``Edge`` data plus the set
    of issue ids currently in a done state. No I/O. An issue is ready iff every
    ``blocks`` edge pointing at it comes from a done issue AND it is not itself
    done; order follows ``topological_order``'s deterministic layers (which sort
    within each layer). Readiness uses DIRECT blockers only — layers drive output
    order, never the readiness test."""
    blocks = [e for e in edges if e.kind == _BLOCKS]
    blockers: dict[str, list[str]] = defaultdict(list)
    for e in blocks:
        blockers[e.to_issue_id].append(e.from_issue_id)
    out: list[str] = []
    for layer in topological_order(blocks, nodes):
        for node in layer:
            if node in done:
                continue
            if all(b in done for b in blockers.get(node, ())):
                out.append(node)
    return out


def launch_ready(engine, program_id: str, plane_client, project_id: str) -> list[str]:
    """§6.5 launch-ready projection for one program. Fetches the program's edges
    (``issue_edges``) and the current Plane state of every issue they reference,
    then returns — via the pure ``ready_order`` — the ordered ids whose blockers
    are all done and which are not themselves done. ``plane_client`` is the
    ``PlaneClientProtocol`` seam; states are READ, never written. A missing
    project/issue raises loudly (Plane owns work state — divergence is never
    silently repaired)."""
    with Session(engine) as session:
        edges = list_edges(session, program_id)
        persisted = list_program_issue_ids(session, program_id)
    states = plane_client.list_states(project_id).results
    done_state_ids = {s.id for s in states if s.group == _DONE_GROUP}
    universe = {n for e in edges for n in (e.from_issue_id, e.to_issue_id)} | set(persisted)
    done_issues = {
        issue_id
        for issue_id in universe
        if plane_client.get_issue(project_id, issue_id).state in done_state_ids
    }
    return ready_order(edges, done_issues, nodes=universe)
