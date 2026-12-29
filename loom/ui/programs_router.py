"""loom.ui.programs_router — /ui/programs list + /ui/programs/{program_id} detail.

Session-gated (→ 303 on auth failure); reads only through loom.programs.read_model.
Every degenerate state (zero runs, PlaneSentinel, BatterySentinel, ProofSentinel)
returns HTTP 200 with a labeled placeholder. No 500 path.
"""

from __future__ import annotations

import html
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlmodel import Session as DBSession

from loom.config import config
from loom.programs import program_evidence
from loom.programs.completion_on_idle import read_attempt
from loom.programs.completion_proof import render_program_completion_proof
from loom.programs.node_display import display_node_status, runs_by_node
from loom.programs.read_model import (
    get_plane_issue,
    get_program_nodes,
    list_programs,
    read_battery_results,
    read_proof_artifacts,
)
from loom.server.sessions import SESSION_COOKIE, resolve_session
from loom.ui import board_comments as _board_comments
from loom.ui.render import render_nav
from loom.ui.status_age import format_status_age

_LOGIN = "/auth/github"
_NONE_RECORDED = "<span class='none-recorded'>none recorded</span>"

router = APIRouter()

# ── Module-level seams (override in tests / production wiring) ─────────────

#: Set to a configured Plane client to enable live state fetching.
_plane_client = None


def _battery_root() -> Path:
    return program_evidence.default_battery_root()


def _proof_dir() -> Path:
    return program_evidence.default_proof_dir()


def _fetch_plane_state(project_id: str, issue_id: str):
    """Return live Plane state for a node, or None when no client is configured."""
    if _plane_client is None:
        return None
    return get_plane_issue(_plane_client, project_id, issue_id)


# ── Sentinel-aware rendering helpers ──────────────────────────────────────

def _plane_label(state) -> str:
    if state is None:
        return ""
    name = type(state).__name__
    if name.endswith("Sentinel"):
        return f"[{name}: {state.status}]"
    return str(getattr(state, "state", ""))


def _battery_section(battery) -> str:
    return _battery_detail_section(battery)


def _battery_detail_section(battery) -> str:
    """Detail-page battery panel: the ``N battery result(s)`` count plus one inline
    pass/fail row per scenario (data-scenario/data-status carry the exact verdict).
    A BatterySentinel keeps the labeled-placeholder form (never blank, never a 500)."""
    if not isinstance(battery, list):
        return f"[{type(battery).__name__}: {battery.status}] {_NONE_RECORDED}"
    if not battery:
        return f"0 battery result(s) {_NONE_RECORDED}"
    rows = "".join(
        f"<div class='battery-scenario' data-scenario='{r.scenario_id}'"
        f" data-status='{r.status}'>{r.scenario_id} ({r.theme}): {r.status}</div>"
        for r in battery
    )
    return f"{len(battery)} battery result(s){rows}"


def _proof_section(proofs) -> str:
    if not isinstance(proofs, list):
        return f"[{type(proofs).__name__}: {proofs.status}] {_NONE_RECORDED}"
    if not proofs:
        return f"No proofs yet. {_NONE_RECORDED}"
    return (
        f"{len(proofs)} proof artifact(s) <span class='proof-file'"
        f" data-proof='{proofs[-1].filename}'>{proofs[-1].filename}</span>"
    )


def _current_rows(battery):
    return program_evidence.current_scenario_rows(battery) if isinstance(battery, list) else battery


def _display_nodes(nodes: list, node_runs: dict) -> list:
    """Display-only copies of ``nodes`` carrying node_display.display_node_status;
    the saved program_nodes rows are never written."""
    return [
        replace(n, status=display_node_status(
            n.status, node_runs.get((n.program_id, n.issue_id), [])))
        for n in nodes
    ]


def _status_text(status: str) -> str:
    """'' (no run recorded) renders the existing none-recorded empty-state."""
    return status or _NONE_RECORDED


STATUS_IN_PROGRESS = "in progress"
STATUS_STALLED = "stalled"
STATUS_AWAITING_COMPLETION = "waiting for completion check"
STATUS_BATTERY_RED = "battery red"
STATUS_FINISHED = "finished"


