"""Hermetic shared-nav tests: every UI page links every other page.

SIMULATION nearest matrix row: scenario 5 (wave/DAG composition) — operator view
navigation. The nav markup lives only in partials/nav.html; base.html includes it
and the programs pages prepend render_nav(). The app is built ONLY through the
production configure_ui seam. In-tmpdir SQLite, no network, no Plane.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from loom.storage import init_db, make_engine
from loom.ui.bus import EventBus
from loom.ui.render import render_nav
from loom.ui.routes import configure_ui

pytestmark = pytest.mark.unit

_NAV_HREFS = (
    "/ui/",
    "/ui/failures",
    "/ui/catalog",
    "/ui/dag",
    "/ui/programs",
    "/ui/submissions",
    "/ui/settings",
    "/runs",
)


def _client(tmp_path, monkeypatch):
    """Production-assembly client (authed): configure_ui is the ONLY mount seam.
    Gate-evidence reader faked so no checkpoint DB is touched by the off-loop poll."""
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


def test_render_nav_links_every_page():
    """SIMULATION scenario 5: the shared nav partial links every page."""
    html = render_nav()
    assert '<nav class="topbar__nav">' in html
    for h in _NAV_HREFS:
        assert f'href="{h}"' in html


def test_base_pages_render_shared_nav(tmp_path, monkeypatch):
    """SIMULATION scenario 5: base.html-extending pages carry the shared nav."""
    _engine, client = _client(tmp_path, monkeypatch)
    for path in ("/ui/", "/ui/catalog"):
        resp = client.get(path)
        assert resp.status_code == 200
        assert render_nav() in resp.text


def test_programs_list_renders_shared_nav(tmp_path, monkeypatch):
    """SIMULATION scenario 5: the programs list page prepends the shared nav."""
    import loom.ui.programs_router as PR

    monkeypatch.setattr(PR, "read_battery_results", lambda *a: [])
    _engine, client = _client(tmp_path, monkeypatch)
    resp = client.get("/ui/programs")
    assert resp.status_code == 200
    assert render_nav() in resp.text
    for h in _NAV_HREFS:
        assert f'href="{h}"' in resp.text


def test_program_detail_renders_shared_nav(tmp_path, monkeypatch):
    """SIMULATION scenario 5: the program detail page prepends the shared nav."""
    import loom.ui.programs_router as PR

    monkeypatch.setattr(PR, "read_battery_results", lambda *a: [])
    monkeypatch.setattr(PR, "read_proof_artifacts", lambda *a: [])
    _engine, client = _client(tmp_path, monkeypatch)
    resp = client.get("/ui/programs/p1")
    assert resp.status_code == 200
    assert render_nav() in resp.text
    for h in _NAV_HREFS:
        assert f'href="{h}"' in resp.text
