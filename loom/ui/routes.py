"""loom.ui.routes — server-rendered dashboard pages + composition seam
(DASHBOARD-SPEC §2).

GET /ui/ is the home triage page: it answers "what needs me?" in one glance —
the render.render_needs_me block (awaiting_approval + paused surfaced first,
each row carrying the run's need text) above one server-rendered run card per
run. ``configure_ui`` is the single mount seam (mirrors configure_feed): it
registers the ``needs-me`` live-region renderer on the bus, wires the feed via
configure_feed, includes the page router, and mounts the vendored static
assets. The home page reads ALL runs (single-operator dashboard, §2.1) — not
tenancy-scoped, matching feed.read_run_statuses. Read-only: no DB writes, no
Plane, no ledger.
"""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from sqlmodel import Session as DBSession
from sqlmodel import select

from loom.server.sessions import SESSION_COOKIE, resolve_session
from loom.storage import Run, RunStatus
from loom.ui import dag_panel as _dag
from loom.ui import gate_panel as _gate
from loom.ui import programs_router as _programs
from loom.ui import render as _render
from loom.ui import settings as _settings
from loom.ui.bus import EventBus
from loom.ui.catalog_panel import CoverageStatus, load_catalog_entries
from loom.ui.feed import configure_feed

_STATIC_DIR = Path(__file__).parent / "static"
_LOGIN = "/auth/github"

#: Repo-root catalog.yaml (loom/ui/routes.py -> parents[2] == repo root). The
#: coverage page reads THIS file through the shipped model; tests override it
#: with the fixture catalog via the module seam below.
_CATALOG_PATH = Path(__file__).resolve().parents[2] / "catalog.yaml"

#: CoverageStatus -> existing --pus-* token (loom/ui/static/tokens.css). Exact
#: enum-key lookup, no new color literal; DECLARED_UNPROBED is the dim/neutral
#: token so an unprobed tile is NEVER the healthy green (honesty invariant, view).
_STATUS_HUE: dict[CoverageStatus, str] = {
    CoverageStatus.HEALTHY: "var(--pus-success)",
    CoverageStatus.WARN: "var(--pus-warn)",
    CoverageStatus.UNHEALTHY: "var(--pus-danger)",
    CoverageStatus.DECLARED_UNPROBED: "var(--pus-text-dim)",
}

router = APIRouter()


def _catalog_probe():
    """Doctor-probe seam for the coverage page. Default: NO live doctor/catalogd
    invocation (out of scope) — probe() -> None, so every entry resolves to the
    distinct DECLARED_UNPROBED. Tests (and a future wiring slice) override this
    module seam with a fixture returning captured doctor text."""
    return


def _user(request: Request):
    """Session gate shared with the sibling /runs pages (red-review F1: the
    dashboard exposes every run's need text — it is NEVER anonymous)."""
    return resolve_session(
        request.app.state.ui_engine, request.cookies.get(SESSION_COOKIE))


def read_run_rows(engine) -> list[dict]:
    """All runs as plain triage rows (run_id, status.value, need) — read-only,
    newest first. Single-operator dashboard (§2.1): no user filter."""
    with DBSession(engine) as db:
        rows = db.exec(select(Run).order_by(Run.updated_ts.desc())).all()
    return [{"run_id": r.run_id, "status": r.status.value, "need": r.need} for r in rows]


def render_home(rows) -> str:
    """Compose the home page: the #needs-me triage block above one run card per
    run. Both use the SAME render.py partial helpers the bus registers, so a
    live feed patch and the initial server render agree byte-for-byte."""
    return _render.render(
        "pages/home.html",
        {
            "needs_me": _render.render_needs_me(rows),
            "runs_list": _render.render_runs_list(rows),
        },
    )


@router.get("/ui/", response_class=HTMLResponse)
def home(request: Request):
    """GET /ui/ — the 'what needs me?' home triage page (§2/§3). Session-gated
    like every sibling page (F1)."""
    if _user(request) is None:
        return RedirectResponse(_LOGIN, status_code=303)
    rows = read_run_rows(request.app.state.ui_engine)
    return HTMLResponse(render_home(rows))


