"""Hermetic /ui/programs list + detail page tests.

SIMULATION nearest matrix row: scenario 5 (wave/DAG composition) — operator view
over the programs surface. The app is built ONLY through the production configure_ui
seam; no self-mounting. In-tmpdir SQLite, no network, no Plane.
"""

from __future__ import annotations

import ast
import inspect

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import Session as DBSession

from loom.plan.edges import list_program_nodes, upsert_program_node
from loom.programs.constants import READ_MODEL_ALLOWLIST
from loom.programs.read_model import BatterySentinel, PlaneSentinel, ProofSentinel
from loom.storage import Run, RunStatus, init_db, make_engine
from loom.ui.bus import EventBus
from loom.ui.routes import configure_ui

pytestmark = pytest.mark.unit


def _client(tmp_path, monkeypatch, *, authed=True):
    """Production-assembly client: configure_ui is the ONLY mount seam.
    Gate-evidence reader faked so no checkpoint DB is touched by the off-loop poll."""
    import loom.server.sessions as S
    import loom.ui.dag_panel as D
    import loom.ui.gate_panel as G
    import loom.ui.programs_router as PR
    import loom.ui.routes as R

    if authed:
        monkeypatch.setattr(R, "resolve_session", lambda *a, **k: object())
        monkeypatch.setattr(D, "resolve_session", lambda *a, **k: object())
        monkeypatch.setattr(PR, "resolve_session", lambda *a, **k: object())
        monkeypatch.setattr(S, "resolve_session", lambda *a, **k: object())
    monkeypatch.setattr(
        G, "read_gate_evidence", lambda _rid, **_k: {"run_id": _rid, "plans": []})
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    app = FastAPI()
    configure_ui(app, bus=EventBus(), engine=engine)
    return app, engine, TestClient(app, raise_server_exceptions=False)


def _add_program(engine, *, pid="p1", issue_id="I1", status="running"):
    with DBSession(engine) as db:
        run = Run(
            user_id="u",
            need=f"need-{pid}",
            status=RunStatus.running,
            program_id=pid,
        )
        db.add(run)
        upsert_program_node(
            db,
            program_id=pid,
            issue_id=issue_id,
            need=f"node-need-{issue_id}",
            status=status,
            pr_url="",
        )
        db.commit()


def test_get_programs_zero_runs(tmp_path, monkeypatch):
    """SIMULATION scenario 5: no programs in DB → 200 with the empty-state label."""
    _app, _engine, client = _client(tmp_path, monkeypatch)
    resp = client.get("/ui/programs")
    assert resp.status_code == 200
    assert "No programs yet." in resp.text


def test_get_programs_plane_unreachable(tmp_path, monkeypatch):
    """SIMULATION scenario 5: Plane unreachable → 200 with PlaneSentinel label in body."""
    import loom.ui.programs_router as PR

    _app, engine, client = _client(tmp_path, monkeypatch)
    _add_program(engine, pid="p1", issue_id="I1")
    monkeypatch.setattr(PR, "_fetch_plane_state",
                        lambda *a: PlaneSentinel(status="unavailable"))

    resp = client.get("/ui/programs")
    assert resp.status_code == 200
    assert "PlaneSentinel" in resp.text


def test_get_programs_missing_battery(tmp_path, monkeypatch):
    """SIMULATION scenario 5: battery directory absent → 200 with BatterySentinel label."""
    import loom.ui.programs_router as PR

    _app, engine, client = _client(tmp_path, monkeypatch)
    _add_program(engine, pid="p1", issue_id="I1")
    monkeypatch.setattr(PR, "read_battery_results",
                        lambda *a: BatterySentinel(status="missing"))

    resp = client.get("/ui/programs")
    assert resp.status_code == 200
    assert "BatterySentinel" in resp.text


def test_get_program_detail_missing_proof(tmp_path, monkeypatch):
    """SIMULATION scenario 5: proof directory absent → 200 with ProofSentinel label."""
    import loom.ui.programs_router as PR

    _app, engine, client = _client(tmp_path, monkeypatch)
    _add_program(engine, pid="p1", issue_id="I1")
    monkeypatch.setattr(PR, "read_proof_artifacts",
                        lambda *a: ProofSentinel(status="absent"))
    monkeypatch.setattr(PR, "read_battery_results",
                        lambda *a: [])

    resp = client.get("/ui/programs/p1")
    assert resp.status_code == 200
    assert "ProofSentinel" in resp.text


