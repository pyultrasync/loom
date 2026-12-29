"""board-comments-on-run-program-pages (default-on, BOARD_COMMENTS_ON_PAGES): the ONE read of an
issue's board comments for the run page and program page. Only the local board is read; Plane
exposes no list-comments seam yet, so any other backend is a typed skip, never a remote call.
Every skip or failure emits a typed event (B48)."""
from __future__ import annotations

import html
import sqlite3
from pathlib import Path

from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session, select

from loom.board_backend import local_board_selected
from loom.config import config
from loom.core.events import (
    EventLedger,
    event_board_comments_read_failed,
    event_board_comments_read_skipped,
    event_board_comments_shown,
    event_program_page_issue_set_fallback,
    event_run_page_issue_set_fallback,
)
from loom.local_board import LocalBoard
from loom.plane.schemas import PlaneAPIError
from loom.storage import Run

SKIP_NO_BOARD_ISSUE = "no_board_issue"
SKIP_BOARD_NOT_LOCAL = "board_backend_not_local"
FAIL_BOARD_READ = "board_read_error"
PAGE_RUN = "run"
PAGE_PROGRAM = "program"
FALLBACK_NO_RUN_ISSUES = "no_run_created_issues"
FALLBACK_LOOKUP_FAILED = "run_issue_lookup_failed"

def default_ledger() -> EventLedger:
    return EventLedger(Path(config().graph_checkpoint_path).parent / "events.jsonl")

def read_board_comments(engine, project_id: str | None, issue_id: str | None, *,
                        ledger: EventLedger, run_id: str, page: str) -> list[str]:
    base = {"page": page, "project_id": project_id, "issue_id": issue_id}
    if not project_id or not issue_id:
        ledger.append(kind=event_board_comments_read_skipped, run_id=run_id,
                      detail={**base, "reason": SKIP_NO_BOARD_ISSUE})
        return []
    raw = config().board_backend
    if not local_board_selected(raw):
        ledger.append(kind=event_board_comments_read_skipped, run_id=run_id,
                      detail={**base, "reason": SKIP_BOARD_NOT_LOCAL, "value": raw})
        return []
    try:
        listed = LocalBoard(engine).list_comments(project_id, issue_id)
    except (PlaneAPIError, SQLAlchemyError) as exc:
        ledger.append(kind=event_board_comments_read_failed, run_id=run_id,
                      detail={**base, "reason": FAIL_BOARD_READ, "error": repr(exc)})
        return []
    texts = [c.comment_html for c in listed.results]
    if texts:
        ledger.append(kind=event_board_comments_shown, run_id=run_id,
                      detail={**base, "count": len(texts)})
    return texts

def _checkpoint_plane_refs(run_id: str) -> list[tuple[str, str]]:
    from loom.core.reconciler import _checkpoint_refs  # lazy: keeps the ui import graph acyclic
    return _checkpoint_refs(run_id)

def _checkpoint_escalation_ref(run_id: str) -> tuple[str, str] | None:
    from loom.escalation_answer import escalation_ref
    return escalation_ref(run_id)

def run_issue_refs(run, *, plane_refs_for=_checkpoint_plane_refs,
                   escalation_ref_for=_checkpoint_escalation_ref) -> list[tuple[str, str]]:
    """(project_id, issue_id) of every board issue the run created or wrote to beyond its
    assigned issue, from typed records only: sorted pause_state keys (the _pause remedy
    target), pending_gate['issue_id'] when kind == 'escalation', the checkpoint
    escalation_ref, then sorted checkpoint plane_refs. Order-preserving dedup; the assigned
    (program_id, plane_issue_id) is excluded. Checkpoint errors propagate to the caller."""
    from loom.escalation_answer import ESCALATION_GATE_KIND
    project = run.program_id
    refs: list[tuple[str, str]] = []
    if project:
        refs += [(project, i) for i in sorted(run.pause_state or {})]
        gate = run.pending_gate or {}
        if gate.get("kind") == ESCALATION_GATE_KIND and gate.get("issue_id"):
            refs.append((project, gate["issue_id"]))
    esc = escalation_ref_for(run.run_id)
    if esc is not None:
        refs.append(esc)
    refs += sorted(plane_refs_for(run.run_id))
    assigned = (project, run.plane_issue_id)
    return [r for r in dict.fromkeys(refs) if r != assigned]

