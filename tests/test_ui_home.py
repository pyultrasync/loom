"""Hermetic home-page render + F4 shared-poll tests (DASHBOARD-SPEC §2/§3, §4.5).

The home page answers "what needs me?": render.render_needs_me surfaces
awaiting_approval + paused first (SIMULATION E10/E11/E13), each row carries the
run's need text, and base.html references only the vendored local static assets
and opens exactly one feed connection. F4 (red-review): the DB poll is a single
shared app-level coroutine (feed.poll_run_statuses) — feed connections only
snapshot + drain. Pure test-client render + fake waits — no browser, no network.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import Session as DBSession

from loom.storage import Run, RunStatus, init_db, make_engine
from loom.ui.bus import EventBus
from loom.ui.feed import poll_run_statuses
from loom.ui.routes import configure_ui

pytestmark = pytest.mark.unit


@pytest.fixture
def anyio_backend():
    return "asyncio"


def _engine_with_runs(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    with DBSession(engine) as db:
        db.add(Run(run_id="gate", user_id="u", need="approve the ship",
                   status=RunStatus.awaiting_approval, updated_ts=3))
        db.add(Run(run_id="rp", user_id="u", need="disk full — resume",
                   status=RunStatus.resource_paused, updated_ts=2))
        db.add(Run(run_id="run", user_id="u", need="just running",
                   status=RunStatus.running, updated_ts=1))
        db.commit()
    return engine


def _client(engine, monkeypatch, *, authed=True):
    """Session-gated pages (red-review F1): tests authenticate by patching the
    resolver both routes import — anonymous requests must 303 to login."""
    import loom.ui.feed as F
    import loom.ui.routes as R

    if authed:
        monkeypatch.setattr(R, "resolve_session", lambda *a, **k: object())
        monkeypatch.setattr(F, "resolve_session", lambda *a, **k: object(),
                            raising=False)
        import loom.server.sessions as S
        monkeypatch.setattr(S, "resolve_session", lambda *a, **k: object())
    app = FastAPI()
    configure_ui(app, bus=EventBus(), engine=engine)
    return TestClient(app)


def test_home_renders_triage_static_and_single_feed_hookup(tmp_path, monkeypatch):
    """§2/§3: home surfaces awaiting_approval + paused first via the needs_me
    partial (with need text) and references only local static assets + one feed."""
    html = _client(_engine_with_runs(tmp_path), monkeypatch).get("/ui/").text
    assert 'id="needs-me"' in html
    assert html.index('data-run="gate"') < html.index('data-run="rp"')  # approval first
    assert 'data-run="run"' not in html  # running is not operator-actionable
    assert "approve the ship" in html     # each needs_me row surfaces need text
    assert "/ui/static/datastar.js" in html
    assert "/ui/static/theme.css" in html
    assert "http://" not in html and "https://" not in html  # no CDN/external URL
    assert html.count("@get('/ui/feed')") == 1  # exactly one feed connection
    # data-init is Datastar v1.0's run-on-load plugin — data-on-load never
    # fired (verified live 2026-08-03: zero /ui/feed requests until the swap)
    assert 'data-init="@get(\'/ui/feed\')"' in html


def test_base_layout_links_tokens_css(tmp_path, monkeypatch):
    """DASHBOARD-SPEC B12 THEME foundation (b12-theme-tokens): every session-
    gated page inherits the extracted the predecessor design tokens via a base-
    template stylesheet link, alongside the existing theme.css link."""
    html = _client(_engine_with_runs(tmp_path), monkeypatch).get("/ui/").text
    assert "/ui/static/tokens.css" in html
    assert "/ui/static/theme.css" in html  # tokens are additive, not a replacement


def test_home_lists_every_run_as_a_card(tmp_path, monkeypatch):
    html = _client(_engine_with_runs(tmp_path), monkeypatch).get("/ui/").text
    for rid in ("gate", "rp", "run"):
        assert f'id="run-{rid}"' in html


@pytest.mark.anyio
async def test_shared_poll_is_single_db_poll_and_publishes_on_change():
    """F4: one shared coroutine reads statuses and publishes the changed element
    id + needs-me to the bus; per-connection feeds never poll the DB."""
    bus = EventBus(debounce_ms=0)
    published: list[str] = []

    async def _spy(element_id):
        published.append(element_id)

    bus.publish = _spy
    states = iter([{"1": "queued"}, {"1": "running"}])

    def read():
        return dict(next(states))

    async def fake_sleep(_poll_sec):
        return

    await poll_run_statuses(bus, read_statuses=read, sleep=fake_sleep,
                            poll_sec=0.0, max_ticks=2)  # tick 1 seeds, tick 2 deltas
    assert "run-1" in published and "needs-me" in published


def test_home_and_feed_require_session(tmp_path, monkeypatch):
    """Red-review F1: anonymous /ui/ and /ui/feed must 303 to login — the
    dashboard exposes every run's need text and is NEVER anonymous."""
    client = _client(_engine_with_runs(tmp_path), monkeypatch, authed=False)
    for path in ("/ui/", "/ui/feed"):
        resp = client.get(path, follow_redirects=False)
        assert resp.status_code == 303, path
        assert resp.headers["location"] == "/auth/github"


@pytest.mark.anyio
async def test_poller_survives_a_raising_read():
    """Red-review F3: one bad tick ('database is locked') must not kill the ONE
    shared poll task — later ticks keep publishing."""
    bus = EventBus(debounce_ms=0)
    published: list[str] = []

    async def _spy(element_id):
        published.append(element_id)

    bus.publish = _spy
    states = iter([{"1": "queued"}, RuntimeError("database is locked"),
                   {"1": "running"}])

    def read():
        item = next(states)
        if isinstance(item, Exception):
            raise item
        return dict(item)

    async def fake_sleep(_poll_sec):
        return

    await poll_run_statuses(bus, read_statuses=read, sleep=fake_sleep,
                            poll_sec=0.0, max_ticks=3)
    assert "run-1" in published  # the change after the bad tick still delivered


@pytest.mark.anyio
async def test_run_card_views_register_dynamically_real_registry(tmp_path):
    """Red-review F4 (real registry, no spies): a NEW run seen by the reader
    gets a registered run-card view, so publish('run-<id>') delivers a real
    rendered card to subscriber queues."""
    import asyncio as _aio

    from fastapi import FastAPI as _App

    engine = _engine_with_runs(tmp_path)
    bus = EventBus(debounce_ms=0, sleep=lambda d: _aio.sleep(0))
    app = _App()
    configure_ui(app, bus=bus, engine=engine)
    reader = app.state.ui_read_statuses

    statuses = reader()  # first read: registers views + seeds cache
    assert "gate" in statuses
    _sub, queue = bus.subscribe()
    await bus.publish("run-gate")
    while bus._pending:
        await _aio.sleep(0)
    element_id, html = queue.get_nowait()
    assert element_id == "run-gate"
    assert 'id="run-gate"' in html and "approve the ship" in html
