"""run-page-comments-all-run-issues — with the dark BOARD_COMMENTS_ON_PAGES switch on, the run
page shows the comments of every board issue the run wrote to (its assigned issue first, then
the pause-remedy and escalation issues found from typed records), not just the assigned issue.
An empty or failed lookup falls back to the assigned issue with ONE typed
run_page_issue_set_fallback event. With the switch off the page is byte-identical.

SIMULATION E8/E12. Hermetic — tmp SQLite, tmp ledger, the real LocalBoard and the production
writers (_pause, _create_escalation, _write_run); the agent seam raises; no network."""
from __future__ import annotations

import json
import sqlite3

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from jinja2 import Environment
from sqlmodel import Session as DBSession

import loom.server.ui as server_ui
from loom import escalation_answer
from loom.config import reset_config
from loom.core import graph, graph_main
from loom.core.events import EventLedger
from loom.core.graph import GraphDeps
from loom.local_board import LocalBoard
from loom.plane.schemas import IssueCreate, ProjectCreate
from loom.server.sessions import SESSION_COOKIE, create_session
from loom.server.ui import _BADGE_CLASS, _BASE_CSS, register_ui
from loom.storage import Run, RunStatus, User, init_db, make_engine
from loom.ui import board_comments

pytestmark = pytest.mark.unit

_SWITCH = "BOARD_COMMENTS_ON_PAGES"
_FALLBACK = "run_page_issue_set_fallback"
_REMEDY = "Raise RUN_BUDGET_TOKENS & resume"


def _env(monkeypatch, *, switch: bool, local: bool) -> None:
    if switch:
        monkeypatch.setenv(_SWITCH, "true")
    else:
        monkeypatch.setenv(_SWITCH, "false")
    if local:
        monkeypatch.setenv("BOARD_BACKEND", "local")
    else:
        monkeypatch.delenv("BOARD_BACKEND", raising=False)
    reset_config()


def _events(path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _fallbacks(path) -> list[dict]:
    return [e for e in _events(path) if e["kind"] == _FALLBACK]


def _no_agent(*_a, **_k):
    raise AssertionError("no model call in this test")


@pytest.fixture
def rig(monkeypatch, tmp_path):
    """Run page rig (pattern of test_board_comments_on_pages::run_rig) plus a seeded board:
    a project, the run's assigned issue and its 'assigned-note' comment."""
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "checkpoints.sqlite"))
    monkeypatch.setenv("ESCALATION_ANSWER", "false")
    _env(monkeypatch, switch=False, local=False)
    engine = make_engine(f"sqlite:///{tmp_path}/ui.db")
    init_db(engine)
    user = User(provider_user_id="pid-owner", login="owner")
    user_id = user.id
    with DBSession(engine) as db:
        db.add(user)
        db.commit()
    token = create_session(engine, user_id, ttl_hours=1)
    events = tmp_path / "events.jsonl"
    app = FastAPI()
    register_ui(app, engine=engine, events_path=events)
    client = TestClient(app)
    client.cookies.set(SESSION_COOKIE, token)

    board = LocalBoard(engine)
    pid = board.create_project(ProjectCreate(name="Board", identifier="BRD")).id
    assigned = board.create_issue(pid, IssueCreate(name="node")).id
    board.create_comment(pid, assigned, "assigned-note")
    run = Run(user_id=user_id, status=RunStatus.running, need="ship it",
              repo_url="https://github.com/a/r", program_id=pid, plane_issue_id=assigned)
    run_id = run.run_id
    with DBSession(engine) as db:
        db.add(run)
        db.commit()
    rig = {"engine": engine, "client": client, "events": events, "board": board,
           "pid": pid, "assigned": assigned, "run_id": run_id}

    def write_run_issues() -> None:
        """Real writers: a pause on the run's own plan issue + a VP escalation gate."""
        deps = GraphDeps(plane=board, engine=engine, run_agent=_no_agent, now=lambda: 1000.0)
        graph._ensure_project(deps, {"program_id": pid, "run_id": run_id})
        own = board.create_issue(pid, IssueCreate(name="plan")).id
        graph._pause(deps, run_id, pid, own, "Backlog", _REMEDY)
        esc = graph._create_escalation(deps, pid, "Which database?")
        graph_main._write_run(deps, run_id, status=RunStatus.awaiting_approval, pending_gate={
            "kind": escalation_answer.ESCALATION_GATE_KIND, "issue_id": esc["issue_id"]})
        rig.update(own=own, esc=esc["issue_id"])

    rig["write_run_issues"] = write_run_issues
    yield rig
    reset_config()


def _row(rig) -> Run:
    with DBSession(rig["engine"]) as db:
        return db.get(Run, rig["run_id"])


