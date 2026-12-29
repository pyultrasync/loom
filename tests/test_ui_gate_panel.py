"""Hermetic approval-gate evidence panel tests (DASHBOARD-SPEC B12 slice 4).

The gate panel answers 'should I approve this?' in place: render_gate_panel turns
per-plan evidence (contract summary, drift report, mechcheck when present, base->
head shas) into ONE escaped partial addressed by the stable id gate-{run_id} using
the dashboard hue tokens; the checkpoint/drift reader is FAKED (no real DB or
filesystem state); the ONE shared poller publishes gate-{run_id} on entry to AND
exit from awaiting_approval; GET /ui/gate/{run_id} is session-gated like /ui/. Pure
test-client + fake-wait — no network, no live Plane.
"""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from loom.storage import init_db, make_engine
from loom.ui.bus import EventBus
from loom.ui.feed import poll_run_statuses
from loom.ui.gate_panel import read_gate_evidence, render_gate_panel
from loom.ui.routes import configure_ui

pytestmark = pytest.mark.unit


@pytest.fixture
def anyio_backend():
    return "asyncio"


def _evidence(**over):
    plan = {
        "slug": "b12-x", "objective": "do the thing",
        "allowed_files": ["loom/ui/gate_panel.py"],
        "forbidden_files": ["loom/core/graph.py"],
        "drift_report": "clean & tidy",
        "mechcheck": "<p><b>mechanical check:</b> clean</p>",
        "base_sha": "base111", "head_sha": "head222",
    }
    plan.update(over)
    return {"run_id": "rGATE", "plans": [plan]}


def test_render_stable_id_hue_tokens_and_fields():
    """T-GATE-1: stable id gate-<run_id>, hue token, and every contract/drift/
    mechcheck/sha field present."""
    html = render_gate_panel(_evidence())
    assert 'id="gate-rGATE"' in html
    assert "var(--accent)" in html
    assert "b12-x" in html
    assert "do the thing" in html
    assert "loom/ui/gate_panel.py" in html
    assert "loom/core/graph.py" in html
    assert "clean &amp; tidy" in html  # drift text, escaped
    assert "mechanical check" in html
    assert "base111" in html and "head222" in html


def test_render_escapes_all_fields():
    """T-GATE-2: injection-safe — a <script>/<img> in any field is escaped."""
    html = render_gate_panel(_evidence(objective="<script>x</script>",
                                       drift_report="<img src=x>"))
    assert "<script>" not in html
    assert "<img src=x>" not in html


def test_render_mechcheck_absent_degrades():
    """T-GATE-3: mechcheck None renders no mechcheck block; panel still valid."""
    html = render_gate_panel(_evidence(mechcheck=None))
    assert 'id="gate-rGATE"' in html
    assert "gate-panel__mechcheck" not in html


def test_render_empty_is_retracted():
    """T-GATE-4: no plans -> the empty/retracted panel keeps the stable id so
    Datastar morphs it back out when a run leaves awaiting_approval."""
    html = render_gate_panel({"run_id": "rGATE", "plans": []})
    assert 'id="gate-rGATE"' in html
    assert "gate-panel__plan" not in html


def test_reader_tolerant_missing_checkpoint(tmp_path):
    """T-GATE-5: absent checkpoint -> empty evidence, never raises (mirrors the
    reconciler's tolerant _checkpoint_refs). No real DB state."""
    ev = read_gate_evidence("nope", checkpoint_path=tmp_path / "missing.sqlite")
    assert ev == {"run_id": "nope", "plans": []}


@pytest.mark.anyio
async def test_shared_poller_publishes_gate_on_entry_and_exit():
    """T-GATE-6: the ONE shared poller publishes gate-<id> when a run ENTERS and
    when it LEAVES awaiting_approval; the seed tick publishes nothing."""
    bus = EventBus(debounce_ms=0)
    published: list[str] = []

    async def _spy(element_id):
        published.append(element_id)

    bus.publish = _spy
    statuses = iter([
        {"r": "running"},            # seed — no publish
        {"r": "awaiting_approval"},  # ENTER -> gate-r
        {"r": "done"},               # EXIT  -> gate-r
    ])
    published_before_tick: list[int] = []

    def _read():
        published_before_tick.append(len(published))
        return next(statuses)

    async def fake_sleep(_):
        return

    await poll_run_statuses(
        bus, read_statuses=_read,
        sleep=fake_sleep, poll_sec=0.0, max_ticks=3,
    )
    assert published.count("gate-r") == 2
    assert published_before_tick[1] == 0  # nothing published on the seed tick


def _client(tmp_path, monkeypatch, *, authed=True):
    import loom.ui.gate_panel as G
    import loom.ui.routes as R
    if authed:
        monkeypatch.setattr(R, "resolve_session", lambda *a, **k: object())
        import loom.server.sessions as S
        monkeypatch.setattr(S, "resolve_session", lambda *a, **k: object())
    # the reader is FAKED — no real checkpoint DB is touched by the panel
    monkeypatch.setattr(G, "read_gate_evidence", lambda _rid, **_k: _evidence())
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    app = FastAPI()
    configure_ui(app, bus=EventBus(), engine=engine)
    return TestClient(app)


def test_gate_route_requires_session(tmp_path, monkeypatch):
    """T-GATE-7: anonymous GET /ui/gate/<id> 303s to login, exactly like /ui/."""
    client = _client(tmp_path, monkeypatch, authed=False)
    resp = client.get("/ui/gate/rGATE", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/auth/github"


def test_gate_route_renders_panel_for_session(tmp_path, monkeypatch):
    """T-GATE-8: an authed GET /ui/gate/<id> renders the panel from the (faked,
    off-loop) reader — stable id + evidence present."""
    client = _client(tmp_path, monkeypatch)
    html = client.get("/ui/gate/rGATE").text
    assert 'id="gate-rGATE"' in html
    assert "do the thing" in html


def test_gate_view_registered_as_live_region(tmp_path, monkeypatch):
    """T-GATE-9: after one off-loop poll refresh the gate-<id> view is registered,
    so the state-carrying reconnect snapshot carries it."""
    import loom.ui.gate_panel as G
    import loom.ui.routes as R
    monkeypatch.setattr(G, "read_gate_evidence", lambda _rid, **_k: _evidence())
    monkeypatch.setattr(
        R, "read_run_rows",
        lambda _engine: [{"run_id": "rGATE", "status": "awaiting_approval",
                          "need": ""}])
    bus = EventBus()
    app = FastAPI()
    configure_ui(app, bus=bus, engine=object())
    app.state.ui_read_statuses()  # one off-loop refresh: registers views + cache
    ids = {eid for eid, _ in bus.snapshot()}
    assert "gate-rGATE" in ids
