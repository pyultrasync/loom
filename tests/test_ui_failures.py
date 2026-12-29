"""Hermetic failure-ledger view tests (DASHBOARD-SPEC B12 slice 3).

The dashboard's FAILURE-LEDGER answers 'why did runs fail': render_failure_ledger
turns tolerant-parsed events.jsonl failure rows into one escaped row each
(newest-first, class-coloured chip); the reader tolerates missing/empty/malformed
lines (counting, never raising); GET /ui/failures is session-gated like /ui/; and
the ONE shared poller publishes 'failure-ledger' only when the ledger grows. Pure
tmp-file + test-client + fake-wait — no network, no live Plane.
"""
from __future__ import annotations

import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from loom.config import reset_config
from loom.storage import init_db, make_engine
from loom.ui.bus import EventBus
from loom.ui.feed import poll_run_statuses, read_failure_ledger
from loom.ui.render import render_failure_ledger
from loom.ui.routes import configure_ui

pytestmark = pytest.mark.unit


@pytest.fixture
def anyio_backend():
    return "asyncio"


def _rec(ts, run_id, fc, error):
    return json.dumps({
        "schema_version": 1, "ts": ts, "kind": "work_failure",
        "run_id": run_id, "plan_slug": None,
        "detail": {"error": error, "failure_class": fc},
    })


def test_reader_newest_first_and_counts_malformed(tmp_path):
    """T-FAIL-1: rows come back newest-first with their class; a non-JSON line
    and a non-dict line are counted malformed; a valid non-failure event is
    skipped silently (not malformed)."""
    ledger = tmp_path / "events.jsonl"
    ledger.write_text("\n".join([
        _rec(100.0, "old", "work", "boom-old"),
        "{not valid json",
        _rec(300.0, "new", "environment", "boom-new"),
        "12345",
        json.dumps({"kind": "review_unparseable", "detail": {"text": "x"}}),
        "",
    ]) + "\n")
    rows, malformed = read_failure_ledger(ledger)
    assert [r["run_id"] for r in rows] == ["new", "old"]
    assert rows[0]["failure_class"] == "environment"
    assert malformed == 2


def test_reader_missing_and_empty_file(tmp_path):
    """T-FAIL-2: absent and empty files both yield ([], 0) — never raise."""
    assert read_failure_ledger(tmp_path / "nope.jsonl") == ([], 0)
    empty = tmp_path / "events.jsonl"
    empty.write_text("")
    assert read_failure_ledger(empty) == ([], 0)


def test_render_escapes_and_colours_chip_by_class():
    """T-FAIL-3: each row renders a class chip coloured by the existing
    --status-<class> hue token; values are escaped (injection-proof); the
    malformed count is surfaced."""
    entries = [{"ts": 2.0, "run_id": "<script>", "plan_slug": "p",
                "failure_class": "work", "detail": "err&<>"}]
    html = render_failure_ledger(entries, malformed=3)
    assert 'id="failure-ledger"' in html
    assert "var(--status-work)" in html
    assert "<script>" not in html
    assert "3" in html


def test_reader_surfaces_evidence_fields(tmp_path):
    """T-FAIL-9 (SIMULATION E13/E14): a run_failure record (B60 model_dump detail)
    surfaces stage/provisioning/classifying_rule/error_tail/error_truncated on the
    row — the fields the /ui failures page renders."""
    ledger = tmp_path / "events.jsonl"
    ledger.write_text(json.dumps({
        "schema_version": 1, "ts": 5.0, "kind": "run_failure",
        "run_id": "runE", "plan_slug": "sig-e",
        "detail": {
            "run_id": "runE", "stage": "worktree-add",
            "error_tail": "[truncated: kept last 4000 of 9000 chars]\nboom",
            "error_truncated": True,
            "provisioning": {"node": "provision", "reason": "clone failed"},
            "failure_class": "environment",
            "classifying_rule": "provisioning-stage:environment",
        },
    }) + "\n")
    rows, malformed = read_failure_ledger(ledger)
    assert malformed == 0
    r = rows[0]
    assert r["stage"] == "worktree-add"
    assert r["classifying_rule"] == "provisioning-stage:environment"
    assert r["provisioning"] == {"node": "provision", "reason": "clone failed"}
    assert r["error_truncated"] is True
    assert "[truncated:" in r["error_tail"]


def test_render_shows_all_evidence_field_groups():
    """T-FAIL-10 (SIMULATION E13/E14): the partial renders all four evidence groups
    — failing stage, provisioning-state, class+classifying-rule, and error tail with
    a visible truncation marker — for a provisioning environment failure and a work
    failure carrying gate output."""
    env_row = {
        "ts": 5.0, "run_id": "runE", "plan_slug": "sig-e",
        "failure_class": "environment", "detail": "boom",
        "stage": "worktree-add", "provisioning": {"node": "provision"},
        "classifying_rule": "provisioning-stage:environment",
        "error_tail": "[truncated: kept last 4000 of 9000 chars]\nboom",
        "error_truncated": True, "kind": "live",
    }
    work_row = {
        "ts": 6.0, "run_id": "runW", "plan_slug": "sig-w",
        "failure_class": "work", "detail": "gate said no",
        "stage": "wave_execute", "provisioning": {},
        "classifying_rule": "default:unrecognized",
        "error_tail": "assert failed at gate", "error_truncated": False,
        "kind": "live",
    }
    html = render_failure_ledger([env_row, work_row])
    assert "worktree-add" in html and "wave_execute" in html
    assert "failure-ledger__provisioning" in html and "provision" in html
    assert "var(--status-environment)" in html and "var(--status-work)" in html
    assert "provisioning-stage:environment" in html
    assert "default:unrecognized" in html
    assert "[truncated: kept last 4000 of 9000 chars]" in html
    assert "failure-ledger__truncated" in html
    assert "assert failed at gate" in html