def test_switch_on_shows_pause_and_escalation_comments(rig, monkeypatch):
    """SIMULATION E8/E12 — switch on + local board: the run page shows the assigned issue's
    comment, then the pause-remedy comment, then the escalation question; no fallback."""
    _env(monkeypatch, switch=True, local=True)
    rig["write_run_issues"]()
    r = rig["client"].get(f"/runs/{rig['run_id']}")
    assert r.status_code == 200
    for text in ("assigned-note", "loom paused this issue.", "Raise RUN_BUDGET_TOKENS",
                 "VP escalation.", "Which database?"):
        assert text in r.text
    i_assigned = r.text.index("assigned-note")
    i_pause = r.text.index("loom paused this issue.")
    i_esc = r.text.index("VP escalation.")
    assert i_assigned < i_pause < i_esc < r.text.index("Which database?")
    assert _fallbacks(rig["events"]) == []


def test_switch_on_no_run_issues_falls_back_typed(rig, monkeypatch):
    """SIMULATION E8/E12 — switch on, the run wrote to no other issue: the assigned issue's
    comment is shown and exactly one typed run_page_issue_set_fallback is recorded."""
    _env(monkeypatch, switch=True, local=True)
    r = rig["client"].get(f"/runs/{rig['run_id']}")
    assert r.status_code == 200
    assert "assigned-note" in r.text
    fallbacks = _fallbacks(rig["events"])
    assert len(fallbacks) == 1
    detail = fallbacks[0]["detail"]
    assert detail["reason"] == "no_run_created_issues"
    assert detail["page"] == "run"
    assert detail["issue_id"] == rig["assigned"]


def test_switch_off_byte_identical_with_run_issues(rig, monkeypatch):
    """SIMULATION E8/E12 — switch off with pause and escalation state present: no new code is
    reached, the page equals the template render without comments, and no comment event."""
    def _unreachable(*_a, **_k):
        raise AssertionError("run-issue lookup with the switch off")

    rig["write_run_issues"]()
    monkeypatch.setattr(board_comments, "read_run_board_comments", _unreachable)
    monkeypatch.setattr(board_comments, "run_issue_refs", _unreachable)
    r = rig["client"].get(f"/runs/{rig['run_id']}")
    assert r.status_code == 200
    row = _row(rig)
    golden = Environment(autoescape=True).from_string(server_ui._DETAIL_TEMPLATE).render(
        css=_BASE_CSS,
        run_id=rig["run_id"],
        status=RunStatus.awaiting_approval.value,
        badge=_BADGE_CLASS[RunStatus.awaiting_approval],
        repo_url="https://github.com/a/r",
        need="ship it",
        pause_state=json.dumps(row.pause_state, indent=2),
        pending_gate=json.dumps(row.pending_gate, indent=2),
        events=[],
        approve_url="",
        answer_url="",
        board_comments=[],
    )
    assert r.text == golden
    assert [e for e in _events(rig["events"])
            if e["kind"].startswith("board_comments_") or e["kind"] == _FALLBACK] == []


def test_run_issue_refs_typed_order_and_dedup(rig):
    """SIMULATION E8/E12 — run_issue_refs derives the set from typed records in the fixed
    order (pause keys, escalation gate, checkpoint escalation_ref, sorted plane_refs),
    removes duplicates and never includes the assigned issue."""
    rig["write_run_issues"]()
    pid, own, esc = rig["pid"], rig["own"], rig["esc"]
    refs = board_comments.run_issue_refs(
        _row(rig),
        plane_refs_for=lambda _rid: [(pid, own), (pid, "p2"), (pid, rig["assigned"])],
        escalation_ref_for=lambda _rid: (pid, esc))
    assert refs == [(pid, own), (pid, esc), (pid, "p2")]
    assert (pid, rig["assigned"]) not in refs


def test_lookup_failure_falls_back_to_assigned(rig, monkeypatch):
    """SIMULATION E8/E12 — a checkpoint lookup raising sqlite3.OperationalError: only the
    assigned issue's comment is returned and one typed fallback names the lookup failure."""
    _env(monkeypatch, switch=True, local=True)
    rig["write_run_issues"]()

    def _broken(_rid):
        raise sqlite3.OperationalError("database is locked")

    texts = board_comments.read_run_board_comments(
        rig["engine"], _row(rig), ledger=EventLedger(rig["events"]),
        plane_refs_for=_broken, escalation_ref_for=lambda _rid: None)
    assert texts == ["assigned-note"]
    fallbacks = _fallbacks(rig["events"])
    assert len(fallbacks) == 1
    assert fallbacks[0]["detail"]["reason"] == "run_issue_lookup_failed"
