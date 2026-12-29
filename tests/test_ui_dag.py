"""Hermetic program-DAG page tests (B49d — /ui/dag + /ui/dag/node/{issue_id}).

SIMULATION nearest matrix row: scenario 5 (wave/DAG composition) — the operator
view over the program-planner substrate. The app is built ONLY through the
production assembly seam (configure_ui); the tests never self-mount the dag
router, so a missing production mount fails loud here. In-tmpdir SQLite, no
network, no Plane.
"""

from __future__ import annotations

import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import Session as DBSession
from sqlmodel import select

from loom.plan.edges import Edge, add_edge, upsert_program_node
from loom.plan.executor import BLOCKED, FAILED, READY, RUNNING, SUCCEEDED
from loom.storage import Run, RunStatus, init_db, make_engine
from loom.ui.bus import EventBus
from loom.ui.dag_panel import read_dag
from loom.ui.routes import configure_ui

pytestmark = pytest.mark.unit


def _client(tmp_path, monkeypatch, *, authed=True):
    """Production-assembly client (mirrors test_ui_gate_panel): configure_ui is
    the ONLY mount seam. The gate-evidence reader is faked so no checkpoint DB
    is touched by the off-loop poll refresh."""
    import loom.server.sessions as S
    import loom.ui.dag_panel as D
    import loom.ui.gate_panel as G
    import loom.ui.routes as R

    if authed:
        monkeypatch.setattr(R, "resolve_session", lambda *a, **k: object())
        monkeypatch.setattr(D, "resolve_session", lambda *a, **k: object())
        monkeypatch.setattr(S, "resolve_session", lambda *a, **k: object())
    monkeypatch.setattr(
        G, "read_gate_evidence", lambda _rid, **_k: {"run_id": _rid, "plans": []})
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    app = FastAPI()
    configure_ui(app, bus=EventBus(), engine=engine)
    return app, engine, TestClient(app)


def _edge(frm, to, program="P"):
    return Edge(program_id=program, from_issue_id=frm, to_issue_id=to)


def _run(issue_id, status, *, program="P", need=""):
    return Run(user_id="u", need=need or f"need-{issue_id}", status=status,
               program_id=program, plane_issue_id=issue_id)


def test_diamond_renders_edges_and_statuses(tmp_path, monkeypatch):
    """SIMULATION scenario 5: a diamond A→{B,C}→D renders every node with its
    EXACT status→class hue token, populated only via the off-loop poll seam."""
    app, engine, client = _client(tmp_path, monkeypatch)
    with DBSession(engine) as s:
        for frm, to in (("A", "B"), ("A", "C"), ("B", "D"), ("C", "D")):
            add_edge(s, _edge(frm, to))
        s.add(_run("A", RunStatus.done))
        s.add(_run("B", RunStatus.running))
        s.add(_run("C", RunStatus.awaiting_approval))
        s.add(_run("D", RunStatus.queued))
        s.commit()
    app.state.ui_read_statuses()  # the ONE off-loop populator seam

    resp = client.get("/ui/dag")
    assert resp.status_code == 200
    html = resp.text
    for issue_id in ("A", "B", "C", "D"):
        assert f"/ui/dag/node/{issue_id}" in html
    assert f"var(--pus-status-{SUCCEEDED})" in html   # A done -> succeeded
    assert f"var(--pus-status-{RUNNING})" in html     # B running, C awaiting -> running
    assert f"var(--pus-status-{READY})" in html       # D queued -> ready
    assert f'data-status="{SUCCEEDED}"' in html
    assert f'data-status="{READY}"' in html
    assert "blocked by: B, C" in html      # D's relation line (structural, unchanged)