def read_run_board_comments(engine, run, *, ledger: EventLedger,
                            plane_refs_for=_checkpoint_plane_refs,
                            escalation_ref_for=_checkpoint_escalation_ref) -> list[str]:
    """Run page: the assigned issue's comments first (same read and events as before), then
    the comments of each run_issue_refs issue in that order. An empty or failed lookup falls
    back to the assigned issue alone and emits ONE typed run_page_issue_set_fallback."""
    base = {"page": PAGE_RUN, "project_id": run.program_id, "issue_id": run.plane_issue_id}
    try:
        extra = run_issue_refs(run, plane_refs_for=plane_refs_for,
                               escalation_ref_for=escalation_ref_for)
        failure: dict = {}
    except (sqlite3.Error, KeyError) as exc:
        extra, failure = [], {"reason": FALLBACK_LOOKUP_FAILED, "error": repr(exc)}
    if not extra:
        ledger.append(kind=event_run_page_issue_set_fallback, run_id=run.run_id,
                      detail={**base, **(failure or {"reason": FALLBACK_NO_RUN_ISSUES})})
    texts = read_board_comments(engine, run.program_id, run.plane_issue_id, ledger=ledger,
                                run_id=run.run_id, page=PAGE_RUN)
    for project_id, issue_id in extra:
        texts += read_board_comments(engine, project_id, issue_id, ledger=ledger,
                                     run_id=run.run_id, page=PAGE_RUN)
    return texts

FALLBACK_NO_RUN = "no_run"

def _node_runs(engine, program_id: str, issue_id: str) -> list:
    with Session(engine) as db:
        return list(db.exec(select(Run).where(Run.program_id == program_id,
                                              Run.plane_issue_id == issue_id)
                            .order_by(Run.created_ts)).all())

def read_node_board_comments(engine, program_id: str, issue_id: str, *,
                             ledger: EventLedger) -> list[str]:
    """Program page: the node's own issue comments first (same read and events as before),
    then the comments of every issue ALL the node's runs (program_id + plane_issue_id,
    oldest first) wrote to, via run_issue_refs; order-preserving dedup, the node's own issue
    excluded. No run, no issue, or a failed lookup falls back to the node's own issue and
    emits ONE typed program_page_issue_set_fallback."""
    base = {"page": PAGE_PROGRAM, "project_id": program_id, "issue_id": issue_id}
    extra: list[tuple[str, str]] = []
    failure: dict = {}
    try:
        runs = _node_runs(engine, program_id, issue_id)
        refs = [ref for run in runs for ref in run_issue_refs(run)]
        extra = [r for r in dict.fromkeys(refs) if r != (program_id, issue_id)]
    except (sqlite3.Error, KeyError, SQLAlchemyError) as exc:
        runs, failure = [], {"reason": FALLBACK_LOOKUP_FAILED, "error": repr(exc)}
    if not extra:
        reason = failure or {"reason": FALLBACK_NO_RUN_ISSUES if runs else FALLBACK_NO_RUN}
        ledger.append(kind=event_program_page_issue_set_fallback, run_id=program_id,
                      detail={**base, **reason})
    texts = read_board_comments(engine, program_id, issue_id, ledger=ledger,
                                run_id=program_id, page=PAGE_PROGRAM)
    for project_id, ref_issue in extra:
        texts += read_board_comments(engine, project_id, ref_issue, ledger=ledger,
                                     run_id=program_id, page=PAGE_PROGRAM)
    return texts

def render_comments_html(texts: list[str]) -> str:
    """Escaped list for the f-string program page (the run page escapes via Jinja)."""
    items = "".join(f"<li>{html.escape(t)}</li>" for t in texts)
    return f"<ul class='board-comments'>{items}</ul>"
