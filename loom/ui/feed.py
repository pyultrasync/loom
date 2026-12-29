"""loom.ui.feed — GET /ui/feed SSE endpoint (DASHBOARD-SPEC §4).

The reactive core of the B12 signature dashboard: one long-lived
GET /ui/feed SSE stream (datastar-py DatastarResponse) a page opens once. On
every (re)connect the feed first pushes FULL renders of every registered live
region (state-carrying reconnect, §4.1), then thereafter pushes only
changed-element partial deltas. The delta source for this slice is a DB poll
of the runs table (the decided fallback event source, §4.5): each tick reads
run statuses and, for every run whose status CHANGED since the previous tick,
publishes the run's element id to the in-process EventBus; the feed drains its
own bounded queue and frames each delivered (element_id, html) as one Datastar
patch event. The bus never speaks SSE (§2.1) — framing lives here in _frame.

The poll wait rides a keyword-only ``sleep=`` seam (injectable-waits doctrine,
matching register_ui / cancel_run); ``max_ticks`` bounds the generator so the
hermetic suite cannot deadlock. No real-clock wait is reachable from tests or
import-smoke.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from pathlib import Path

from datastar_py import ServerSentEventGenerator as _SSE
from datastar_py.fastapi import DatastarResponse
from fastapi import APIRouter, Request
from sqlmodel import Session as DBSession
from sqlmodel import select

from loom.config import config
from loom.storage import Run, RunStatus
from loom.ui import render as _render
from loom.ui.bus import EventBus

router = APIRouter()

_log = logging.getLogger("loom.ui.feed")

_POLL_SEC = 1.0

_FAILURE_CLASSES = ("transient", "resource", "environment", "work")
_DETAIL_EXCERPT_MAX = 200


def _events_path() -> Path:
    """The append-only failure ledger sits beside the graph checkpoint DB
    (catalog.yaml observability.ledgers): <checkpoint dir>/events.jsonl."""
    return config().graph_checkpoint_path.parent / "events.jsonl"


def _archive_path() -> Path:
    """The events archive that gc moves aged events.jsonl lines into (loom/core/gc.py
    _gc_events: events_path.parent / "events-archive.jsonl"); plain JSONL, append-only."""
    return _events_path().parent / "events-archive.jsonl"


def _ledger_line_count(path) -> int:
    """Cheap change-detector for the shared poller — count non-blank lines
    without JSON parsing. Missing file -> 0; never raises."""
    p = Path(path)
    if not p.exists():
        return 0
    return sum(1 for line in p.read_text(encoding="utf-8").splitlines() if line.strip())


def _detail_excerpt(detail) -> str:
    """One short excerpt for a failure row (escaped later by Jinja) — the
    record's error or free text, truncated. Non-dict/absent detail -> ""."""
    if not isinstance(detail, dict):
        return ""
    text = detail.get("error") or detail.get("text") or ""
    if not isinstance(text, str):
        text = str(text)
    return text[:_DETAIL_EXCERPT_MAX]


