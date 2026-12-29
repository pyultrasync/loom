"""loom-server — FastAPI app factory (DESIGN §9, Phase-C surface: auth only).

Everything is injected (provider, engine, clock) so the hermetic tests bind
the fakes; ``app_from_config()`` composes the real thing. OAuth state uses the
double-submit pattern: a random nonce rides both the redirect and an httpOnly
cookie, and the callback requires them to match.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import os
import secrets
import time
from collections.abc import Callable, Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, get_type_hints
from urllib.parse import urlsplit

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlmodel import Session as DBSession
from sqlmodel import select

from loom import board_backend, bool_settings, liveness, switch_decisions, switch_registry
from loom.auth.provider import OAuthProvider
from loom.auth.vault import put_secret, validate_secret_key
from loom.core.events import (
    EventLedger,
    event_bool_settings_unrecognized_report,
    event_bool_switch_record_replaced,
    event_bool_switch_record_write_failed,
    event_bool_switch_states_changed,
    event_run_cancelled,
)
from loom.core.preflight import PreflightError
from loom.core.ship import ShipError
from loom.server.approval import register_run_approval
from loom.server.runs import boot_pass, cancel_run, create_run
from loom.server.sessions import (
	SESSION_COOKIE,
	create_session,
	resolve_session,
	revoke_session,
)
from loom.server.submissions import fail_interrupted_submissions, register_brief_submissions
from loom.server.ui import register_ui
from loom.server.webhooks import register_plane_webhook
from loom.storage import Run, User, init_db
from loom.ui.bus import EventBus
from loom.ui.feed import poll_run_statuses, read_run_statuses
from loom.ui.routes import configure_ui

_STATE_COOKIE = "loom_oauth_state"
_DEFAULT_PORTS = {"http": 80, "https": 443}


def _callback_origin(url: str) -> tuple[str, str, int] | None:
    """(scheme, host, port) of the operator-set OAUTH_CALLBACK_URL; blank -> None (no host hop).
    A set value that is not an absolute http(s) URL refuses at boot (loud ValueError), never a
    silent fallback to the unset behaviour."""
    if not url:
        return None
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    if scheme not in _DEFAULT_PORTS or not parts.hostname:
        raise ValueError(f"OAUTH_CALLBACK_URL must be an absolute http(s) URL, got {url!r}")
    return scheme, parts.hostname.lower(), parts.port or _DEFAULT_PORTS[scheme]


async def _server_beat_loop(
    *,
    interval_sec: float = liveness.BEAT_INTERVAL_SEC,
    sleep: Callable[[float], object] | None = None,
    iterations: int | None = None,
) -> int:
	"""Lifespan server-liveness beat (B32 / SIMULATION R1): stamp the ``server``
	beat every ``interval_sec`` via loom.liveness.write_beat, awaiting an injectable
	async ``sleep`` (defaults asyncio.sleep) so no bare wait is reachable from tests.
	``iterations`` bounds the loop for tests; production leaves it None (unbounded)
	and stops via task cancellation on shutdown. Calls the beat-writer core, never
	reshapes it."""
	_sleep = sleep or asyncio.sleep
	count = 0
	while iterations is None or count < iterations:
		liveness.write_beat("server")
		count += 1
		await _sleep(interval_sec)
	return count


def create_app(
    *,
    provider: OAuthProvider,
    engine,
    secret_key: str,
    session_ttl_hours: int = 720,
    cookie_secure: bool = True,
    now: Callable[[], float] | None = None,
    runner=None,
    reconciler: Callable[[], None] | None = None,
    plane=None,
    home=None,
    ui_bus: EventBus | None = None,
    approval_refs_for: Callable[[str], list[tuple[str, str]]] | None = None,
    oauth_callback_url: str = "",
    plan_seams: Mapping[str, Any] | None = None,
    start_planning: Callable[[Callable[[], None]], None] | None = None,
) -> FastAPI:
    """``cookie_secure`` defaults True (Secure flag on every auth cookie);
    only a plain-http localhost dev run should set COOKIE_SECURE=false.

    ``runner`` is the loom.runner.Runner for admission/boot; ``reconciler`` a
    caller-supplied startup hook (e2c wires the loop); ``plane`` the
    PlaneClientProtocol for cancel's best-effort mirror; ``home`` the
    leases/worktrees root for cancel teardown. ``oauth_callback_url``
    (OAUTH_CALLBACK_URL) names the registered OAuth callback; when set, a sign-in
    start on any other origin hops to the callback origin first. ``plan_seams`` and
    ``start_planning`` are the brief-submission test seams (register_brief_submissions)."""
    now_fn = now or time.time
    validate_secret_key(secret_key)  # fail at boot, not mid-OAuth (#6)
    callback_origin = _callback_origin(oauth_callback_url)  # None == no host hop (default)
    init_db(engine)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        fail_interrupted_submissions(engine, now=now_fn)
        if runner is not None:
            # GRAPH-SPEC §5.4: queued→fresh-submit, running→identity-probe→
            # boot-claim→resume, stale resuming→re-claim
            boot_pass(engine, runner, now=now_fn)
        if reconciler is not None:
            reconciler()  # e2c-supplied startup hook; loop implementation out of scope
        beat_task = asyncio.create_task(_server_beat_loop())
        poll_task = None
        if ui_bus is not None:
            # configure_ui stashed the cache-refreshing reader (F4/F5): it
            # registers run-card views for new runs and keeps renders DB-free.
            reader = getattr(app.state, "ui_read_statuses",
                             lambda: read_run_statuses(engine))
            poll_task = asyncio.create_task(
                poll_run_statuses(
                    ui_bus, read_statuses=reader,
                    ledger_lines=getattr(app.state, "ui_ledger_lines", None),
                    refresh_ledger=getattr(app.state, "ui_refresh_ledger", None),
                )
            )
        try:
            yield
        finally:
            beat_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await beat_task  # stop the server beat: no orphaned task, no write after shutdown
            if poll_task is not None:
                poll_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await poll_task  # F6: join cleanly, no destroyed-task noise

    app = FastAPI(title="loom", docs_url=None, redoc_url=None, lifespan=lifespan)

    @app.get("/healthz")
    def healthz():
        return {"status": "ok"}

    @app.get("/auth/github")
    def auth_start(request: Request):
        if callback_origin is not None:
            scheme = request.url.scheme.lower()
            here = (scheme, (request.url.hostname or "").lower(),
                    request.url.port or _DEFAULT_PORTS.get(scheme, 0))
            if here != callback_origin:
                # host hop: the state cookie must be minted on the host GitHub returns to
                cb_scheme, cb_host, cb_port = callback_origin
                return RedirectResponse(f"{cb_scheme}://{cb_host}:{cb_port}/auth/github",
                                        status_code=307)
        state = secrets.token_urlsafe(16)
        resp = RedirectResponse(provider.authorize_url(state), status_code=307)
        resp.set_cookie(_STATE_COOKIE, state, httponly=True, max_age=600,
                        samesite="lax", secure=cookie_secure)
        return resp

    @app.get("/auth/callback")
    def auth_callback(request: Request, code: str = "", state: str = ""):
        expected = request.cookies.get(_STATE_COOKIE, "")
        if not code or not state or not expected or state != expected:
            return JSONResponse({"error": "oauth state mismatch"}, status_code=400)
        try:
            info = provider.exchange_code(code)
        except PermissionError as e:  # provider refused the exchange
            return JSONResponse({"error": str(e)}, status_code=403)
        except (httpx.HTTPError, KeyError, ValueError) as e:
            # upstream hiccup / unexpected payload — a mapped 502, never a 500 (#7)
            return JSONResponse(
                {"error": f"provider exchange failed: {type(e).__name__}"}, status_code=502
            )
        with DBSession(engine) as db:
            # identity is (provider, provider_user_id) — matching on the id
            # alone lets provider B's user #42 seize provider A's user #42
            user = db.exec(
                select(User).where(
                    User.provider == provider.name,
                    User.provider_user_id == info.provider_user_id,
                )
            ).first()
            if user is None:
                user = User(
                    provider=provider.name, provider_user_id=info.provider_user_id,
                    login=info.login, email=info.email, created_ts=now_fn(),
                )
            else:  # login/email may have changed upstream
                user.login, user.email = info.login, info.email
            db.add(user)
            db.commit()
            db.refresh(user)
        # the user's push identity — vault only, never logged (DESIGN §5)
        put_secret(engine, user.id, "oauth_access_token", info.access_token,
                   secret_key=secret_key, now=now_fn())
        token = create_session(engine, user.id, ttl_hours=session_ttl_hours, now=now_fn)
        resp = RedirectResponse("/", status_code=303)
        resp.set_cookie(SESSION_COOKIE, token, httponly=True, samesite="lax",
                        secure=cookie_secure, max_age=session_ttl_hours * 3600)
        resp.delete_cookie(_STATE_COOKIE)
        return resp

    @app.post("/auth/logout")
    def logout(request: Request):
        """Revocation path (#5) — without this a stolen cookie lives the full TTL."""
        revoked = revoke_session(engine, request.cookies.get(SESSION_COOKIE))
        resp = JSONResponse({"revoked": revoked})
        resp.delete_cookie(SESSION_COOKIE)
        return resp

    @app.get("/api/me")
    def me(request: Request):
        user = resolve_session(engine, request.cookies.get(SESSION_COOKIE), now=now_fn)
        if user is None:
            return JSONResponse({"error": "unauthenticated"}, status_code=401)
        return {"id": user.id, "login": user.login, "email": user.email}

    @app.post("/api/runs")
    async def create_run_ep(request: Request):
        user = resolve_session(engine, request.cookies.get(SESSION_COOKIE), now=now_fn)
        if user is None:
            return JSONResponse({"error": "unauthenticated"}, status_code=401)
        if runner is None:
            return JSONResponse({"error": "runner not configured"}, status_code=503)
        body = await request.json()
        try:
            run_id = create_run(
                engine, runner, user_id=user.id,
                repo_url=body.get("repo_url", ""), need=body.get("need", ""), now=now_fn,
            )
        except PreflightError as e:  # b10: missing ship/Plane credential — fail fast, zero tokens
            return JSONResponse(
                {"error": str(e),
                 "missing": [m.model_dump() for m in e.result.missing]},
                status_code=422,
            )
        except ShipError as e:  # ssh/foreign-host repo_url rejected loudly (§1 [F2])
            return JSONResponse({"error": str(e)}, status_code=400)
        return JSONResponse({"run_id": run_id}, status_code=201)

    @app.post("/api/runs/{run_id}/cancel")
    async def cancel_run_ep(run_id: str, request: Request):
        user = resolve_session(engine, request.cookies.get(SESSION_COOKIE), now=now_fn)
        if user is None:
            return JSONResponse({"error": "unauthenticated"}, status_code=401)
        if runner is None:
            return JSONResponse({"error": "runner not configured"}, status_code=503)
        with DBSession(engine) as db:
            run = db.get(Run, run_id)
        if run is None or run.user_id != user.id:  # never cross a user boundary
            return JSONResponse({"error": "not found"}, status_code=404)
        cancel_run(engine, runner, run_id=run_id, now=now_fn, home=home, plane=plane)
        return JSONResponse({"status": "cancelled"})

    register_plane_webhook(app, engine=engine, runner=runner, now=now_fn)
    register_run_approval(app, engine=engine, runner=runner, board=plane, now=now_fn,
                          refs_for=approval_refs_for, home=home)
    register_brief_submissions(app, engine=engine, board=plane, now=now_fn,
                               plan_seams=plan_seams, start=start_planning)
    register_ui(app, engine=engine, now=now_fn, runner=runner, board=plane)
    if ui_bus is not None:
        configure_ui(app, bus=ui_bus, engine=engine)
    return app


def reconciler_loop(engine, runner, plane, *, interval_sec: float,
                    sleep: Callable[[float], None] | None = None,
                    max_ticks: int | None = None) -> Callable[[], None]:
    """The production reconciler LOOP (GRAPH-SPEC §7 cadence): a daemon thread
    running reconciler.tick every ``interval_sec``. Returned as a zero-arg
    startup hook for create_app's ``reconciler`` param. A tick that raises is
    logged and the loop continues (one bad pass must not kill the resume path).
    ``sleep``/``max_ticks`` are injectable so tests drive bounded, instant loops.
    The state dir (config, events ledger, beat dir) is resolved ONCE when the start
    hook is called and threaded through every pass and event write, so a loop that
    outlives its test never re-resolves to the live ledger."""
    import logging
    import threading

    from loom import liveness
    from loom.config import config
    from loom.core import reconciler as _reconciler
    from loom.core.events import (
        event_reconciler_substrate_repause_skipped,
        event_server_loop_heartbeat,
        event_server_loop_pass_failed,
    )
    from loom.core.gc import run_gc
    from loom.plan import idle_advance as _idle
    from loom.programs import completion_on_idle as _completion

    _sleep = sleep or time.sleep

    def _gc_pass(cfg) -> None:
        # B34: terminal resource GC, invoked by the running reconciler tick (the
        # existing periodic host). Uses the config pinned at loop start.
        run_gc(engine, home=cfg.loom_home, checkpoint_path=cfg.graph_checkpoint_path)

    def _repause_pass(cfg, ledger: EventLedger, skipped: list[bool]) -> None:
        # reconciler-substrate-repause (default ON): reclassify runs misrecorded as
        # failed/work whose failure text carries a pinned substrate-limit marker.
        # Knob OFF -> exactly one typed skip event per loop, never a silent skip.
        if cfg.reconciler_substrate_repause:
            _reconciler.repause_misclassified_substrate_runs(engine)
        elif not skipped:
            skipped.append(True)
            ledger.append(
                kind=event_reconciler_substrate_repause_skipped, run_id="",
                detail={"knob": "RECONCILER_SUBSTRATE_REPAUSE", "value": False})

    _log = logging.getLogger("loom.reconciler")

    def _run_pass(ledger: EventLedger, name: str, fn: Callable[[], object]) -> None:
        # B48 no-silent-seams: isolate each sub-pass so one raising pass never
        # starves the others; a failure emits a typed server_loop_pass_failed
        # (pass name + exception class + reason) AND logs — never a bare swallow.
        try:
            fn()
        except Exception as exc:  # noqa: BLE001 — one bad pass must not kill the loop
            _log.exception("%s pass failed", name)
            ledger.append(
                kind=event_server_loop_pass_failed, run_id="",
                detail={"pass": name, "exc": type(exc).__name__,
                        "reason": str(exc)[:500]})

    def _loop(cfg, ledger: EventLedger, beat_dir: Path) -> None:
        ticks = 0
        skipped: list[bool] = []
        # stale-dispatch-marker-redispatch (DARK): once per process start, never per tick.
        _run_pass(ledger, "completion_redispatch",
                  lambda: _completion.redispatch_stale_attempts(engine, ledger=ledger))
        while max_ticks is None or ticks < max_ticks:
            _run_pass(ledger, "reconciler_tick",
                      lambda: _reconciler.tick(engine, runner, plane))
            _run_pass(ledger, "gc", lambda: _gc_pass(cfg))
            _run_pass(ledger, "repause", lambda: _repause_pass(cfg, ledger, skipped))
            _run_pass(ledger, "idle_advance",
                      lambda: _idle.advance_idle_programs(engine, runner, plane))
            # beat FILE for the shell watchdog (R1)
            liveness.write_beat("reconciler", base_dir=beat_dir)
            ledger.append(
                kind=event_server_loop_heartbeat, run_id="",
                detail={"tick": ticks, "ts": time.time()})  # typed heartbeat per pass
            ticks += 1
            _sleep(interval_sec)

    def _start() -> None:
        # Pin the state dir ONCE, on the caller thread, before the loop thread exists.
        cfg = config()
        ledger = EventLedger(Path(cfg.graph_checkpoint_path).parent / "events.jsonl",
                             now=time.time)
        threading.Thread(target=_loop, args=(cfg, ledger, liveness.LIVENESS_DIR),
                         name="loom-reconciler", daemon=True).start()

    return _start


def _unset_switch_defaults() -> dict[str, bool]:
    """Each bool setting's REAL default with its name unset (the live env is
    only consulted for names that are not in it, so nothing is mutated)."""
    from loom import fleet_drain, integration_run
    from loom.config import Config

    hints = get_type_hints(Config)
    out: dict[str, bool] = {
        f.name.upper(): f.default_factory()  # type: ignore[misc]
        for f in dataclasses.fields(Config)
        if hints[f.name] is bool and f.name.upper() not in os.environ}
    for name, reader in (("LOOM_SELF_DEPLOY", liveness._self_deploy_enabled),
                         ("LOOM_INTEGRATION_PROBES", integration_run._integration_probes_enabled),
                         ("DRAIN_RESTART_EXECUTOR", fleet_drain._drain_restart_enabled)):
        if name not in os.environ:
            out[name] = reader()
    return out


def _read_previous_switch_record(path: Path) -> tuple[dict | None, str | None]:
    """(record, replaced-reason): (None, None) = first start (no file)."""
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, None
    except (OSError, ValueError, RecursionError):  # ValueError covers JSON + Unicode decode errors
        return None, bool_settings.SWITCH_REPLACED_UNREADABLE
    if not bool_settings.valid_switch_record(obj):
        return None, bool_settings.SWITCH_REPLACED_MALFORMED
    return obj, None


def _record_boot_switch_states(cfg, ledger: EventLedger) -> None:
    """BOOT_SWITCH_REPORT (default-on): diff this start's bool-switch states against
    the record left by the previous start with the switch on; at most one typed event,
    then atomically overwrite the record. Off = no read, write, delete or event."""
    if not cfg.boot_switch_report:
        return
    current = bool_settings.switch_states(dict(os.environ), _unset_switch_defaults())
    path = cfg.graph_checkpoint_path.parent / "bool_switch_states.json"
    previous, reason = _read_previous_switch_record(path)
    if reason is not None:
        ledger.append(
            kind=event_bool_switch_record_replaced,
            run_id=bool_settings.BOOL_SETTINGS_REPORT_RUN_ID,
            detail=bool_settings.record_replaced_detail(reason))
    elif previous is not None:
        changed = bool_settings.changed_switches(previous, current)
        if changed:
            ledger.append(
                kind=event_bool_switch_states_changed,
                run_id=bool_settings.BOOL_SETTINGS_REPORT_RUN_ID,
                detail=bool_settings.states_changed_detail(changed))
    tmp = path.with_name(path.name + ".tmp")
    write_error: OSError | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(current, sort_keys=True), encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:  # best-effort write: reported, never raised; an appended event stays
        write_error = exc
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink()
    if write_error is not None:
        ledger.append(
            kind=event_bool_switch_record_write_failed,
            run_id=bool_settings.BOOL_SETTINGS_REPORT_RUN_ID,
            detail={"reason": f"{type(write_error).__name__}: {write_error}",
                    "path": str(path)})


def _surface_switch_decisions(cfg, ledger: EventLedger) -> None:
    """DORMANT_SWITCH_DECISIONS (default-off): surface each dormant or on-never-fired switch
    from the fire report ONCE as a typed keep/fold/remove decision. Off = no report read,
    no state read or write, no event."""
    if not cfg.dormant_switch_decisions:
        return
    state_dir = cfg.graph_checkpoint_path.parent
    report = switch_registry.classify_switch_fires(
        switch_registry.SWITCH_REGISTRY, state_dir / "events.jsonl", now=time.time)
    switch_decisions.surface_switch_decisions(
        ledger, state_dir / switch_decisions.STATE_FILE, report=report,
        switch_on=bool_settings.switch_states(dict(os.environ), _unset_switch_defaults()))


def app_from_config() -> FastAPI:
    """Compose the REAL app from .env — the production composition root
    (uvicorn entrypoint: loom.server.app:app_from_config): Runner with the
    DB-backed quota ledger, Plane client, reconciler loop, boot pass."""
    from loom.auth.provider import GitHubProvider
    from loom.config import config, load_env
    from loom.runner.db_ledger import DBQuotaLedger
    from loom.runner.runner import Runner
    from loom.storage import make_engine

    _in_test = "PYTEST_CURRENT_TEST" in os.environ
    _env_keys_before = set(os.environ.keys()) if _in_test else None
    load_env()  # entrypoint-only .env load (config() itself is env-pure)
    if _in_test and _env_keys_before is not None:
        for _k in set(os.environ.keys()) - _env_keys_before:
            del os.environ[_k]
    cfg = config()
    liveness.record_startup_sha()  # freeze the boot sha for the currency check (best-effort, fail-open)
    engine = make_engine(cfg.database_url)
    _cancel_events = EventLedger(cfg.graph_checkpoint_path.parent / "events.jsonl")
    # boolean-setting-unrecognized-report: one typed boot event, empty report included
    _cancel_events.append(
        kind=event_bool_settings_unrecognized_report,
        run_id=bool_settings.BOOL_SETTINGS_REPORT_RUN_ID,
        detail=bool_settings.report_detail(
            bool_settings.unrecognized_bool_settings(os.environ)),
    )
    _record_boot_switch_states(cfg, _cancel_events)
    _surface_switch_decisions(cfg, _cancel_events)
    runner = Runner(
        cfg=cfg,
        ledger=DBQuotaLedger(engine),
        emit=lambda *, run_id, reason: _cancel_events.append(
            kind=event_run_cancelled, run_id=run_id, detail={"reason": reason}
        ),
    )
    backend = board_backend.resolve_board_backend(  # refuses (raises) before any client is built
        cfg.board_backend, _cancel_events,
        run_id=bool_settings.BOOL_SETTINGS_REPORT_RUN_ID)
    plane = board_backend.build_board(backend, engine)
    return create_app(
        provider=GitHubProvider(cfg.github_client_id, cfg.github_client_secret),
        engine=engine,
        secret_key=cfg.loom_secret_key,
        session_ttl_hours=cfg.session_ttl_hours,
        cookie_secure=cfg.cookie_secure,
        oauth_callback_url=cfg.oauth_callback_url,
        runner=runner,
        reconciler=reconciler_loop(engine, runner, plane,
                                   interval_sec=cfg.reconciler_poll_sec),
        plane=plane,
        home=cfg.loom_home,
        ui_bus=EventBus(),
    )