def _program_status_label(nodes, battery, proofs, *, awaiting_attempt: bool = False) -> str:
    """Whole-program lifecycle label for the detail page. When every node is done or
    failed, any non-green latest scenario result gives 'battery red' and all-green
    gives 'finished'; a missing or empty battery keeps the existing stalled /
    in-progress path (stalled when no completion proof exists, in progress when one
    does). ``awaiting_attempt`` (a declared battery with no recorded completion
    attempt) turns 'stalled' into 'waiting for completion check' when every node is
    done. Non-terminal nodes are 'in progress'. Pure derivation, no writes."""
    if not nodes or any(n.status not in {"done", "failed"} for n in nodes):
        return STATUS_IN_PROGRESS
    if isinstance(battery, list) and battery:
        current = program_evidence.current_scenario_rows(battery)
        if any(r.status != "green" for r in current):
            return STATUS_BATTERY_RED
        return STATUS_FINISHED
    if isinstance(proofs, list) and proofs:
        return STATUS_IN_PROGRESS
    if awaiting_attempt and all(n.status == "done" for n in nodes):
        return STATUS_AWAITING_COMPLETION
    return STATUS_STALLED


# ── List page ──────────────────────────────────────────────────────────────

def render_programs_list(
    programs: list,
    nodes_by_prog: dict,
    battery_by_prog: dict,
    proofs_by_prog: dict | None = None,
    key_reason_by_prog: dict | None = None,
    *,
    now: Callable[[], float] = time.time,
) -> str:
    now_ts = now()
    parts = ["<html><body>", render_nav(), "<h1>Programs</h1>"]
    if not programs:
        parts.append("<p class='empty-state'>No programs yet.</p>")
    for prog in programs:
        pid = prog.program_id
        parts.append(f"<section data-program-id='{pid}'><h2>{pid}</h2>")
        nodes = nodes_by_prog.get(pid, [])
        if not nodes:
            parts.append("<p class='empty-runs'>No runs yet.</p>")
        for node in nodes:
            plane_state = _fetch_plane_state(pid, node.issue_id)
            plane = _plane_label(plane_state) or _status_text(node.status)
            parts.append(
                f"<div data-node='{node.issue_id}'>"
                f"Node: {node.issue_id} | {html.escape(node.need or '')} | Status: {_status_text(node.status)}"
                f" <span class='status-age'>({format_status_age(getattr(node, 'updated_ts', None), now_ts)})</span>"
                f" | Plane: {plane}</div>"
            )
        batt = battery_by_prog[pid]
        reason = (key_reason_by_prog or {}).get(pid, "")
        attr = f" data-battery-key-reason='{reason}'" if reason else ""
        parts.append(f"<div class='battery'{attr}>{_battery_section(batt)}</div>")
        if pid in (proofs_by_prog or {}):
            parts.append(f"<div class='proofs'>{_proof_section(proofs_by_prog[pid])}</div>")
        parts.append("</section>")
    parts.append("</body></html>")
    return "".join(parts)


def read_programs_list(engine, *, now: Callable[[], float] = time.time) -> str:
    with DBSession(engine) as db:
        programs = list_programs(db)
        node_runs = runs_by_node(db)
        nodes_by_prog = {
            p.program_id: _display_nodes(get_program_nodes(db, p.program_id), node_runs)
            for p in programs
        }
    keys = {
        p.program_id: program_evidence.battery_ledger_key(engine, p.program_id)
        for p in programs
    }
    battery_by_prog = {
        pid: _current_rows(read_battery_results(_battery_root(), key))
        for pid, (key, _r) in keys.items()
    }
    proofs_by_prog = {
        p.program_id: read_proof_artifacts(_proof_dir(), p.program_id) for p in programs
    }
    reasons = {pid: r for pid, (_k, r) in keys.items()}
    return render_programs_list(
        programs, nodes_by_prog, battery_by_prog, proofs_by_prog, reasons, now=now
    )


@router.get("/ui/programs", response_class=HTMLResponse)
def programs(request: Request):
    state = request.app.state
    if resolve_session(state.ui_engine, request.cookies.get(SESSION_COOKIE)) is None:
        return RedirectResponse(_LOGIN, status_code=303)
    return HTMLResponse(read_programs_list(state.ui_engine))