def read_failure_ledger(path, archive_path=None) -> tuple[list[dict], int]:
    """Tolerant read of the events.jsonl ledger (DASHBOARD-SPEC B12 slice 3):
    return (failure rows newest-first, malformed_line_count). A missing or empty
    file yields ([], 0). A line that is not valid JSON, or not a dict, is COUNTED
    as malformed and skipped; a valid record without a recognised failure_class
    (e.g. a non-failure event) is skipped SILENTLY. The reader NEVER raises
    (text-shape doctrine); it mirrors EventLedger's line-per-record shape without
    importing or mutating loom.core.events.

    When archive_path is given, rows from the gc events archive are merged in.
    An archive line byte-identical (after strip) to a live line is skipped (gc
    copies lines verbatim, so a crash between archive fsync and main rewrite
    leaves exact duplicates); live lines are never deduped among themselves.
    A missing archive -> live rows only; an unreadable archive -> a logged
    warning and live rows only, never raises. Missing live AND archive files
    still yield ([], 0)."""
    p = Path(path)
    live_text = p.read_text(encoding="utf-8") if p.exists() else ""
    live_lines = live_text.splitlines()
    live_set = {ln.strip() for ln in live_lines if ln.strip()}
    archive_lines: list[str] = []
    if archive_path is not None and Path(archive_path).exists():
        try:
            archive_lines = Path(archive_path).read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError) as exc:
            _log.warning(
                "failure ledger archive unreadable, showing live rows only: %s: %s",
                archive_path, exc,
            )
            archive_lines = []
    rows: list[dict] = []
    malformed = 0
    for line in live_lines + [ln for ln in archive_lines if ln.strip() not in live_set]:
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            malformed += 1
            continue
        if not isinstance(rec, dict):
            malformed += 1
            continue
        detail = rec.get("detail")
        fc = detail.get("failure_class") if isinstance(detail, dict) else None
        if fc not in _FAILURE_CLASSES:
            continue  # a valid non-failure event — skipped, not malformed
        rows.append({
            "ts": rec.get("ts"),
            "run_id": rec.get("run_id"),
            "plan_slug": rec.get("plan_slug"),
            "failure_class": fc,
            "detail": _detail_excerpt(detail),
            "stage": detail.get("stage"),
            "provisioning": detail.get("provisioning"),
            "classifying_rule": detail.get("classifying_rule"),
            "error_tail": detail.get("error_tail"),
            "error_truncated": detail.get("error_truncated"),
        })
    rows.sort(key=lambda r: r["ts"] or 0, reverse=True)
    return rows, malformed


def read_run_statuses(engine) -> dict[str, str]:
    """DB poll read (§4.5): run_id -> status.value for every run. Read-only —
    the feed never writes DB rows."""
    with DBSession(engine) as db:
        rows = db.exec(select(Run)).all()
    return {r.run_id: r.status.value for r in rows}


_TERMINAL_STATUSES = frozenset({
    RunStatus.done.value, RunStatus.failed.value, RunStatus.cancelled.value,
})  # GRAPH-SPEC §5.1: a run in one of these will not change again.


def classify_failure_row(row, run_statuses, resolutions) -> str:
    """Pure live/historical label for one failure row (B53). Returns exactly
    'live' or 'historical' — no wall-clock read, no age heuristic, no model call.

    'live' iff the row's run item is still NON-TERMINAL (run_statuses.get(run_id)
    not in _TERMINAL_STATUSES; an unknown/missing run is treated non-terminal —
    fail-safe: never hide a possibly-open failure) OR the row's signature recurs
    STRICTLY after that signature's last resolution marker (row ts > marker ts).
    Otherwise 'historical'. Signature is the row's exact ``plan_slug`` (no
    normalization). ``resolutions`` maps signature -> last-resolution ts."""
    if run_statuses.get(row.get("run_id")) not in _TERMINAL_STATUSES:
        return "live"
    marker = resolutions.get(row.get("plan_slug"))
    ts = row.get("ts")
    if marker is not None and ts is not None and ts > marker:
        return "live"
    return "historical"


def classify_failure_rows(entries, run_statuses, resolutions=None) -> list[dict]:
    """Tag each failure row with a 'kind' ('live'|'historical') via
    classify_failure_row, preserving order. ``resolutions`` defaults to {} —
    loom records NO resolution marker in storage today (B53 gap; surfaced, not
    invented as a write path), so the recurrence clause is inert in production
    and every terminal-run row is 'historical', closing the 2026-08-07 alarm."""
    res = resolutions or {}
    return [{**row, "kind": classify_failure_row(row, run_statuses, res)} for row in entries]


def _frame(html: str) -> str:
    """Wrap one rendered partial into a Datastar patch-elements SSE event — the
    single point bound to datastar-py's SSE surface (portability §4.4). Datastar
    targets the element by the id carried in the html itself."""
    return _SSE.patch_elements(html)