def test_render_degrades_for_legacy_records():
    """T-FAIL-11 (text-shapes: field absent AND field empty): a legacy row predating
    the B60 evidence fields (keys absent) and a row with None/empty fields both
    render an explicit placeholder, never raising or blanking the page."""
    legacy = {"ts": 1.0, "run_id": "old", "plan_slug": "p",
              "failure_class": "work", "detail": "x", "kind": "live"}
    empty = {"ts": 2.0, "run_id": "old2", "plan_slug": "p2",
             "failure_class": "work", "detail": "y", "stage": None,
             "provisioning": {}, "classifying_rule": None,
             "error_tail": None, "error_truncated": None, "kind": "live"}
    html = render_failure_ledger([legacy, empty])
    assert "old" in html and "old2" in html
    assert "—" in html
    assert "failure-ledger__truncated" not in html


@pytest.mark.anyio
async def test_shared_poller_publishes_on_growth_only():
    """T-FAIL-4: the ONE shared poller publishes 'failure-ledger' only when the
    ledger line count GROWS — the seed tick and unchanged ticks publish nothing;
    the cache is refreshed off-loop on every change."""
    bus = EventBus(debounce_ms=0)
    published: list[str] = []

    async def _spy(element_id):
        published.append(element_id)

    bus.publish = _spy
    counts = iter([1, 1, 2, 2])  # seed, unchanged, GROW, unchanged
    refreshed: list[int] = []

    async def fake_sleep(_poll_sec):
        return

    await poll_run_statuses(
        bus, read_statuses=dict, ledger_lines=lambda: next(counts),
        refresh_ledger=lambda: refreshed.append(1),
        sleep=fake_sleep, poll_sec=0.0, max_ticks=4,
    )
    assert published.count("failure-ledger") == 1
    assert len(refreshed) == 2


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


def test_failures_page_requires_session(tmp_path, monkeypatch):
    """T-FAIL-5: anonymous GET /ui/failures 303s to login, exactly like /ui/."""
    client = _client(tmp_path, monkeypatch, authed=False)
    resp = client.get("/ui/failures", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/auth/github"


def test_classify_failure_row_labels():
    """T-FAIL-7 (SIMULATION E13-adjacent): pure live/historical labelling — exact
    inputs, no wall clock. Covers all five B53 cases."""
    from loom.ui.feed import classify_failure_row
    live = {"run_id": "r1", "plan_slug": "sig-a", "ts": 100.0}
    # non-terminal item -> live
    assert classify_failure_row(live, {"r1": "running"}, {}) == "live"
    recur = {"run_id": "r2", "plan_slug": "sig-a", "ts": 300.0}
    # terminal item, signature recurs AFTER its last resolution marker -> live
    assert classify_failure_row(recur, {"r2": "done"}, {"sig-a": 200.0}) == "live"
    old = {"run_id": "r3", "plan_slug": "sig-a", "ts": 100.0}
    # terminal item, no recurrence after resolution (marker >= ts) -> historical
    assert classify_failure_row(old, {"r3": "done"}, {"sig-a": 200.0}) == "historical"
    # terminal item, no resolution marker at all -> historical
    assert classify_failure_row(old, {"r3": "failed"}, {}) == "historical"
    # run item missing/unknown state -> live (fail-safe: never hide it)
    assert classify_failure_row(recur, {}, {}) == "live"


def test_failures_page_groups_live_before_historical(tmp_path, monkeypatch):
    """T-FAIL-8 (TRAPS production-assembly): the REAL route renders the REAL
    template; a non-terminal run groups LIVE, a terminal (done) run with no
    resolution recurrence groups HISTORICAL, and live renders before historical."""
    from sqlmodel import Session as _S

    from loom.storage import Run, RunStatus
    state = tmp_path / "state"
    state.mkdir()
    (state / "events.jsonl").write_text("\n".join([
        _rec(100.0, "liveRun", "work", "still-running"),
        _rec(90.0, "histRun", "work", "long-done"),
    ]) + "\n")
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(state / "checkpoints.sqlite"))
    reset_config()
    try:
        engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
        init_db(engine)
        with _S(engine) as db:
            db.add(Run(run_id="liveRun", user_id="u", status=RunStatus.running))
            db.add(Run(run_id="histRun", user_id="u", status=RunStatus.done))
            db.commit()
        client = _client(tmp_path, monkeypatch)
        html = client.get("/ui/failures").text
        assert 'data-group="live"' in html and 'data-group="historical"' in html
        assert html.index('data-group="live"') < html.index('data-group="historical"')
        assert html.index("liveRun") < html.index('data-group="historical"')
        assert html.index('data-group="historical"') < html.index("histRun")
    finally:
        reset_config()


def test_failures_page_lists_rows_for_session(tmp_path, monkeypatch):
    """T-FAIL-6: an authed GET /ui/failures renders rows read from the configured
    events.jsonl (config().graph_checkpoint_path parent)."""
    state = tmp_path / "state"
    state.mkdir()
    (state / "events.jsonl").write_text(_rec(9.0, "runX", "work", "kaboom") + "\n")
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(state / "checkpoints.sqlite"))
    reset_config()
    try:
        client = _client(tmp_path, monkeypatch)
        html = client.get("/ui/failures").text
        assert 'id="failure-ledger"' in html
        assert "runX" in html
        assert 'href="/ui/#run-runX"' in html
    finally:
        reset_config()