def test_refire_overwrites_stale_failed_node(tmp_path, monkeypatch):
    """program-linkage: a refire creates a NEW run (later created_ts) for an issue
    whose prior attempt FAILED. The off-loop nodes-writer must reflect the LATEST
    run, so read_dag (the /ui/dag source-of-truth) returns running then the refire's
    terminal state — no stale 'failed' survives. SIMULATION scenario 5."""
    app, engine, _c = _client(tmp_path, monkeypatch)
    with DBSession(engine) as s:
        old = _run("X", RunStatus.failed)          # prior attempt, created_ts=0.0
        s.add(old)
        upsert_program_node(s, program_id="P", issue_id="X", need="need-X",
                            status=RunStatus.failed.value, pr_url="")
        new = _run("X", RunStatus.running)         # refire, later created_ts
        new.created_ts = 1.0
        s.add(new)
        s.commit()
    app.state.ui_read_statuses()  # off-loop populator seam
    assert read_dag(engine)["programs"][0]["nodes"]["X"]["status"] == RUNNING
    with DBSession(engine) as s:
        row = s.exec(
            select(Run).where(Run.plane_issue_id == "X", Run.created_ts == 1.0)
        ).one()
        row.status = RunStatus.done
        s.add(row)
        s.commit()
    app.state.ui_read_statuses()
    assert read_dag(engine)["programs"][0]["nodes"]["X"]["status"] == SUCCEEDED


def test_backlog_node_when_no_run(tmp_path, monkeypatch):
    """SIMULATION scenario 5: an issue referenced only by an edge (no Run, no
    snapshot row) is synthesized as a READY node (no failed predecessor) — no error."""
    _app, engine, client = _client(tmp_path, monkeypatch)
    with DBSession(engine) as s:
        add_edge(s, _edge("X", "Y"))

    resp = client.get("/ui/dag")
    assert resp.status_code == 200
    assert "/ui/dag/node/X" in resp.text
    assert f"var(--pus-status-{READY})" in resp.text
    assert f'data-status="{READY}"' in resp.text


def test_cancelled_only_node_derives_as_no_run(tmp_path, monkeypatch):
    """loom-derivation-excludes-cancelled (criterion 1): a node whose only run is
    cancelled derives as a node with no run — READY, not SUCCEEDED/FAILED — and does
    not block its dependent. SIMULATION scenario 5."""
    app, engine, _c = _client(tmp_path, monkeypatch)
    with DBSession(engine) as s:
        add_edge(s, _edge("X", "Y"))          # X: only a cancelled run; Y: no run
        s.add(_run("X", RunStatus.cancelled))
        s.commit()
    app.state.ui_read_statuses()
    nodes = read_dag(engine)["programs"][0]["nodes"]
    assert nodes["X"]["status"] == READY          # cancelled ignored -> zero-run
    assert nodes["X"]["status"] != SUCCEEDED
    assert nodes["Y"]["status"] == READY          # X not FAILED -> Y not blocked


def test_cancelled_plus_live_failed_never_succeeds(tmp_path, monkeypatch):
    """loom-derivation-excludes-cancelled (criterion 2): a node with one cancelled
    run plus one live failed run never derives SUCCEEDED; the failed run's semantics
    win. SIMULATION scenario 5."""
    app, engine, _c = _client(tmp_path, monkeypatch)
    with DBSession(engine) as s:
        failed = _run("X", RunStatus.failed)      # created_ts=0.0
        s.add(failed)
        cancelled = _run("X", RunStatus.cancelled)
        cancelled.created_ts = 1.0                 # later than the failed run
        s.add(cancelled)
        s.commit()
    app.state.ui_read_statuses()
    status = read_dag(engine)["programs"][0]["nodes"]["X"]["status"]
    assert status == FAILED
    assert status != SUCCEEDED


def test_all_cancelled_equals_zero_runs_degenerate(tmp_path, monkeypatch):
    """loom-derivation-excludes-cancelled (criterion 3): a node whose runs are ALL
    cancelled derives to the IDENTICAL state value as a node with zero runs (exact
    equality). SIMULATION scenario 5."""
    app, engine, _c = _client(tmp_path, monkeypatch)
    with DBSession(engine) as s:
        add_edge(s, _edge("AC", "AC2"))   # AC: two cancelled runs (root)
        add_edge(s, _edge("ZR", "ZR2"))   # ZR: genuinely zero runs (root)
        r1 = _run("AC", RunStatus.cancelled)
        s.add(r1)
        r2 = _run("AC", RunStatus.cancelled)
        r2.created_ts = 1.0
        s.add(r2)
        s.commit()
    app.state.ui_read_statuses()
    nodes = read_dag(engine)["programs"][0]["nodes"]
    assert nodes["AC"]["status"] == nodes["ZR"]["status"]   # exact equality
    assert nodes["AC"]["status"] == READY