async def feed_events(
    bus: EventBus,
    *,
    read_statuses: Callable[[], dict[str, str]],
    sleep: Callable[[float], object] | None = None,
    poll_sec: float = _POLL_SEC,
    max_ticks: int | None = None,
    poll: bool = False,
):
    """SSE-frame generator for one feed connection (§4.1).

    Yields, in order: one framed patch per registered view from
    ``bus.snapshot()`` (the state-carrying reconnect payload), then each poll
    tick — for every run whose status CHANGED since the baseline — publishes
    the run's element id AND the needs-me aggregation, drains this connection's
    queue, and yields one framed patch per delivered delta.

    ORDERING (red-review F1): the baseline is read BEFORE the snapshot is
    yielded. Yields suspend to real network sends while another process writes
    the DB — a baseline read after the snapshot would record post-snapshot
    transitions as already-seen, silently losing them forever (terminal
    transitions have no later change to redeliver). Baseline-first makes the
    race produce at worst one duplicate idempotent morph, never a loss.

    Blocking DB reads run off-loop via asyncio.to_thread (red-review F5): a
    stalled SQLite read (busy timeout up to 30s) must not freeze every feed
    and route on the event loop. ``sleep=`` is the injectable poll wait;
    ``max_ticks`` bounds the loop (None in prod)."""
    _sleep = sleep or asyncio.sleep
    sub_id, queue = bus.subscribe()
    try:
        seen = dict(await asyncio.to_thread(read_statuses)) if poll else {}  # baseline FIRST (F1)
        for _element_id, html in bus.snapshot():
            yield _frame(html)
        ticks = 0
        while max_ticks is None or ticks < max_ticks:
            while not queue.empty():
                _element_id, html = queue.get_nowait()
                yield _frame(html)
            if poll:
                changed = False
                for run_id, status in (await asyncio.to_thread(read_statuses)).items():
                    if seen.get(run_id) != status:
                        seen[run_id] = status
                        changed = True
                        await bus.publish(f"run-{run_id}")
                if changed:
                    await bus.publish("needs-me")  # §2.1 event source (F3)
            ticks += 1
            await _sleep(poll_sec)
    finally:
        bus.unsubscribe(sub_id)


async def poll_run_statuses(
    bus: EventBus,
    *,
    read_statuses: Callable[[], dict[str, str]],
    sleep: Callable[[float], object] | None = None,
    poll_sec: float = _POLL_SEC,
    max_ticks: int | None = None,
    ledger_lines: Callable[[], int] | None = None,
    refresh_ledger: Callable[[], None] | None = None,
) -> None:
    """F4 (red-review): the ONE shared app-level DB poll. Started once at mount
    time (app lifespan), it reads run statuses off-loop and, for every run whose
    status CHANGED since the baseline, publishes the run's element id plus the
    needs-me aggregation to the bus — so per-connection feed generators only
    snapshot + drain (no per-connection DB poll remains). Baseline-first (F1);
    ``sleep=``/``max_ticks`` are the injectable seams (no real-clock wait in
    tests)."""
    _sleep = sleep or asyncio.sleep
    seen: dict[str, str] | None = None  # first successful read seeds silently
    last_count: int | None = None  # ledger line count for failure-ledger change-detect
    ticks = 0
    while max_ticks is None or ticks < max_ticks:
        try:
            current = await asyncio.to_thread(read_statuses)
            if seen is None:
                seen = dict(current)  # baseline: no publishes on the seed tick
            else:
                changed = False
                prev_ids = set(seen)  # the run SET before this tick reconciles
                _awaiting = RunStatus.awaiting_approval.value
                for run_id, status in current.items():
                    if seen.get(run_id) != status:
                        prev = seen.get(run_id)
                        seen[run_id] = status
                        changed = True
                        await bus.publish(f"run-{run_id}")
                        if _awaiting in (status, prev):
                            # B12 slice 4: the approval-gate evidence panel is a
                            # live region — publish it on ENTRY to and EXIT from
                            # awaiting_approval so an open dashboard morphs the
                            # evidence in and (on exit) back out (retracted). The
                            # gate cache was refreshed off-loop by read_statuses
                            # at the top of this same tick (F5), so the debounced
                            # render reads current evidence.
                            await bus.publish(f"gate-{run_id}")
                cur_ids = set(current)
                if cur_ids != prev_ids:
                    # B12 slice 2a: a run id appeared or disappeared — the
                    # ALL-RUNS list is a live region, so patch the whole
                    # container once (a page opened before this run started now
                    # shows it). Status-only ticks keep the cheaper per-card
                    # morph above and never reach here.
                    for gone in prev_ids - cur_ids:
                        del seen[gone]  # stop tracking runs no longer present
                    await bus.publish("runs-list")
                if changed:
                    await bus.publish("needs-me")
            if ledger_lines is not None:
                count = await asyncio.to_thread(ledger_lines)
                if last_count != count:
                    first = last_count is None
                    last_count = count
                    if refresh_ledger is not None:
                        await asyncio.to_thread(refresh_ledger)
                    if not first:
                        await bus.publish("failure-ledger")
        except Exception:  # noqa: BLE001 — one bad tick must not kill the ONE poller
            # Red-review F3: an unguarded transient ('database is locked')
            # killed the sole poll task silently and froze the dashboard
            # forever. Mirror of reconciler_loop's per-tick containment.
            _log.exception("ui poll tick failed — continuing")
        ticks += 1
        await _sleep(poll_sec)


