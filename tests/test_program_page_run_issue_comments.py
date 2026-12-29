"""program-page-run-issue-comments — with the dark BOARD_COMMENTS_ON_PAGES switch on, each
program-page node shows its own issue's comments first, then the comments of every other board
issue the node's runs wrote to (run_issue_refs over all runs, deduped). An empty or failed
lookup falls back to the node's own issue and emits ONE typed program_page_issue_set_fallback.
With the switch off the page makes no board read and is byte-identical.

SIMULATION E8/E12: the pause-remedy comment a run wrote to another issue ("raise X & resume")
is visible under the node an operator watches. Hermetic — tmp SQLite, tmp ledger, no network."""
from __future__ import annotations

import json
import sqlite3

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import Session as DBSession

from loom.config import reset_config
from loom.local_board import LocalBoard
from loom.plan.edges import upsert_program_node
from loom.plane.schemas import IssueCreate, ProjectCreate
from loom.storage import Run, RunStatus, init_db, make_engine
from loom.ui.bus import EventBus
from loom.ui.routes import configure_ui

pytestmark = pytest.mark.unit

_NODE_NOTE = "node-note"
_REMEDY = "Raise RUN_BUDGET_TOKENS & resume"
_REMEDY_ESCAPED = "Raise RUN_BUDGET_TOKENS &amp; resume"
_SWITCH = "BOARD_COMMENTS_ON_PAGES"
_FALLBACK = "program_page_issue_set_fallback"


def _env(monkeypatch, *, switch: bool) -> None:
    if switch:
        monkeypatch.setenv(_SWITCH, "true")
        monkeypatch.setenv("BOARD_BACKEND", "local")
    else:
        monkeypatch.setenv(_SWITCH, "false")
        monkeypatch.delenv("BOARD_BACKEND", raising=False)
    reset_config()


def _events(path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _fallbacks(path) -> list[dict]:
    return [e for e in _events(path) if e["kind"] == _FALLBACK]


@pytest.fixture
def rig(monkeypatch, tmp_path):
    """Program page: production configure_ui assembly (program_rig of
    test_board_comments_on_pages), seeded with a node issue and one other issue."""
    import loom.server.sessions as S
    import loom.ui.dag_panel as D
    import loom.ui.gate_panel as G
    import loom.ui.programs_router as PR
    import loom.ui.routes as R

    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "checkpoints.sqlite"))
    _env(monkeypatch, switch=False)
    for mod in (R, D, PR, S):
        monkeypatch.setattr(mod, "resolve_session", lambda *a, **k: object())
    monkeypatch.setattr(
        G, "read_gate_evidence", lambda _rid, **_k: {"run_id": _rid, "plans": []})
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    board = LocalBoard(engine)
    pid = board.create_project(ProjectCreate(name="Board", identifier="BRD")).id
    iid = board.create_issue(pid, IssueCreate(name="node")).id
    oid = board.create_issue(pid, IssueCreate(name="other")).id
    board.create_comment(pid, iid, _NODE_NOTE)
    board.create_comment(pid, oid, _REMEDY)
    with DBSession(engine) as db:
        upsert_program_node(db, program_id=pid, issue_id=iid, need="n", status="running",
                            pr_url="")
        db.commit()
    app = FastAPI()
    configure_ui(app, bus=EventBus(), engine=engine)
    client = TestClient(app, raise_server_exceptions=False)

    def add_run(**fields) -> None:
        with DBSession(engine) as db:
            db.add(Run(user_id="u", need="n", status=RunStatus.running, program_id=pid,
                       **fields))
            db.commit()

    yield {"engine": engine, "client": client, "pid": pid, "iid": iid, "oid": oid,
           "add_run": add_run, "events": tmp_path / "state" / "events.jsonl"}
    reset_config()


def test_switch_on_run_issue_comment_under_node(rig, monkeypatch):
    """SIMULATION E8/E12 — a node's run paused with a remedy on another issue: the node shows
    its own comment, then the remedy comment, and no fallback event is written."""
    _env(monkeypatch, switch=True)
    pid, iid, oid = rig["pid"], rig["iid"], rig["oid"]
    rig["add_run"](plane_issue_id=iid, pause_state={oid: {"state": "Backlog"}})
    r = rig["client"].get(f"/ui/programs/{pid}")
    assert r.status_code == 200
    marker = f"data-node-comments='{iid}'"
    assert marker in r.text
    section = r.text[r.text.index(marker):]
    assert _NODE_NOTE in section
    assert _REMEDY_ESCAPED in section
    assert section.index(_NODE_NOTE) < section.index(_REMEDY_ESCAPED)
    assert _fallbacks(rig["events"]) == []


