"""Credential preflight (b10) — presence-only probe before a run spends tokens.

Hermetic: the vault seam (loom.auth.vault.get_secret) is faked, config is driven
via monkeypatch + reset_config, no network, no real credentials, no sleeps.

SIMULATION E14 (ENVIRONMENT-class provisioning gap — a missing tool/credential is
never blamed on the work; here caught at admission with an actionable remedy, the
fail-fast analog of E14's repair->Blocked) and E8 (user's token lacks push).
"""
from __future__ import annotations

import hashlib

import httpx
import pytest
from sqlmodel import Session as DBSession
from sqlmodel import select

from loom.config import reset_config
from loom.core.preflight import (
    PLANE_TOKEN_HINT,
    SHIP_TOKEN_HINT,
    SHIP_TOKEN_SECRET_NAME,
    MissingCredential,
    PreflightResult,
    check_run_credentials,
)

pytestmark = pytest.mark.unit


class _RecordingVault:
    """Fake for loom.auth.vault.get_secret — returns a canned value and records
    every read so a test can assert a local path reads the vault ZERO times."""

    def __init__(self, value):
        self.value = value
        self.reads: list[tuple[str, str]] = []

    def __call__(self, engine, user_id, name, *, secret_key=None):
        self.reads.append((user_id, name))
        return self.value


@pytest.fixture(autouse=True)
def _clean_config(monkeypatch):
    for var in ("SHIP_APPROVAL", "PLANE_WORKSPACE_SLUG", "PLANE_API_TOKEN",
                "LOOM_SECRET_KEY"):
        monkeypatch.delenv(var, raising=False)
    reset_config()
    yield
    reset_config()


@pytest.mark.usefixtures("plane_board")
def test_local_path_ok_no_vault_read():
    """Matrix E14 (admission analog): a local-path repo pushes with no creds
    (ship.py push()), so preflight reads the vault ZERO times and is ok."""
    vault = _RecordingVault(None)
    result = check_run_credentials(object(), "u", "/tmp/repo", get_secret=vault)
    assert result.ok is True
    assert result.missing == []
    assert vault.reads == []


@pytest.mark.usefixtures("plane_board")
def test_https_missing_token_absent_entry():
    """Matrix E8: https repo + absent vault entry (get_secret -> None) -> the ship
    token is missing, named, with its remediation hint."""
    vault = _RecordingVault(None)
    result = check_run_credentials(object(), "u", "https://github.com/o/r",
                                   get_secret=vault)
    assert result.ok is False
    assert [m.name for m in result.missing] == [SHIP_TOKEN_SECRET_NAME]
    assert result.missing[0].hint == SHIP_TOKEN_HINT
    assert vault.reads == [("u", SHIP_TOKEN_SECRET_NAME)]


@pytest.mark.usefixtures("plane_board")
def test_https_empty_token_treated_missing():
    """Matrix E8 degenerate: a vault entry PRESENT but empty ('') is treated as
    absent (never raises) -> ship token missing."""
    vault = _RecordingVault("")
    result = check_run_credentials(object(), "u", "https://github.com/o/r",
                                   get_secret=vault)
    assert result.ok is False
    assert [m.name for m in result.missing] == [SHIP_TOKEN_SECRET_NAME]


@pytest.mark.usefixtures("plane_board")
def test_https_blank_placeholder_treated_missing():
    """#111 dotenv lesson: a whitespace/placeholder value is not a real
    credential -> treated as absent."""
    vault = _RecordingVault("   ")
    result = check_run_credentials(object(), "u", "https://github.com/o/r",
                                   get_secret=vault)
    assert result.ok is False


@pytest.mark.usefixtures("plane_board")
def test_https_token_present_ok():
    """https repo + a real stored token -> ok (Plane not configured)."""
    vault = _RecordingVault("gho_realtoken")
    result = check_run_credentials(object(), "u", "https://github.com/o/r",
                                   get_secret=vault)
    assert result.ok is True
    assert result.missing == []


@pytest.mark.usefixtures("plane_board")
def test_empty_repo_url_classified_remote():
    """Degenerate classification: an empty repo_url is NOT a local path, so it is
    treated as remote and the ship token is required (never raises)."""
    vault = _RecordingVault(None)
    result = check_run_credentials(object(), "u", "", get_secret=vault)
    assert result.ok is False
    assert [m.name for m in result.missing] == [SHIP_TOKEN_SECRET_NAME]


@pytest.mark.usefixtures("plane_board")
def test_plane_configured_missing_token(monkeypatch):
    """Plane writes configured (PLANE_WORKSPACE_SLUG set) + empty PLANE_API_TOKEN
    -> plane_api_token missing, named — even for a local-path run."""
    monkeypatch.setenv("PLANE_WORKSPACE_SLUG", "acme")
    monkeypatch.setenv("PLANE_API_TOKEN", "")
    reset_config()
    vault = _RecordingVault(None)
    result = check_run_credentials(object(), "u", "/tmp/repo", get_secret=vault)
    assert result.ok is False
    assert [m.name for m in result.missing] == ["plane_api_token"]
    assert result.missing[0].hint == PLANE_TOKEN_HINT


