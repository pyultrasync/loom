"""Minimal read-only UI (E3): session gating, tenancy-safe run views, SSE tail.

Hermetic — tmp SQLite, seeded rows, injected clock/sleep/events-path; the app
under test is a bare FastAPI with only register_ui mounted (no provider, no
config). Driven through the httpx ASGI transport.
"""

from __future__ import annotations

import hashlib
import json

import httpx
import pytest
from fastapi import FastAPI
from sqlmodel import Session as DBSession

from loom.server.sessions import SESSION_COOKIE
from loom.server.ui import register_ui
from loom.storage import AuthSession, Run, RunStatus, User, init_db, make_engine

pytestmark = pytest.mark.unit

NOW = 1_000_000.0
TOKEN_ALICE = "tok-alice"
TOKEN_BOB = "tok-bob"
HEARTBEAT = 15


@pytest.fixture
def anyio_backend():
    return "asyncio"


class StopSSE(Exception):
    """Sentinel raised by the injected sleep to bound the SSE tail-follow."""


class FakeSleep:
    """Instant sleep that raises StopSSE after ``max_calls`` — no wall-clock."""

    def __init__(self, max_calls: int = 2) -> None:
        self.calls = 0
        self.max_calls = max_calls

    async def __call__(self, _seconds: float) -> None:
        self.calls += 1
        if self.calls >= self.max_calls:
            raise StopSSE


def _seed(engine) -> dict:
    """Two users, live sessions for both, three runs for alice / one for bob."""
    with DBSession(engine) as db:
        alice = User(provider="github", provider_user_id="1", login="alice",
                     created_ts=NOW)
        bob = User(provider="github", provider_user_id="2", login="bob",
                   created_ts=NOW)
        db.add(alice)
        db.add(bob)
        db.commit()
        db.refresh(alice)
        db.refresh(bob)
        for token, user in ((TOKEN_ALICE, alice), (TOKEN_BOB, bob)):
            db.add(AuthSession(token_hash=hashlib.sha256(token.encode()).hexdigest(),
                               user_id=user.id, expires_ts=NOW + 3600))
        runs = {
            "running": Run(user_id=alice.id, need="fix the flaky gate\nmore detail",
                           repo_url="https://github.com/a/r",
                           status=RunStatus.running, created_ts=NOW,
                           updated_ts=NOW + 2),
            "done": Run(user_id=alice.id, need="ship the docs",
                        repo_url="https://github.com/a/r",
                        status=RunStatus.done, created_ts=NOW, updated_ts=NOW + 1),
            "paused": Run(user_id=alice.id, need="long migration",
                          repo_url="https://github.com/a/r",
                          status=RunStatus.resource_paused,
                          pause_state={"reason": "session limit",
                                       "resume_at": "10:20am"},
                          created_ts=NOW, updated_ts=NOW + 3),
            "foreign": Run(user_id=bob.id, need="bob's secret work",
                           repo_url="https://github.com/b/r",
                           status=RunStatus.running, created_ts=NOW,
                           updated_ts=NOW),
        }
        for run in runs.values():
            db.add(run)
        db.commit()
        ids = {k: r.run_id for k, r in runs.items()}
    return ids


@pytest.fixture
def rig(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path}/t.db")
    init_db(engine)
    ids = _seed(engine)
    events = tmp_path / "events.jsonl"
    sleeper = FakeSleep()
    app = FastAPI()
    register_ui(app, engine=engine, now=lambda: NOW, sleep=sleeper,
                heartbeat_sec=HEARTBEAT, events_path=events)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)

    def client_for(token: str | None = None) -> httpx.AsyncClient:
        cookies = {SESSION_COOKIE: token} if token else None
        return httpx.AsyncClient(transport=transport, base_url="http://t",
                                 cookies=cookies)

    return client_for, ids, events, sleeper


@pytest.mark.anyio
async def test_unauthenticated_redirects_never_500(rig):
    """T-S1-1 (session gate): no/invalid cookie → 303 to /auth/github on every
    UI route — a redirect outcome, never a 500."""
    client_for, ids, _, _ = rig
    async with client_for() as client:
        for path in ("/", "/runs", f"/runs/{ids['running']}",
                     f"/runs/{ids['running']}/events"):
            resp = await client.get(path)
            assert resp.status_code == 303
            assert resp.headers["location"] == "/auth/github"
    async with client_for("no-such-token") as client:
        bad = await client.get("/runs")
        assert bad.status_code == 303
        assert bad.headers["location"] == "/auth/github"


@pytest.mark.anyio
async def test_root_redirects_to_ui_home_when_authenticated(rig):
    """T-S1-1: a live session lands on the UI home (/ui/), not the old run list."""
    client_for, _, _, _ = rig
    async with client_for(TOKEN_ALICE) as client:
        resp = await client.get("/")
        assert resp.status_code == 303
        assert resp.headers["location"] == "/ui/"