def configure_feed(app, *, bus: EventBus, engine, sleep=None,
                   poll_sec: float = _POLL_SEC) -> None:
    """Compose the feed route onto ``app`` (the register_* seam, mirroring
    register_ui): stash bus/engine/sleep on app.state, then include the loom/ui
    router. Production mounting into create_app lands with the render/routes
    slice that registers the bus views."""
    app.state.ui_bus = bus
    app.state.ui_engine = engine
    app.state.ui_feed_sleep = sleep
    app.state.ui_feed_poll_sec = poll_sec
    ledger_path = _events_path()
    archive_path = _archive_path()
    ledger_cache: dict = {"entries": [], "malformed": 0}

    def _refresh_ledger() -> None:
        entries, malformed = read_failure_ledger(ledger_path, archive_path)
        ledger_cache["entries"] = classify_failure_rows(entries, read_run_statuses(engine))
        ledger_cache["malformed"] = malformed

    bus.register_view(
        "failure-ledger",
        lambda: _render.render_failure_ledger(
            ledger_cache["entries"], malformed=ledger_cache["malformed"]),
    )
    app.state.ui_ledger_lines = lambda: _ledger_line_count(ledger_path)
    app.state.ui_refresh_ledger = _refresh_ledger
    app.include_router(router)


@router.get("/ui/feed")
async def feed(request: Request):
    """One long-lived SSE stream per page (§4.2). Session-gated like the pages
    it feeds (red-review F1). Reads its bus/engine/sleep from app.state (set by
    configure_feed). poll=False: the shared app-level poll task is the sole DB
    poll (F4) — this generator only snapshots and drains its own queue."""
    from fastapi.responses import RedirectResponse

    from loom.server.sessions import SESSION_COOKIE, resolve_session

    state = request.app.state
    if resolve_session(state.ui_engine, request.cookies.get(SESSION_COOKIE)) is None:
        return RedirectResponse("/auth/github", status_code=303)
    return DatastarResponse(
        feed_events(
            state.ui_bus,
            read_statuses=lambda: read_run_statuses(state.ui_engine),
            sleep=state.ui_feed_sleep,
            poll_sec=state.ui_feed_poll_sec,
        )
    )


@router.get("/ui/failures")
def failures(request: Request):
    """GET /ui/failures — the failure-ledger page (DASHBOARD-SPEC B12 slice 3).
    Session-gated identically to /ui/ and /ui/feed (F1): anonymous -> 303. Reads
    the ledger and the gc events archive beside it tolerantly at request time; read-only, never writes the file."""
    from fastapi.responses import HTMLResponse, RedirectResponse

    from loom.server.sessions import SESSION_COOKIE, resolve_session

    state = request.app.state
    if resolve_session(state.ui_engine, request.cookies.get(SESSION_COOKIE)) is None:
        return RedirectResponse("/auth/github", status_code=303)
    entries, malformed = read_failure_ledger(_events_path(), _archive_path())
    classified = classify_failure_rows(entries, read_run_statuses(state.ui_engine))
    return HTMLResponse(_render.render(
        "pages/failures.html",
        {"failure_ledger": _render.render_failure_ledger(classified, malformed=malformed)},
    ))
