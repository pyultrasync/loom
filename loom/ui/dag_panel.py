"""loom.ui.dag_panel — the program-DAG page (B49d): GET /ui/dag + node detail.

Server-rendered view of the loom-owned program DAG: layout comes from the pure
``edges.topological_order`` layers; node need/status come from the
``program_nodes`` read-side snapshot, populated OFF the event loop by
``refresh_program_nodes`` from the shared poll seam (never at request time,
never from Plane). Status→legend-class and class→hue are EXACT dict lookups
keyed on RunStatus.value — never substring matching. Read-only apart from the
off-loop snapshot upsert; never imports loom.core, never calls plane_client;
all templates autoescaped.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from jinja2 import Environment, FileSystemLoader, select_autoescape
from sqlmodel import Session as DBSession
from sqlmodel import select

from loom.config import config
from loom.plan import edges as _edges
from loom.plan.executor import (
    BLOCKED,
    FAILED,
    LIVE_RUN_STATUSES,
    NODE_STATUSES,
    PAUSED,
    RUNNING,
    SUCCEEDED,
    NodeStatus,
    program_node_statuses,
)
from loom.programs.node_display import NO_RUN_DISPLAY, display_node_status, runs_by_node
from loom.server.sessions import SESSION_COOKIE, resolve_session
from loom.storage import Run, RunStatus
from loom.ui import dag_acceptance as _acceptance
from loom.ui.status_age import format_status_age
from loom.ui.task_text import short_task_text

_TEMPLATES = Path(__file__).parent / "templates"
_env = Environment(
    loader=FileSystemLoader(str(_TEMPLATES)),
    autoescape=select_autoescape(["html"]),
)
_env.filters["short_task"] = short_task_text

_log = logging.getLogger("loom.ui.dag_panel")

#: RunStatus -> the OBSERVED program-DAG NodeStatus fed to program_node_statuses.
#: EXACT enum-member lookup — never substring/regex on status text. queued is
#: intentionally ABSENT (a not-yet-launched run is DERIVED ready/blocked, never
#: observed). Budget (quota) pause reads PAUSED (blocked-pending-operator); other
#: in-progress/paused runs read RUNNING so an active node is never shown ready.
#: Values are the pinned executor NodeStatus constants.
_OBSERVED: dict[RunStatus, NodeStatus] = {
    RunStatus.running: RUNNING,
    RunStatus.resuming: RUNNING,
    RunStatus.awaiting_approval: RUNNING,
    RunStatus.quota_paused: PAUSED,
    RunStatus.resource_paused: RUNNING,
    RunStatus.done: SUCCEEDED,
    RunStatus.failed: FAILED,
    RunStatus.cancelled: FAILED,
}

#: NodeStatus -> its tokens.css color var, DERIVED from the pinned NODE_STATUSES
#: (token name == --pus-status-<value>). A new pinned status is auto-colored;
#: the vocabulary cannot drift a third time.
_STATUS_HUE: dict[NodeStatus, str] = {s: f"var(--pus-status-{s})" for s in NODE_STATUSES}

#: The one NodeStatus drawn hatched/dashed — visually distinct from failed's
#: solid border. Explicit membership on the pinned constant, never inferred.
_HELD: frozenset[NodeStatus] = frozenset({BLOCKED, PAUSED})

LEGEND = [
    {"class": s, "hue": _STATUS_HUE[s], "held": s in _HELD}
    for s in NODE_STATUSES
]

router = APIRouter()


#: RunStatus values that are NOT evidence of a node's derived state — a cancelled
#: run is a withdrawn attempt, never completion (incident 092fd644). Filtered from
#: the run->node derivation BEFORE the latest-run (created_ts) aggregation, so a node
#: whose only runs are cancelled derives identically to a node with no runs at all.
#: Exact enum membership, never status-text matching (determinism doctrine).
#: storage.RunStatus has no `invalidated` member at HEAD; add it here iff it exists.
_DERIVATION_EXCLUDED: frozenset[RunStatus] = frozenset({RunStatus.cancelled})


def _owner_rank(run: Run) -> tuple[int, float, float]:
    """Sort key picking the run that OWNS a node among its non-cancelled runs: a
    LIVE run (still driving the node) beats any terminal one; a verified ``done``
    (its PR merged) beats a ``failed``; ties fall to the latest updated/created.
    The 2026-09-07 double launch: the superseded duplicate dd88d1b9 (failed,
    created later) must never overwrite the owner dc7bcbbd's ``done`` verdict."""
    if run.status in LIVE_RUN_STATUSES:
        rank = 2
    elif run.status == RunStatus.done:
        rank = 1
    else:
        rank = 0
    return rank, run.updated_ts or 0.0, run.created_ts or 0.0


def owning_run(runs: list[Run]) -> Run | None:
    """PURE: the run whose verdict a node carries (see _owner_rank); None when
    ``runs`` is empty."""
    return max(runs, key=_owner_rank) if runs else None


