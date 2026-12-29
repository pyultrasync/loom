"""Web program pages read the battery + proof exactly where the status command does.

SIMULATION scenario 5 (wave/DAG composition) / P-EXEC: the /ui/programs list and
detail pages resolve the battery ledger and the completion proof through the same
roots and key resolution as `loom.plan status` (loom.programs.program_evidence).
Fixtures are written ONLY through the real writers (record_red_status, write_proof),
so a writer-layout or reader-root divergence fails here. The app is built through
the production configure_ui seam. In-tmpdir SQLite, no network, no Plane.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import Session as DBSession

from loom.battery.scenario import ScenarioResult, record_red_status
from loom.config import reset_config
from loom.plan.contracts import ProgramBrief
from loom.plan.edges import set_program_source, upsert_program_node
from loom.plan.proof import CompletionProof, write_proof
from loom.plan.status_cmd import render_status
from loom.programs import completion_on_idle, program_evidence
from loom.storage import Run, RunStatus, init_db, make_engine
from loom.ui.bus import EventBus
from loom.ui.routes import configure_ui

pytestmark = pytest.mark.unit


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "checkpoints.sqlite"))
    monkeypatch.setenv("LOOM_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(program_evidence, "default_battery_root", lambda: tmp_path / "battery")
    reset_config()
    yield tmp_path
    reset_config()


def _client(tmp_path, monkeypatch):
    """Production-assembly client (same construction as tests/test_ui_programs.py)."""
    import loom.server.sessions as S
    import loom.ui.dag_panel as D
    import loom.ui.gate_panel as G
    import loom.ui.programs_router as PR
    import loom.ui.routes as R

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
    return engine, TestClient(app, raise_server_exceptions=False)


def _seed(engine, pid, answers=None):
    with DBSession(engine) as db:
        db.add(Run(user_id="u", need=f"need-{pid}", status=RunStatus.running, program_id=pid))
        upsert_program_node(
            db, program_id=pid, issue_id="I1", need="node-need", status="done", pr_url="")
        db.commit()
        if answers is not None:
            set_program_source(
                db,
                program_id=pid,
                repo="r",
                brief_json=ProgramBrief(goal="g", config_answers=answers).model_dump_json(),
            )


def _write_battery(pid, key):
    bdir = program_evidence.default_battery_root() / key
    for sid, status, detail in (("s1", "red", "r"), ("s1", "green", ""), ("s2", "red", "r")):
        record_red_status(
            ScenarioResult(program_id=pid, scenario_id=sid, theme="t", status=status,
                           detail=detail),
            battery_dir=bdir,
        )


def _write_proof(pid) -> str:
    path = write_proof(
        CompletionProof(program_id=pid, date="2026-10-20", probe_id="p", sha="abc",
                        timestamp="t", outcome_ref="o"),
        program_evidence.default_proof_dir(),
    )
    assert path is not None
    return path.name


def _pages(client, pid):
    return [client.get("/ui/programs"), client.get(f"/ui/programs/{pid}")]


def test_declared_battery_pages_match_status(env, monkeypatch):
    """SIMULATION scenario 5 / P-EXEC: brief-declared battery name → both pages show the
    current (last-per-scenario) rows and the proof filename the status command reports."""
    engine, client = _client(env, monkeypatch)
    _seed(engine, "prog-a", {"program": "batt-a"})
    _write_battery("prog-a", "batt-a")
    proof = _write_proof("prog-a")

    for resp in _pages(client, "prog-a"):
        assert resp.status_code == 200
        assert "data-scenario='s1' data-status='green'" in resp.text
        assert "data-scenario='s1' data-status='red'" not in resp.text
        assert "data-scenario='s2' data-status='red'" in resp.text
        assert proof in resp.text

    status = render_status("prog-a", engine=engine)
    assert "battery=1/2" in status
    assert proof in status


def test_no_declared_battery_name_pages_show_result_and_proof(env, monkeypatch):
    """SIMULATION scenario 5 / P-EXEC: no declared battery name → pages fall back to the
    program_id key and label the typed reason."""
    engine, client = _client(env, monkeypatch)
    _seed(engine, "prog-b", {})
    _write_battery("prog-b", "prog-b")
    proof = _write_proof("prog-b")

    for resp in _pages(client, "prog-b"):
        assert resp.status_code == 200
        assert "data-scenario='s1' data-status='green'" in resp.text
        assert "data-scenario='s2' data-status='red'" in resp.text
        assert proof in resp.text
        assert "data-battery-key-reason='no-declared-battery'" in resp.text


def test_none_recorded_state(env, monkeypatch):
    """SIMULATION scenario 5 / P-EXEC: no battery and no proof files → 200 with the
    explicit 'none recorded' label (battery + proof on detail, at least one on list)."""
    engine, client = _client(env, monkeypatch)
    _seed(engine, "prog-c")

    listing, detail = _pages(client, "prog-c")
    assert listing.status_code == 200
    assert detail.status_code == 200
    assert detail.text.count("none recorded") >= 2
    assert listing.text.count("none recorded") >= 1


def test_status_cli_unchanged_for_undeclared(env, monkeypatch):
    """SIMULATION scenario 5 / P-EXEC regression lock: the status command keeps its
    no-program_id-fallback rule for an undeclared battery."""
    engine, _tc = _client(env, monkeypatch)
    _seed(engine, "prog-b", {})
    _write_battery("prog-b", "prog-b")
    _write_proof("prog-b")

    assert "missing(no-declared-battery)" in render_status("prog-b", engine=engine)


def _label(client, pid) -> str:
    resp = client.get(f"/ui/programs/{pid}")
    assert resp.status_code == 200
    return resp.text.split("<div class='program-status'>Status: ", 1)[1].split("</div>", 1)[0]


def _record_attempt(tmp_path, pid, outcome, row=None):
    if row is not None:
        record_red_status(
            ScenarioResult(program_id=pid, scenario_id="s1", theme="t", status=row,
                           detail="r" if row == "red" else ""),
            battery_dir=program_evidence.default_battery_root() / "batt-a",
        )
    completion_on_idle._write_attempt(tmp_path / "state", pid, outcome, battery="batt-a")


@pytest.mark.parametrize(("outcome", "row", "label"), [
    (completion_on_idle.PROOF_WRITTEN, "green", "finished"),
    (completion_on_idle.RED, "red", "battery red"),
    (completion_on_idle.DISPATCHED, None, "stalled"),
    (completion_on_idle.RUN_FAILED, None, "stalled"),
    (completion_on_idle.NO_BATTERY, None, "stalled"),
])
def test_waiting_label_until_attempt_recorded(env, monkeypatch, outcome, row, label):
    """SIMULATION P-EXEC: every step done and a declared battery with no recorded attempt
    → the page says it waits for the completion check; any recorded attempt ends that."""
    engine, client = _client(env, monkeypatch)
    _seed(engine, "prog-a", {"program": "batt-a"})
    assert _label(client, "prog-a") == "waiting for completion check"

    _record_attempt(env, "prog-a", outcome, row)
    assert _label(client, "prog-a") == label


@pytest.mark.parametrize(("answers", "extra_node", "label"), [
    ({}, None, "stalled"),
    (None, None, "stalled"),
    ({"program": "batt-a"}, "failed", "stalled"),
    ({"program": "batt-a"}, "running", "in progress"),
])
def test_no_waiting_label_without_battery_or_with_undone_step(
        env, monkeypatch, answers, extra_node, label):
    """SIMULATION P-EXEC: no declared battery, or a step that is not done → the page keeps
    its existing label."""
    engine, client = _client(env, monkeypatch)
    _seed(engine, "prog-a", answers)
    if extra_node is not None:
        with DBSession(engine) as db:
            upsert_program_node(
                db, program_id="prog-a", issue_id="I2", need="node-need", status=extra_node,
                pr_url="")
            if extra_node == "running":
                db.add(Run(user_id="u", need="n", status=RunStatus.running,
                           program_id="prog-a", plane_issue_id="I2"))
            db.commit()
    assert _label(client, "prog-a") == label