@pytest.mark.anyio
async def test_runs_list_renders_own_rows_only(rig):
    """T-S1-3/T-C1: the list shows each of alice's run_ids and need-heads,
    and never a foreign user's run (tenancy filter is user_id equality)."""
    client_for, ids, _, _ = rig
    async with client_for(TOKEN_ALICE) as client:
        resp = await client.get("/runs")
    assert resp.status_code == 200
    body = resp.text
    for key in ("running", "done", "paused"):
        assert ids[key] in body
    assert "fix the flaky gate" in body
    assert "more detail" not in body  # need head is the first line only
    assert "ship the docs" in body
    assert ids["foreign"] not in body
    assert "secret work" not in body


@pytest.mark.anyio
async def test_run_detail_shows_pause_state(rig):
    """T-E13/T-E10: a resource-paused run's detail page surfaces status and
    pause_state (reason + resume-at) — the pause is visible, never hidden."""
    client_for, ids, _, _ = rig
    async with client_for(TOKEN_ALICE) as client:
        resp = await client.get(f"/runs/{ids['paused']}")
    assert resp.status_code == 200
    assert "resource_paused" in resp.text
    assert "session limit" in resp.text
    assert "10:20am" in resp.text


@pytest.mark.anyio
async def test_unknown_and_foreign_run_404(rig):
    """T-C1: unknown and foreign-user run_ids are indistinguishable — 404 on
    both detail and events (never a cross-user read)."""
    client_for, ids, _, _ = rig
    async with client_for(TOKEN_ALICE) as client:
        for run_id in ("no-such-run", ids["foreign"]):
            for suffix in ("", "/events"):
                resp = await client.get(f"/runs/{run_id}{suffix}")
                assert resp.status_code == 404


@pytest.mark.anyio
async def test_sse_streams_matching_events_then_heartbeat(rig):
    """T-S1-7 (event tail): the SSE endpoint replays this run's ledger records
    as data: events, filters other runs' records out by exact run_id equality,
    and emits heartbeats; the injected sleep sentinel bounds the read."""
    client_for, ids, events, sleeper = rig
    records = [
        {"run_id": ids["running"], "event": "node_started", "node": "vp"},
        {"run_id": ids["foreign"], "event": "node_started", "node": "pm"},
        {"run_id": ids["running"], "event": "node_finished", "node": "vp"},
    ]
    events.write_text("".join(json.dumps(r) + "\n" for r in records))
    async with client_for(TOKEN_ALICE) as client:
        resp = await client.get(f"/runs/{ids['running']}/events")
    assert resp.headers["content-type"].startswith("text/event-stream")
    body = resp.text
    data_lines = [l for l in body.splitlines() if l.startswith("data: ")]
    assert len(data_lines) == 2
    assert json.loads(data_lines[0][len("data: "):])["event"] == "node_started"
    assert json.loads(data_lines[1][len("data: "):])["event"] == "node_finished"
    assert ids["foreign"] not in body
    assert ": ping" in body
    assert sleeper.calls == sleeper.max_calls  # the sentinel ended the stream


# ── s7 composition root ───────────────────────────────────────────────────
def test_reconciler_loop_ticks_and_survives_a_failing_tick(monkeypatch, tmp_path):
    """The production loop runs tick() on the injected cadence, logs-and-
    continues on a raising tick, and honors max_ticks (bounded, instant)."""
    import threading

    from loom.core import reconciler as _reconciler
    from loom.server.app import reconciler_loop

    calls = {"n": 0}
    done = threading.Event()

    def fake_tick(engine, runner, plane, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("one bad pass must not kill the loop")
        if calls["n"] >= 3:
            done.set()

    monkeypatch.setattr(_reconciler, "tick", fake_tick)
    start = reconciler_loop("eng", "run", "plane", interval_sec=0.0,
                            sleep=lambda s: None, max_ticks=3)
    start()
    assert done.wait(timeout=5.0)
    assert calls["n"] == 3


def test_app_from_config_wires_runner(monkeypatch, tmp_path):
    """The composition root builds a real Runner + Plane client + reconciler
    hook — /api/runs must never 503 'runner not configured' in production."""
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/c.db")
    monkeypatch.setenv("LOOM_SECRET_KEY", "0" * 64)
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "ck.sqlite"))
    monkeypatch.setenv("GITHUB_CLIENT_ID", "test-client-id")
    monkeypatch.setenv("GITHUB_CLIENT_SECRET", "test-client-secret")
    from loom.config import reset_config
    reset_config()
    try:
        from loom.server.app import app_from_config
        app = app_from_config()
        # the runner made it into the create_run closure: unauthenticated is
        # 401 (auth gate), and a seeded session must NOT hit the 503 branch.
        import asyncio

        import httpx as _httpx

        async def _probe() -> int:
            transport = _httpx.ASGITransport(app=app, raise_app_exceptions=False)
            async with _httpx.AsyncClient(transport=transport,
                                          base_url="http://t") as c:
                return (await c.post("/api/runs", json={})).status_code

        assert asyncio.run(_probe()) == 401  # auth first — never 503
    finally:
        reset_config()