def test_get_program_detail_completion_proof_rendered(tmp_path, monkeypatch):
    """wire-completion-proof-renderer-single-path (SIMULATION scenario 5): a program
    whose every node is 'done' renders the completion_proof renderer block on the
    detail page (its production caller); the old proof-text scenario-row parse is gone."""
    import loom.ui.programs_router as PR
    from loom.programs.read_model import BatteryResultRow

    _app, engine, client = _client(tmp_path, monkeypatch)
    _add_program(engine, pid="p1", issue_id="I1", status="done")
    monkeypatch.setattr(
        PR, "read_battery_results",
        lambda *a: [
            BatteryResultRow(program_id="p1", scenario_id="uc-a", theme="t", status="green")
        ],
    )
    resp = client.get("/ui/programs/p1")
    assert resp.status_code == 200
    assert "What this program set out to do" in resp.text
    assert "need-p1" in resp.text
    assert "What it produced" in resp.text
    assert "Acceptance battery scenarios passed: 1 of 1 green" in resp.text
    assert "proof-scenario" not in resp.text


def test_get_program_detail_battery_rows_inline(tmp_path, monkeypatch):
    """SIMULATION scenario 5: each battery scenario renders its pass/fail state
    inline on the detail page, sourced from program state (not a DB read)."""
    import loom.ui.programs_router as PR
    from loom.programs.read_model import BatteryResultRow

    _app, engine, client = _client(tmp_path, monkeypatch)
    _add_program(engine, pid="p1", issue_id="I1")
    monkeypatch.setattr(
        PR, "read_battery_results",
        lambda *a: [
            BatteryResultRow(program_id="p1", scenario_id="uc-a", theme="t1", status="green"),
            BatteryResultRow(program_id="p1", scenario_id="uc-b", theme="t2", status="red"),
        ],
    )
    resp = client.get("/ui/programs/p1")
    assert resp.status_code == 200
    assert "2 battery result(s)" in resp.text
    assert "data-scenario='uc-a'" in resp.text and "data-status='green'" in resp.text
    assert "data-scenario='uc-b'" in resp.text and "data-status='red'" in resp.text


_MARKUP = "<b>bold</b><script>alert(1)</script>"


def _add_markup_program(engine, *, status):
    with DBSession(engine) as db:
        db.add(
            Run(
                user_id="u",
                need='goal <i>x</i> & "q"',
                status=RunStatus.running,
                program_id="p1",
            )
        )
        upsert_program_node(
            db, program_id="p1", issue_id="I1", need=_MARKUP, status=status, pr_url=""
        )
        db.commit()


def test_programs_list_escapes_task_text(tmp_path, monkeypatch):
    """SIMULATION scenario 5: task text with markup renders escaped on the list page."""
    import loom.ui.programs_router as PR

    _app, engine, client = _client(tmp_path, monkeypatch)
    _add_markup_program(engine, status="running")
    monkeypatch.setattr(PR, "read_battery_results", lambda *a: [])
    resp = client.get("/ui/programs")
    assert resp.status_code == 200
    text = resp.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in text
    assert "&lt;b&gt;bold&lt;/b&gt;" in text
    assert "<script>" not in text
    assert "<b>bold</b>" not in text
    assert "&amp;lt;" not in text


def test_program_detail_escapes_task_text(tmp_path, monkeypatch):
    """SIMULATION scenario 5: task text with markup renders escaped on the detail page."""
    import loom.ui.programs_router as PR

    _app, engine, client = _client(tmp_path, monkeypatch)
    _add_markup_program(engine, status="running")
    monkeypatch.setattr(PR, "read_battery_results", lambda *a: [])
    resp = client.get("/ui/programs/p1")
    assert resp.status_code == 200
    text = resp.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in text
    assert "&lt;b&gt;bold&lt;/b&gt;" in text
    assert "<script>" not in text
    assert "<b>bold</b>" not in text
    assert "&amp;lt;" not in text