def refresh_program_nodes(engine) -> None:
    """OFF-LOOP snapshot populator, called only from the shared poll seam
    (routes._read_statuses in the poller's worker thread — never on the event
    loop, never at request time). Upserts one program_nodes row per
    (program_id, plane_issue_id) node, carrying the status of the run that OWNS
    the node (``owning_run``: live > done > failed, latest wins) — never a
    superseded duplicate's. pr_url is that same run's delivery_ref; '' when it
    merged no pull request (rendered as an explicit empty-state). Contained like
    every poll tick (red-review F3): a bad engine/tick must not kill the ONE
    poller."""
    try:
        with DBSession(engine) as db:
            runs = db.exec(
                select(Run).where(
                    Run.program_id.is_not(None),
                    Run.plane_issue_id.is_not(None),
                    Run.status.not_in(tuple(_DERIVATION_EXCLUDED)),
                ).order_by(Run.created_ts)
            ).all()
            by_node: dict[tuple[str, str], list[Run]] = {}
            for r in runs:
                by_node.setdefault((r.program_id, r.plane_issue_id), []).append(r)
            for (program_id, issue_id), node_runs in by_node.items():
                owner = owning_run(node_runs)
                _edges.upsert_program_node(
                    db,
                    program_id=program_id,
                    issue_id=issue_id,
                    need=owner.need,
                    status=owner.status.value,
                    pr_url=owner.delivery_ref,
                )
    except Exception:  # noqa: BLE001 — poll-tick containment (F3)
        _log.exception("program-node snapshot refresh failed — continuing")


def _hold_label(last_run_ts: float | None) -> str:
    """Exact operator label for a held program's nodes. Falsy/None ts (no run)
    -> the pinned degenerate string (never fabricate a time); else UTC minute."""
    if not last_run_ts:
        return "held — last run unknown"
    stamp = datetime.fromtimestamp(last_run_ts, tz=UTC).strftime("%Y-%m-%d %H:%M")
    return f"held — last run {stamp}"


def _node_view(issue_id: str, node, status: NodeStatus,
               blockers: list[str], dependents: list[str],
               *, program_held: bool = False, hold_label: str = "",
               status_age: str = "") -> dict:
    """One template-ready node dict. ``status`` is the DERIVED program-DAG
    NodeStatus (from program_node_statuses); ``node`` is the snapshot row or
    None (an id referenced only by an edge — still a real node, just un-run)."""
    return {
        "issue_id": issue_id,
        "need": node.need if node is not None else "",
        "status": status,
        "status_class": status,
        "blockers": blockers,
        "dependents": dependents,
        "hue": _STATUS_HUE[status],
        "held": status in _HELD,
        "program_held": program_held,
        "hold_label": hold_label,
        "status_age": status_age,
    }


def read_dag(engine, *, now: Callable[[], float] = time.time) -> dict:
    """Read the whole DAG view-model: every program's edges + snapshot nodes,
    grouped by program_id, layered via the pure topological_order. An issue_id
    referenced by an edge but absent from program_nodes is synthesized as a
    backlog node. No programs → the empty-state payload."""
    now_ts = now()
    with DBSession(engine) as db:
        edge_rows = db.exec(select(_edges.IssueEdge)).all()
        node_rows = db.exec(select(_edges.ProgramNode)).all()
        node_runs = runs_by_node(db)
        held_programs = {
            h.program_id
            for h in db.exec(
                select(_edges.ProgramHold).where(_edges.ProgramHold.held.is_(True))
            ).all()
        }
        last_run_ts: dict[str, float | None] = {}
        for _pid in held_programs:
            _latest = db.exec(
                select(Run).where(Run.program_id == _pid).order_by(Run.created_ts.desc())
            ).first()
            last_run_ts[_pid] = _latest.created_ts if _latest is not None else None

    edges_by_prog: dict[str, list] = {}
    for e in edge_rows:
        edges_by_prog.setdefault(e.program_id, []).append(
            _edges.Edge(
                program_id=e.program_id,
                from_issue_id=e.from_issue_id,
                to_issue_id=e.to_issue_id,
                kind=e.kind,
            )
        )
    nodes_by_prog: dict[str, dict] = {}
    for n in node_rows:
        nodes_by_prog.setdefault(n.program_id, {})[n.issue_id] = n

    lights_on = config().dag_acceptance_lights
    lights_ledger = _acceptance.default_ledger() if lights_on else None
    programs = []
    for program_id in sorted(set(edges_by_prog) | set(nodes_by_prog)):
        prog_edges = edges_by_prog.get(program_id, [])
        prog_nodes = nodes_by_prog.get(program_id, {})
        blockers: dict[str, list[str]] = {}
        dependents: dict[str, list[str]] = {}
        for e in prog_edges:
            blockers.setdefault(e.to_issue_id, []).append(e.from_issue_id)
            dependents.setdefault(e.from_issue_id, []).append(e.to_issue_id)
        shown = {
            issue_id: display_node_status(n.status, node_runs.get((program_id, issue_id), []))
            for issue_id, n in prog_nodes.items()
        }
        outcomes = {
            issue_id: _OBSERVED[RunStatus(s)]
            for issue_id, s in shown.items()
            if s != NO_RUN_DISPLAY and RunStatus(s) in _OBSERVED
        }
        node_statuses = program_node_statuses(
            prog_edges, outcomes, nodes=prog_nodes.keys()
        )
        layers = _edges.topological_order(prog_edges, nodes=prog_nodes.keys())
        program_held = program_id in held_programs
        hold_label = _hold_label(last_run_ts.get(program_id)) if program_held else ""
        views = {
            issue_id: _node_view(
                issue_id,
                prog_nodes.get(issue_id),
                node_statuses[issue_id],
                sorted(blockers.get(issue_id, [])),
                sorted(dependents.get(issue_id, [])),
                program_held=program_held,
                hold_label=hold_label,
                status_age=format_status_age(
                    prog_nodes[issue_id].updated_ts if issue_id in prog_nodes else None,
                    now_ts),
            )
            for layer in layers
            for issue_id in layer
        }
        entry = {
            "program_id": program_id,
            "layers": [[views[issue_id] for issue_id in layer] for layer in layers],
            "nodes": views,
        }
        if lights_on:
            entry["acceptance_lights"] = _acceptance.use_case_lights(
                engine, program_id, ledger=lights_ledger)
        programs.append(entry)
    return {"programs": programs, "legend": LEGEND}