# ── Detail page ────────────────────────────────────────────────────────────

def render_program_detail(
    program_id: str,
    nodes: list,
    battery,
    proofs,
    program=None,
    *,
    battery_key_reason: str = "",
    status_label: str = "",
    board_comments: dict[str, list[str]] | None = None,
    now: Callable[[], float] = time.time,
) -> str:
    now_ts = now()
    parts = ["<html><body>", render_nav(), f"<h1>Program: {program_id}</h1>"]
    parts.append(
        f"<div class='program-status'>Status: "
        f"{status_label or _program_status_label(nodes, battery, proofs)}</div>"
    )
    if not nodes:
        parts.append("<p class='empty-state'>No nodes yet.</p>")
    for node in nodes:
        plane_state = _fetch_plane_state(program_id, node.issue_id)
        plane = _plane_label(plane_state) or _status_text(node.status)
        parts.append(
            f"<div data-node='{node.issue_id}'>"
            f"Node: {node.issue_id} | {html.escape(node.need or '')} | Status: {_status_text(node.status)}"
            f" <span class='status-age'>({format_status_age(getattr(node, 'updated_ts', None), now_ts)})</span>"
            f" | Plane: {plane}</div>"
        )
        texts = (board_comments or {}).get(node.issue_id) or []
        if texts:
            parts.append(f"<div class='node-board-comments' data-node-comments='{node.issue_id}'>"
                         f"{_board_comments.render_comments_html(texts)}</div>")
    attr = f" data-battery-key-reason='{battery_key_reason}'" if battery_key_reason else ""
    parts.append(f"<div class='battery'{attr}>{_battery_detail_section(battery)}</div>")
    parts.append(f"<div class='proofs'>{_proof_section(proofs)}</div>")
    proof_md = render_program_completion_proof(program, nodes, battery) if program else None
    parts.append(
        f"<div class='completion-proof'>{html.escape(proof_md)}</div>"
        if proof_md is not None
        else "<div class='completion-proof' data-empty='true'>No completion proof yet.</div>"
    )
    parts.append("</body></html>")
    return "".join(parts)


def read_program_view(engine, program_id: str) -> dict:
    """The /ui/programs/{id} detail page's read composition, shared by read_program_detail
    and loom.mcp_server so both report identical figures. SELECT/file-read only."""
    with DBSession(engine) as db:
        nodes = _display_nodes(get_program_nodes(db, program_id), runs_by_node(db))
        program = next(
            (p for p in list_programs(db) if p.program_id == program_id), None
        )
    key, reason = program_evidence.battery_ledger_key(engine, program_id)
    battery = _current_rows(read_battery_results(_battery_root(), key))
    proofs = read_proof_artifacts(_proof_dir(), program_id)
    awaiting_attempt = reason == "" and read_attempt(
        Path(config().graph_checkpoint_path).parent, program_id) is None
    return {
        "program": program,
        "nodes": nodes,
        "battery": battery,
        "proofs": proofs,
        "battery_key_reason": reason,
        "status_label": _program_status_label(
            nodes, battery, proofs, awaiting_attempt=awaiting_attempt),
    }


def read_program_detail(engine, program_id: str, *,
                        now: Callable[[], float] = time.time) -> str:
    view = read_program_view(engine, program_id)
    nodes = view["nodes"]
    comments = None
    if config().board_comments_on_pages:
        led = _board_comments.default_ledger()
        comments = {n.issue_id: _board_comments.read_node_board_comments(
            engine, program_id, n.issue_id, ledger=led) for n in nodes}
    return render_program_detail(
        program_id, nodes, view["battery"], view["proofs"], view["program"],
        battery_key_reason=view["battery_key_reason"],
        status_label=view["status_label"],
        board_comments=comments,
        now=now,
    )


@router.get("/ui/programs/{program_id}", response_class=HTMLResponse)
def program_detail(program_id: str, request: Request):
    state = request.app.state
    if resolve_session(state.ui_engine, request.cookies.get(SESSION_COOKIE)) is None:
        return RedirectResponse(_LOGIN, status_code=303)
    return HTMLResponse(read_program_detail(state.ui_engine, program_id))