def test_empty_state(tmp_path, monkeypatch):
    """SIMULATION scenario 5: no edges and no nodes → 200 with the explicit
    empty-state, never an exception."""
    _app, _engine, client = _client(tmp_path, monkeypatch)
    resp = client.get("/ui/dag")
    assert resp.status_code == 200
    assert "No program DAG yet." in resp.text


def test_node_detail_fields_and_empty_states(tmp_path, monkeypatch):
    """SIMULATION scenario 5: the node detail shows need/status, blockers/
    dependents, and history + failure rows from a tolerant events.jsonl read;
    a node with no PR/history renders explicit empty-states."""
    from types import SimpleNamespace

    import loom.ui.dag_panel as D

    _app, engine, client = _client(tmp_path, monkeypatch)
    with DBSession(engine) as s:
        add_edge(s, _edge("Z", "A"))
        add_edge(s, _edge("A", "B"))
        upsert_program_node(s, program_id="P", issue_id="A",
                            need="build the thing", status="failed", pr_url="")
        run = _run("A", RunStatus.failed)
        s.add(run)
        s.commit()
        run_id = run.run_id

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    ledger = state_dir / "events.jsonl"
    ledger.write_text(
        json.dumps({"ts": 1.0, "run_id": run_id, "kind": "status_change"}) + "\n"
        + "not json at all\n"
        + json.dumps({"ts": 2.0, "run_id": run_id, "kind": "work_failure",
                      "detail": "boom happened"}) + "\n"
        + json.dumps({"ts": 3.0, "run_id": "other", "kind": "work_failure",
                      "detail": "not ours"}) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        D, "config",
        lambda: SimpleNamespace(graph_checkpoint_path=state_dir / "checkpoints.sqlite"))

    html = client.get("/ui/dag/node/A").text
    assert "build the thing" in html
    assert "failed" in html
    assert "Z" in html and "B" in html          # blockers / dependents
    assert "status_change" in html              # history row
    assert "boom happened" in html              # failure evidence row
    assert "not ours" not in html               # exact run_id set membership
    assert "no PR" in html                      # pr_url has no source at HEAD

    empty = client.get("/ui/dag/node/B").text   # no snapshot, no runs, no ledger rows
    assert "no PR" in empty
    assert "no history" in empty
    assert "no failures" in empty


def test_dag_and_node_session_gated(tmp_path, monkeypatch):
    """Red-review F1: anonymous /ui/dag and /ui/dag/node/{id} 303 to login —
    the DAG exposes every node's need text and is NEVER anonymous."""
    _app, _engine, client = _client(tmp_path, monkeypatch, authed=False)
    for path in ("/ui/dag", "/ui/dag/node/z"):
        resp = client.get(path, follow_redirects=False)
        assert resp.status_code == 303, path
        assert resp.headers["location"] == "/auth/github"


def test_blocked_is_hatched_and_distinct_from_failed(tmp_path, monkeypatch):
    """SIMULATION scenario 5: A(failed)->B(un-run) derives B=BLOCKED. Blocked
    carries the hatched/held border and the blocked hue; failed is solid — the
    two are distinct per-status classes from the pinned enum."""
    app, engine, _c = _client(tmp_path, monkeypatch)
    with DBSession(engine) as s:
        add_edge(s, _edge("A", "B"))
        s.add(_run("A", RunStatus.failed))
        s.commit()
    app.state.ui_read_statuses()

    dag = read_dag(engine)
    nodes = dag["programs"][0]["nodes"]
    assert nodes["A"]["status_class"] == FAILED
    assert nodes["A"]["held"] is False
    assert nodes["B"]["status_class"] == BLOCKED
    assert nodes["B"]["held"] is True
    assert nodes["A"]["hue"] != nodes["B"]["hue"]
    assert nodes["B"]["hue"] == f"var(--pus-status-{BLOCKED})"


def test_render_escapes_fields(tmp_path, monkeypatch):
    """SIMULATION scenario 5 (injection-safe): a node need containing <script>
    is escaped in the /ui/dag output — autoescape on, no |safe."""
    _app, engine, client = _client(tmp_path, monkeypatch)
    with DBSession(engine) as s:
        add_edge(s, _edge("A", "B"))
        upsert_program_node(s, program_id="P", issue_id="A",
                            need="<script>alert(1)</script>", status="running",
                            pr_url="")

    html = client.get("/ui/dag").text
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;" in html


