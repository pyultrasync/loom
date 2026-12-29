"""Display-only derivation of a program node's status for the read pages.

The saved ``program_nodes.status`` (read by executor launch via
``_TICK_INFLIGHT_OR_TERMINAL``) is NEVER written here: this module only derives
what a page shows. A node saved as running/queued is shown as such only while a
run bound to it is live, where liveness is exact enum membership in the
executor's ``LIVE_RUN_STATUSES``.
"""

from __future__ import annotations

from collections.abc import Iterable

from sqlmodel import Session, select

from loom.plan.executor import LIVE_RUN_STATUSES
from loom.storage import Run, RunStatus

_LIVE_CLAIMS: frozenset[str] = frozenset({RunStatus.running.value, RunStatus.queued.value})

# The ProgramNode default status (no run recorded). A cancelled run is a
# withdrawn attempt, never evidence (incident 092fd644).
NO_RUN_DISPLAY = ""


def display_node_status(saved_status: str, runs: Iterable[Run]) -> str:
    """The status a page shows for a node saved as ``saved_status``.

    Pure: no DB, no clock, no I/O. Statuses other than running/queued pass
    through unchanged; a running/queued claim stands only while a bound run is
    live, otherwise the latest non-cancelled run's status is shown, or
    ``NO_RUN_DISPLAY`` when there is none.
    """
    if saved_status not in _LIVE_CLAIMS:
        return saved_status
    runs = list(runs)
    if any(RunStatus(r.status) in LIVE_RUN_STATUSES for r in runs):
        return saved_status
    evidence = [r for r in runs if RunStatus(r.status) != RunStatus.cancelled]
    if not evidence:
        return NO_RUN_DISPLAY
    latest = max(evidence, key=lambda r: (r.updated_ts or 0.0, r.created_ts or 0.0))
    return RunStatus(latest.status).value


def runs_by_node(session: Session) -> dict[tuple[str, str], list[Run]]:
    """Runs bound to a program node, keyed by (program_id, plane_issue_id).

    SELECT-only: no writes, no commit.
    """
    rows = session.exec(
        select(Run).where(Run.program_id.is_not(None), Run.plane_issue_id.is_not(None))
    ).all()
    grouped: dict[tuple[str, str], list[Run]] = {}
    for r in rows:
        grouped.setdefault((r.program_id, r.plane_issue_id), []).append(r)
    return grouped