def render_catalog(entries) -> str:
    """Compose the /ui/catalog coverage page: one tile per TileEntry the shipped
    coverage model returns, in the order given (every section, nothing dropped).
    Each tile carries its section, a status class (status-<value>) and the
    status's --pus-* hue token — no status color literal lives here."""
    tiles = [
        {
            "section": e.section,
            "name": e.name,
            "detail": e.detail,
            "status": e.status.value,
            "hue": _STATUS_HUE[e.status],
        }
        for e in entries
    ]
    return _render.render("pages/catalog.html", {"tiles": tiles})


def read_catalog_tiles():
    """Read the repo catalog through the shipped coverage model (read-only: no DB,
    no network) with the module probe seam — DECLARED_UNPROBED by default."""
    return load_catalog_entries(_CATALOG_PATH, probe=_catalog_probe)


@router.get("/ui/catalog", response_class=HTMLResponse)
def catalog(request: Request):
    """GET /ui/catalog — the whole-catalog coverage surface (ECOSYSTEM §5.4).
    Session-gated identically to /ui/ (F1): anonymous -> 303 login. Renders
    whatever the model returns per request; no live probe/refresh."""
    if _user(request) is None:
        return RedirectResponse(_LOGIN, status_code=303)
    return HTMLResponse(render_catalog(read_catalog_tiles()))


def configure_ui(app, *, bus: EventBus, engine, sleep=None, poll_sec: float = 1.0) -> None:
    """Single dashboard mount seam. Registers the live-region renderers on the
    bus (§2.1), wires the feed via configure_feed, includes the page router,
    and mounts the vendored static assets at /ui/static.

    Renderers read a ROW CACHE, never the DB (red-review F5: EventBus calls
    render() synchronously on the event loop — a DB read there stalls every
    connection). The cache is refreshed off-loop by the shared poll task
    through ``app.state.ui_read_statuses``, which also registers a run-card
    view for every newly-seen run so ``publish("run-<id>")`` has a live target
    (red-review F4: unregistered ids are no-ops — cards never updated). The
    shared DB-poll task itself (feed.poll_run_statuses) is started by the app
    lifespan, not here."""
    cache: dict[str, dict] = {}
    gate_cache: dict[str, dict] = {}  # B12 slice 4: run_id -> gate evidence dict

    def _run_view(run_id: str):
        return lambda: _render.render_run_card(cache[run_id])

    def _gate_view(run_id: str):
        return lambda: _gate.render_gate_panel(
            gate_cache.get(run_id, {"run_id": run_id, "plans": []}))

    def _read_statuses() -> dict[str, str]:
        # Runs in the poller's worker thread (asyncio.to_thread): the ONLY DB
        # read in the live path. Refreshes the cache and registers views for
        # new runs before their first publish.
        rows = read_run_rows(engine)
        for row in rows:
            if row["run_id"] not in cache:
                bus.register_view(f"run-{row['run_id']}", _run_view(row["run_id"]))
                bus.register_view(f"gate-{row['run_id']}", _gate_view(row["run_id"]))
            cache[row["run_id"]] = row
            # B12 slice 4: refresh the approval-gate evidence OFF-loop (here, in
            # the poll worker thread) so the registered gate view renders from a
            # cache, never the checkpoint DB, on the event loop (F5). A run not
            # in awaiting_approval collapses to an empty (retracted) panel.
            if row["status"] == RunStatus.awaiting_approval.value:
                gate_cache[row["run_id"]] = _gate.read_gate_evidence(row["run_id"])
            else:
                gate_cache[row["run_id"]] = {"run_id": row["run_id"], "plans": []}
        # B49d: refresh the program-node snapshot OFF-loop (here, in the poll
        # worker thread) — the /ui/dag read source is populated only via this
        # shared seam, never at request time and never from Plane.
        _dag.refresh_program_nodes(engine)
        return {row["run_id"]: row["status"] for row in rows}

    bus.register_view("needs-me", lambda: _render.render_needs_me(list(cache.values())))
    bus.register_view(
        "runs-list", lambda: _render.render_runs_list(list(cache.values())))
    app.state.ui_read_statuses = _read_statuses
    configure_feed(app, bus=bus, engine=engine, sleep=sleep, poll_sec=poll_sec)
    app.include_router(router)
    app.include_router(_gate.router)
    app.include_router(_dag.router)
    app.include_router(_programs.router)
    app.include_router(_settings.router)
    app.mount("/ui/static", StaticFiles(directory=str(_STATIC_DIR)), name="ui-static")