def test_program_detail_escapes_completion_proof_text(tmp_path, monkeypatch):
    """SIMULATION scenario 5: completion-proof text renders escaped exactly once."""
    import loom.ui.programs_router as PR

    _app, engine, client = _client(tmp_path, monkeypatch)
    _add_markup_program(engine, status="done")
    monkeypatch.setattr(PR, "read_battery_results", lambda *a: [])
    resp = client.get("/ui/programs/p1")
    assert resp.status_code == 200
    text = resp.text
    proof = text[text.index("<div class='completion-proof'>"):]
    assert "goal &lt;i&gt;x&lt;/i&gt; &amp; &quot;q&quot;" in proof
    assert "&lt;script&gt;" in proof
    assert "<i>x</i>" not in text
    assert "<script>" not in text
    assert "&amp;lt;" not in text and "&amp;amp;" not in text


def test_get_programs_session_gated(tmp_path, monkeypatch):
    """Red-review F1: unauthenticated /ui/programs → 303 to login."""
    _app, _engine, client = _client(tmp_path, monkeypatch, authed=False)
    resp = client.get("/ui/programs", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/auth/github"


def test_read_model_imports_are_allowlisted(tmp_path, monkeypatch):
    """AST assertion: every name imported from loom.programs.read_model in
    programs_router.py is a member of READ_MODEL_ALLOWLIST (read-only arc check)."""
    import loom.ui.programs_router as PR

    src = inspect.getsource(PR)
    imported = {
        alias.name
        for node in ast.walk(ast.parse(src))
        if isinstance(node, ast.ImportFrom)
        and node.module == "loom.programs.read_model"
        for alias in node.names
    }
    assert imported <= READ_MODEL_ALLOWLIST, (
        f"Non-allowlisted imports from loom.programs.read_model: {imported - READ_MODEL_ALLOWLIST}"
    )


def _add_step_run(engine, issue_id, *, status=RunStatus.done, delivery_ref="", created_ts=0.0):
    with DBSession(engine) as db:
        db.add(
            Run(
                user_id="u",
                need=f"need-{issue_id}",
                status=status,
                program_id="p1",
                plane_issue_id=issue_id,
                delivery_ref=delivery_ref,
                created_ts=created_ts,
            )
        )
        db.commit()


def _recorded_prs(engine):
    with DBSession(engine) as db:
        return {n.issue_id: n.pr_url for n in list_program_nodes(db, "p1")}


def test_status_refresh_keeps_the_owning_runs_merged_pr(tmp_path, monkeypatch):
    """SIMULATION scenario 5: repeated status refreshes keep the owning run's merged PR."""
    import loom.ui.programs_router as PR

    app, engine, client = _client(tmp_path, monkeypatch)
    monkeypatch.setattr(PR, "read_battery_results", lambda *a: [])
    _add_step_run(engine, "I1", delivery_ref="o/r#7")
    _add_step_run(engine, "I1", status=RunStatus.failed, delivery_ref="o/r#9", created_ts=1.0)
    for _ in range(2):
        app.state.ui_read_statuses()
        assert _recorded_prs(engine) == {"I1": "o/r#7"}
        page = client.get("/ui/programs/p1").text
        assert "o/r#7" in page
        proof = page[page.index("<div class='completion-proof'>"):]
        assert "- need-I1: o/r#7" in proof
        assert "(no pull request recorded)" not in proof
        assert "<dd>o/r#7</dd>" in client.get("/ui/dag/node/I1").text


def test_status_refresh_never_borrows_a_pr(tmp_path, monkeypatch):
    """SIMULATION scenario 5: a step whose owning run merged no PR is credited with none."""
    import loom.ui.programs_router as PR

    app, engine, client = _client(tmp_path, monkeypatch)
    monkeypatch.setattr(PR, "read_battery_results", lambda *a: [])
    _add_step_run(engine, "I1", delivery_ref="o/r#7")
    _add_step_run(engine, "I2")
    _add_step_run(engine, "I2", status=RunStatus.failed, delivery_ref="o/r#9", created_ts=1.0)
    app.state.ui_read_statuses()
    assert _recorded_prs(engine) == {"I1": "o/r#7", "I2": ""}
    page = client.get("/ui/programs/p1").text
    assert "- need-I2: (no pull request recorded)" in page
    assert "o/r#9" not in page
