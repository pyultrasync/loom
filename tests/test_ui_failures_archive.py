"""Hermetic failures-page archive tests (DASHBOARD-SPEC B12 slice 3; SIMULATION
E13-adjacent).

gc moves aged events.jsonl lines into events-archive.jsonl beside it; the failures
page and the shared 'failure-ledger' feed region must keep listing those archived
failure rows. read_failure_ledger merges the archive, skips archive lines that are
byte-identical (after strip) to a live line, and falls back to live rows when the
archive is unreadable. Pure tmp-file + test-client — no network, no sleeps.
"""
from __future__ import annotations

import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from loom.config import reset_config
from loom.storage import init_db, make_engine
from loom.ui.bus import EventBus
from loom.ui.feed import read_failure_ledger
from loom.ui.routes import configure_ui

pytestmark = pytest.mark.unit

_EMPTY = "No failures recorded."


def _rec(ts, run_id, fc, error):
    return json.dumps({
        "schema_version": 1, "ts": ts, "kind": "work_failure",
        "run_id": run_id, "plan_slug": None,
        "detail": {"error": error, "failure_class": fc},
    })


def _client(tmp_path, monkeypatch, *, authed=True):
    import loom.ui.feed as F
    import loom.ui.routes as R
    if authed:
        monkeypatch.setattr(R, "resolve_session", lambda *a, **k: object())
        monkeypatch.setattr(F, "resolve_session", lambda *a, **k: object(),
                            raising=False)
        import loom.server.sessions as S
        monkeypatch.setattr(S, "resolve_session", lambda *a, **k: object())
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    app = FastAPI()
    configure_ui(app, bus=EventBus(), engine=engine)
    return TestClient(app)


def _state(tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(state / "checkpoints.sqlite"))
    reset_config()
    return state


def test_archive_only_rows_render(tmp_path, monkeypatch):
    """T-FAIL-ARCH-1: with no events.jsonl, a failure row that lives only in
    events-archive.jsonl is returned by the reader and listed on GET /ui/failures
    (the empty-state message does not render)."""
    state = _state(tmp_path, monkeypatch)
    try:
        (state / "events-archive.jsonl").write_text(
            _rec(50.0, "archRun", "work", "old-boom") + "\n")
        rows, malformed = read_failure_ledger(
            state / "events.jsonl", state / "events-archive.jsonl")
        assert [r["run_id"] for r in rows] == ["archRun"]
        assert malformed == 0
        html = _client(tmp_path, monkeypatch).get("/ui/failures").text
        assert "archRun" in html
        assert _EMPTY not in html
    finally:
        reset_config()


def test_archive_line_duplicating_live_line_is_skipped(tmp_path, monkeypatch):
    """T-FAIL-ARCH-2: a line gc copied to the archive but did not yet remove from
    events.jsonl (byte-identical) is listed once; a distinct live-only row stays."""
    state = _state(tmp_path, monkeypatch)
    try:
        dup = _rec(70.0, "dupRun", "work", "twice")
        (state / "events.jsonl").write_text(
            dup + "\n" + _rec(80.0, "liveOnly", "environment", "x") + "\n")
        (state / "events-archive.jsonl").write_text(dup + "\n")
        rows, _ = read_failure_ledger(
            state / "events.jsonl", state / "events-archive.jsonl")
        ids = [r["run_id"] for r in rows]
        assert len(rows) == 2
        assert ids.count("dupRun") == 1
        assert "liveOnly" in ids
        html = _client(tmp_path, monkeypatch).get("/ui/failures").text
        assert html.count('data-run="dupRun"') == 1
    finally:
        reset_config()


def test_no_live_no_archive_shows_empty_state(tmp_path, monkeypatch):
    """T-FAIL-ARCH-3: neither file exists -> reader ([], 0) and the page still
    renders the pre-existing empty-state message."""
    state = _state(tmp_path, monkeypatch)
    try:
        assert read_failure_ledger(
            state / "events.jsonl", state / "events-archive.jsonl") == ([], 0)
        html = _client(tmp_path, monkeypatch).get("/ui/failures").text
        assert _EMPTY in html
    finally:
        reset_config()


def test_unreadable_archive_falls_back_to_live_rows(tmp_path):
    """T-FAIL-ARCH-4: an archive path that is a directory (read raises
    IsADirectoryError) yields the live rows only — the reader never raises."""
    live = tmp_path / "events.jsonl"
    live.write_text(_rec(10.0, "liveRun", "work", "boom") + "\n")
    archive = tmp_path / "events-archive.jsonl"
    archive.mkdir()
    rows, malformed = read_failure_ledger(live, archive)
    assert [r["run_id"] for r in rows] == ["liveRun"]
    assert malformed == 0


def test_merged_order_and_feed_refresh_include_archive(tmp_path, monkeypatch):
    """T-FAIL-ARCH-5: merged rows sort newest-first across live and archive, and
    the production assembly's shared 'failure-ledger' feed region (refreshed via
    app.state.ui_refresh_ledger) includes the archived run."""
    state = _state(tmp_path, monkeypatch)
    try:
        (state / "events.jsonl").write_text(
            _rec(300.0, "newRun", "work", "new-boom") + "\n")
        (state / "events-archive.jsonl").write_text(
            _rec(100.0, "oldRun", "work", "old-boom") + "\n")
        rows, _ = read_failure_ledger(
            state / "events.jsonl", state / "events-archive.jsonl")
        assert [r["run_id"] for r in rows] == ["newRun", "oldRun"]

        engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
        init_db(engine)
        bus = EventBus()
        app = FastAPI()
        configure_ui(app, bus=bus, engine=engine)
        assert hasattr(app.state, "ui_refresh_ledger")
        app.state.ui_refresh_ledger()
        views = dict(bus.snapshot())
        assert "oldRun" in views["failure-ledger"]
        assert "newRun" in views["failure-ledger"]
    finally:
        reset_config()