def test_switch_on_dedup_own_issue(rig, monkeypatch):
    """SIMULATION E8/E12 — a run whose pause_state names the node's own issue too: the
    node's own comment is shown exactly once."""
    _env(monkeypatch, switch=True)
    pid, iid, oid = rig["pid"], rig["iid"], rig["oid"]
    rig["add_run"](plane_issue_id=iid,
                   pause_state={iid: {"state": "Backlog"}, oid: {"state": "Backlog"}})
    r = rig["client"].get(f"/ui/programs/{pid}")
    assert r.status_code == 200
    assert r.text.count(_NODE_NOTE) == 1
    assert _REMEDY_ESCAPED in r.text


def test_switch_on_node_without_run_falls_back_no_run(rig, monkeypatch):
    """SIMULATION E8/E12 — no run carries the node's issue: the node shows its own comment
    and exactly one program_page_issue_set_fallback with reason no_run is written."""
    _env(monkeypatch, switch=True)
    pid, iid = rig["pid"], rig["iid"]
    rig["add_run"]()
    r = rig["client"].get(f"/ui/programs/{pid}")
    assert r.status_code == 200
    assert _NODE_NOTE in r.text
    fallbacks = _fallbacks(rig["events"])
    assert [e["kind"] for e in fallbacks] == [_FALLBACK]
    assert fallbacks[0]["detail"] == {"page": "program", "project_id": pid, "issue_id": iid,
                                      "reason": "no_run"}


def test_switch_on_lookup_raises_falls_back(rig, monkeypatch):
    """SIMULATION E8/E12 — the run-issue lookup raises: the page renders the node's own
    comment only and exactly one fallback with reason run_issue_lookup_failed is written."""
    import loom.ui.board_comments as BC

    def _locked(*_a, **_k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(BC, "run_issue_refs", _locked)
    _env(monkeypatch, switch=True)
    pid, iid, oid = rig["pid"], rig["iid"], rig["oid"]
    rig["add_run"](plane_issue_id=iid, pause_state={oid: {"state": "Backlog"}})
    r = rig["client"].get(f"/ui/programs/{pid}")
    assert r.status_code == 200
    assert _NODE_NOTE in r.text
    assert _REMEDY_ESCAPED not in r.text
    fallbacks = _fallbacks(rig["events"])
    assert [e["kind"] for e in fallbacks] == [_FALLBACK]
    assert fallbacks[0]["detail"]["reason"] == "run_issue_lookup_failed"
    assert "error" in fallbacks[0]["detail"]


def test_switch_off_byte_identical_no_reads(rig, monkeypatch):
    """SIMULATION E8/E12 — switch off with run-issue data seeded: no board read or run-issue
    lookup is made and the page equals render_program_detail without comments."""
    import loom.ui.board_comments as BC
    import loom.ui.programs_router as PR
    from loom.programs import program_evidence

    def _no_read(*_a, **_k):
        raise AssertionError("board read with the switch off")

    for name in ("read_node_board_comments", "run_issue_refs", "read_board_comments"):
        monkeypatch.setattr(BC, name, _no_read)
    engine = rig["engine"]
    pid, iid, oid = rig["pid"], rig["iid"], rig["oid"]
    rig["add_run"](plane_issue_id=iid, pause_state={oid: {"state": "Backlog"}})
    r = rig["client"].get(f"/ui/programs/{pid}")
    assert r.status_code == 200
    with DBSession(engine) as db:
        nodes = PR.get_program_nodes(db, pid)
        program = next((p for p in PR.list_programs(db) if p.program_id == pid), None)
    key, reason = program_evidence.battery_ledger_key(engine, pid)
    battery = PR._current_rows(PR.read_battery_results(PR._battery_root(), key))
    proofs = PR.read_proof_artifacts(PR._proof_dir(), pid)
    expected = PR.render_program_detail(pid, nodes, battery, proofs, program,
                                        battery_key_reason=reason)
    assert r.text == expected
    assert "board-comments" not in r.text
    assert [e for e in _events(rig["events"])
            if e["kind"].startswith("board_comments_") or e["kind"] == _FALLBACK] == []