def test_executor_written_nodes_render(tmp_path, monkeypatch):
    """SIMULATION scenario 5 (B61): execute_program writes program_nodes at each
    transition; /ui/dag renders those executor-written states, not the empty backlog."""
    from loom.plan.contracts import IssueSpec, ProgramBrief, ProgramPlan
    from loom.plan.executor import LaunchOutcome, execute_program
    from loom.plan.persist import persist_plan
    from tests.fakes.plane import FakePlane

    def _spec(title):
        return IssueSpec(title=title, need=f"need-{title}", complexity="standard",
                         model_hint="haiku", priority="none", acceptance=[f"acc-{title}"],
                         estimate_pts=1, scope_tag="s")

    _app, engine, client = _client(tmp_path, monkeypatch)
    plane = FakePlane()
    plan = ProgramPlan(brief=ProgramBrief(goal="g", config_answers={"program": "g"}),
                       issues=[_spec("A"), _spec("B")], edges=[(0, 1)])
    res = persist_plan(plan, plane, engine)
    pid, (a, b) = res.program_id, res.issue_ids
    execute_program(
        engine, plane, pid,
        launch=lambda iid, name, html: LaunchOutcome(issue_id=iid, success=True,
                                                     run_id=f"run-{iid}"),
        escalate=lambda o: None,
    )

    nodes = read_dag(engine)["programs"][0]["nodes"]
    assert nodes[a]["status_class"] == SUCCEEDED
    assert nodes[b]["status_class"] == SUCCEEDED
    resp = client.get("/ui/dag")
    assert "No program DAG yet." not in resp.text
    assert f"var(--pus-status-{SUCCEEDED})" in resp.text


def test_owner_run_verdict_survives_superseded_duplicate(tmp_path, monkeypatch):
    """2026-09-07 double launch: the OWNING run dc7bcbbd (created first) shipped and
    went done at 19:58; the duplicate dd88d1b9 (created later) failed at 19:50. The
    node verdict follows the owner's latest terminal outcome — SUCCEEDED — never the
    superseded duplicate's failure, whatever the creation order."""
    app, engine, _c = _client(tmp_path, monkeypatch)
    with DBSession(engine) as s:
        owner = _run("X", RunStatus.done)
        owner.created_ts, owner.updated_ts = 0.0, 100.0
        dup = _run("X", RunStatus.failed)
        dup.created_ts, dup.updated_ts = 1.0, 50.0
        s.add(owner)
        s.add(dup)
        s.commit()
    app.state.ui_read_statuses()
    assert read_dag(engine)["programs"][0]["nodes"]["X"]["status"] == SUCCEEDED


def test_live_run_owns_node_over_terminal_duplicate(tmp_path, monkeypatch):
    """A node with a still-live (resuming) run and a later failed duplicate reads as
    RUNNING: the live run owns the node until it reaches its own terminal."""
    app, engine, _c = _client(tmp_path, monkeypatch)
    with DBSession(engine) as s:
        live = _run("X", RunStatus.resuming)
        live.created_ts, live.updated_ts = 0.0, 10.0
        dup = _run("X", RunStatus.failed)
        dup.created_ts, dup.updated_ts = 1.0, 20.0
        s.add(live)
        s.add(dup)
        s.commit()
    app.state.ui_read_statuses()
    assert read_dag(engine)["programs"][0]["nodes"]["X"]["status"] == RUNNING


def test_two_failed_runs_latest_updated_wins(tmp_path, monkeypatch):
    """Among terminal failures the latest-updated run is the owner (a genuine refire
    that failed again reports its own, newer evidence)."""
    from loom.plan.edges import list_program_nodes
    app, engine, _c = _client(tmp_path, monkeypatch)
    with DBSession(engine) as s:
        r1 = _run("X", RunStatus.failed, need="first")
        r1.created_ts, r1.updated_ts = 0.0, 10.0
        r2 = _run("X", RunStatus.failed, need="second")
        r2.created_ts, r2.updated_ts = 1.0, 20.0
        s.add(r1)
        s.add(r2)
        s.commit()
    app.state.ui_read_statuses()
    with DBSession(engine) as s:
        node = {n.issue_id: n for n in list_program_nodes(s, "P")}["X"]
    assert (node.status, node.need) == (RunStatus.failed.value, "second")