def render_dag(dag: dict) -> str:
    """Render the /ui/dag page from the read_dag view-model (pure, autoescaped)."""
    return _env.get_template("pages/dag.html").render(**dag)


def read_node_detail(engine, issue_id: str, *, ledger_path=None) -> dict:
    """One node's detail: snapshot need/status/pr_url (any program), blockers/
    dependents from issue_edges, and status history + failure evidence from a
    TOLERANT events.jsonl read — records selected by exact run_id set
    membership (runs bridged to this issue_id). Missing file / non-JSON /
    non-dict lines / no bridged runs → empty lists; NEVER raises (ui
    text-shape doctrine, mirrors feed.read_failure_ledger)."""
    with DBSession(engine) as db:
        node = db.exec(
            select(_edges.ProgramNode).where(_edges.ProgramNode.issue_id == issue_id)
        ).first()
        edge_rows = db.exec(select(_edges.IssueEdge)).all()
        issue_runs = db.exec(select(Run).where(Run.plane_issue_id == issue_id)).all()
        run_ids = {r.run_id for r in issue_runs}

    shown_status = (
        display_node_status(
            node.status, [r for r in issue_runs if r.program_id == node.program_id])
        if node else ""
    )
    blockers = sorted(e.from_issue_id for e in edge_rows if e.to_issue_id == issue_id)
    dependents = sorted(e.to_issue_id for e in edge_rows if e.from_issue_id == issue_id)

    history: list[dict] = []
    failures: list[dict] = []
    path = Path(ledger_path or config().graph_checkpoint_path.parent / "events.jsonl")
    if path.exists() and run_ids:
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if not isinstance(rec, dict) or rec.get("run_id") not in run_ids:
                continue
            history.append({"ts": rec.get("ts"), "kind": rec.get("kind")})
            if rec.get("kind") == "work_failure":
                failures.append({"ts": rec.get("ts"), "detail": rec.get("detail")})

    return {
        "issue_id": issue_id,
        "need": node.need if node else "",
        "status": shown_status,
        "pr_url": node.pr_url if node else "",
        "blockers": blockers,
        "dependents": dependents,
        "history": history,
        "failures": failures,
    }


def render_node_detail(detail: dict) -> str:
    """Render the node-detail page (pure, autoescaped); every field with no data
    source renders an explicit empty-state, never omitted and never erroring."""
    return _env.get_template("pages/dag_node.html").render(detail=detail)


@router.get("/ui/dag", response_class=HTMLResponse)
def dag(request: Request):
    """GET /ui/dag — the program-DAG page, session-gated identically to /ui/
    (anonymous → 303 to login). Reads only loom-owned tables; never Plane."""
    state = request.app.state
    if resolve_session(state.ui_engine, request.cookies.get(SESSION_COOKIE)) is None:
        return RedirectResponse("/auth/github", status_code=303)
    return HTMLResponse(render_dag(read_dag(state.ui_engine)))


@router.get("/ui/dag/node/{issue_id}", response_class=HTMLResponse)
def dag_node(issue_id: str, request: Request):
    """GET /ui/dag/node/{issue_id} — one node's detail, same session gate."""
    state = request.app.state
    if resolve_session(state.ui_engine, request.cookies.get(SESSION_COOKIE)) is None:
        return RedirectResponse("/auth/github", status_code=303)
    return HTMLResponse(render_node_detail(read_node_detail(state.ui_engine, issue_id)))