@pytest.mark.usefixtures("plane_board")
def test_plane_configured_token_present_ok(monkeypatch):
    """Plane configured + PLANE_API_TOKEN set + local path -> ok."""
    monkeypatch.setenv("PLANE_WORKSPACE_SLUG", "acme")
    monkeypatch.setenv("PLANE_API_TOKEN", "plane-secret")
    reset_config()
    vault = _RecordingVault(None)
    result = check_run_credentials(object(), "u", "/tmp/repo", get_secret=vault)
    assert result.ok is True


@pytest.mark.usefixtures("plane_board")
def test_plane_not_configured_skips_plane(monkeypatch):
    """Plane not configured (no PLANE_WORKSPACE_SLUG) -> plane_api_token is never
    checked, even when empty."""
    monkeypatch.setenv("PLANE_API_TOKEN", "")
    reset_config()
    vault = _RecordingVault("gho_token")
    result = check_run_credentials(object(), "u", "https://github.com/o/r",
                                   get_secret=vault)
    assert result.ok is True


@pytest.mark.usefixtures("plane_board")
def test_both_missing_lists_both(monkeypatch):
    """https repo with no token AND Plane configured with no token -> BOTH
    credentials reported (a run inevitably failing for two reasons)."""
    monkeypatch.setenv("PLANE_WORKSPACE_SLUG", "acme")
    reset_config()
    vault = _RecordingVault(None)
    result = check_run_credentials(object(), "u", "https://github.com/o/r",
                                   get_secret=vault)
    assert result.ok is False
    assert {m.name for m in result.missing} == {SHIP_TOKEN_SECRET_NAME, "plane_api_token"}


@pytest.mark.usefixtures("plane_board")
def test_result_is_typed():
    """The result is a typed PreflightResult with typed MissingCredential entries
    (pydantic) — hints serialize cleanly for the 422 body."""
    vault = _RecordingVault(None)
    result = check_run_credentials(object(), "u", "https://github.com/o/r",
                                   get_secret=vault)
    assert isinstance(result, PreflightResult)
    assert isinstance(result.missing[0], MissingCredential)
    assert result.missing[0].model_dump() == {
        "name": SHIP_TOKEN_SECRET_NAME, "hint": SHIP_TOKEN_HINT,
    }


@pytest.mark.usefixtures("plane_board")
def test_post_api_runs_returns_422_with_hints(monkeypatch, tmp_path):
    """Matrix E8 at the HTTP layer: POST /api/runs for an https repo whose user
    has NO stored push token returns 422 with the remediation hints, BEFORE any
    run row or agent spawn (zero tokens). Uses the REAL vault seam — no stored
    secret means get_secret returns None without decrypting."""
    import asyncio

    from loom.server.app import create_app
    from loom.server.sessions import SESSION_COOKIE
    from loom.storage import AuthSession, Run, User, init_db, make_engine
    from tests.fakes.oauth import FakeOAuthProvider

    monkeypatch.setenv("LOOM_SECRET_KEY", "0" * 64)
    reset_config()

    engine = make_engine(f"sqlite:///{tmp_path}/p.db")
    init_db(engine)
    token = "tok-alice"
    with DBSession(engine) as db:
        user = User(provider="fake", provider_user_id="1", login="alice",
                    created_ts=0.0)
        db.add(user)
        db.commit()
        db.refresh(user)
        db.add(AuthSession(token_hash=hashlib.sha256(token.encode()).hexdigest(),
                           user_id=user.id, expires_ts=1e12))
        db.commit()

    class _StubRunner:
        def submit(self, *a, **k):  # must never run when preflight fails
            raise AssertionError("runner.submit ran despite a failed preflight")

    app = create_app(provider=FakeOAuthProvider(), engine=engine,
                     secret_key="0" * 64, runner=_StubRunner(), now=lambda: 0.0)

    async def _post() -> httpx.Response:
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://t",
                                     cookies={SESSION_COOKIE: token}) as c:
            return await c.post(
                "/api/runs",
                json={"repo_url": "https://github.com/o/r", "need": "x"},
            )

    resp = asyncio.run(_post())
    assert resp.status_code == 422
    body = resp.json()
    names = [m["name"] for m in body["missing"]]
    assert SHIP_TOKEN_SECRET_NAME in names
    assert any(m["hint"] == SHIP_TOKEN_HINT for m in body["missing"])
    with DBSession(engine) as db:  # zero tokens burned: no run row created
        assert db.exec(select(Run)).all() == []
