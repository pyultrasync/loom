"""Auth flow against THE fake provider. Matrix: S1-1 (login), E12 (expiry),
plus state-mismatch and exchange-failure hardening."""

import pytest
from fastapi.testclient import TestClient

from loom.auth.provider import UserInfo
from loom.auth.vault import get_secret
from loom.server.app import create_app
from loom.server.sessions import (
    SESSION_COOKIE,
    purge_expired_sessions,
    resolve_session,
    revoke_user_sessions,
)
from loom.storage import make_engine
from tests.fakes.oauth import FakeOAuthProvider

pytestmark = pytest.mark.unit

KEY = "test-secret-key-of-sufficient-entropy-length-0123456789"


class Clock:
    def __init__(self):
        self.t = 1_000_000.0

    def __call__(self):
        return self.t


@pytest.fixture
def rig(tmp_path):
    """Flow tests run with cookie_secure=False: TestClient speaks plain http
    (http://testserver), and a Secure cookie is correctly NOT sent back over
    it — which is the point of the flag. The Secure default is asserted
    separately, from the raw response header."""
    provider = FakeOAuthProvider()
    engine = make_engine(f"sqlite:///{tmp_path}/t.db")
    clock = Clock()
    app = create_app(provider=provider, engine=engine, secret_key=KEY,
                     session_ttl_hours=1, cookie_secure=False, now=clock)
    return TestClient(app, follow_redirects=False), provider, engine, clock


def _login(client):
    start = client.get("/auth/github")
    assert start.status_code == 307
    state = start.headers["location"].split("state=")[1]
    return client.get(f"/auth/callback?code=abc123&state={state}")


def test_healthz(rig):
    client, *_ = rig
    assert client.get("/healthz").json() == {"status": "ok"}


def test_full_login_flow_sets_session_and_vaults_token(rig):
    client, provider, engine, _ = rig
    cb = _login(client)
    assert cb.status_code == 303
    assert provider.exchanged_codes == ["abc123"]
    me = client.get("/api/me")
    assert me.status_code == 200
    assert me.json()["login"] == "testuser"
    # the provider token landed in the vault, encrypted, for the created user
    assert get_secret(engine, me.json()["id"], "oauth_access_token", secret_key=KEY) == "gho_faketoken"


def test_login_is_idempotent_per_provider_user(rig):
    client, _, _, _ = rig
    id1 = (_login(client), client.get("/api/me").json()["id"])[1]
    client.cookies.clear()
    id2 = (_login(client), client.get("/api/me").json()["id"])[1]
    assert id1 == id2  # same GitHub identity → same loom user, no duplicates


def test_state_mismatch_rejected(rig):
    client, provider, _, _ = rig
    client.get("/auth/github")  # sets the state cookie
    r = client.get("/auth/callback?code=abc&state=forged")
    assert r.status_code == 400
    assert provider.exchanged_codes == []  # exchange never attempted


def test_callback_without_start_rejected(rig):
    client, _, _, _ = rig
    assert client.get("/auth/callback?code=a&state=s").status_code == 400


def test_exchange_failure_maps_to_403(rig):
    client, provider, _, _ = rig
    provider.fail_exchange = True
    start = client.get("/auth/github")
    state = start.headers["location"].split("state=")[1]
    assert client.get(f"/auth/callback?code=x&state={state}").status_code == 403


def test_expired_session_is_unauthenticated(rig):
    client, _, _, clock = rig
    _login(client)
    assert client.get("/api/me").status_code == 200
    clock.t += 3601  # ttl is 1 hour
    assert client.get("/api/me").status_code == 401


def test_auth_cookies_carry_hardening_flags_by_default(tmp_path):
    """Red-review #1b: HttpOnly + SameSite + Secure on BOTH auth cookies with
    the DEFAULT config, asserted from raw headers so flags can't regress."""
    engine = make_engine(f"sqlite:///{tmp_path}/s.db")
    app = create_app(provider=FakeOAuthProvider(), engine=engine, secret_key=KEY)  # secure default
    c = TestClient(app, follow_redirects=False)
    start = c.get("/auth/github")
    state_cookie = start.headers["set-cookie"]
    for flag in ("HttpOnly", "Secure"):
        assert flag in state_cookie
    assert "samesite=lax" in state_cookie.lower()
    # drive the callback by replaying the state cookie by hand (a Secure
    # cookie is not auto-sent over the client's plain-http transport)
    state = start.headers["location"].split("state=")[1]
    cb = c.get(f"/auth/callback?code=c&state={state}",
               headers={"Cookie": f"loom_oauth_state={state}"})
    session_cookie = cb.headers["set-cookie"]
    for flag in ("HttpOnly", "Secure"):
        assert flag in session_cookie
    assert "samesite=lax" in session_cookie.lower()


def test_cookie_secure_can_be_disabled_for_localhost_dev(tmp_path):
    app = create_app(provider=FakeOAuthProvider(), engine=make_engine(f"sqlite:///{tmp_path}/d.db"),
                     secret_key=KEY, cookie_secure=False)
    c = TestClient(app, follow_redirects=False)
    assert "Secure" not in c.get("/auth/github").headers["set-cookie"]


def test_garbage_session_cookie_is_unauthenticated(rig):
    client, _, _, _ = rig
    client.cookies.set(SESSION_COOKIE, "not-a-real-token")
    assert client.get("/api/me").status_code == 401


def test_same_numeric_id_on_another_provider_is_a_different_account(tmp_path):
    """Red-review #1 (account takeover): identity is (provider,
    provider_user_id). Provider B's user 424242 must NEVER resolve to
    provider A's user 424242."""
    engine = make_engine(f"sqlite:///{tmp_path}/x.db")

    def login_via(provider_name):
        prov = FakeOAuthProvider()
        prov.name = provider_name
        prov.user = UserInfo(provider_user_id="424242", login=f"{provider_name}-user",
                             email=f"{provider_name}@t.test", access_token=f"tok_{provider_name}")
        app = create_app(provider=prov, engine=engine, secret_key=KEY, cookie_secure=False)
        c = TestClient(app, follow_redirects=False)
        start = c.get("/auth/github")
        state = start.headers["location"].split("state=")[1]
        c.get(f"/auth/callback?code=c&state={state}")
        return c.get("/api/me").json()

    github_user = login_via("github")
    other_user = login_via("gitlab")
    assert github_user["id"] != other_user["id"]  # no takeover
    assert github_user["login"] == "github-user"  # victim's row untouched
    # and each keeps its own vaulted push identity
    assert get_secret(engine, github_user["id"], "oauth_access_token", secret_key=KEY) == "tok_github"
    assert get_secret(engine, other_user["id"], "oauth_access_token", secret_key=KEY) == "tok_gitlab"


def test_logout_revokes_the_session(rig):
    """Red-review #5: without revocation a stolen cookie lives the full TTL."""
    client, _, _, _ = rig
    _login(client)
    assert client.get("/api/me").status_code == 200
    assert client.post("/auth/logout").json() == {"revoked": True}
    assert client.get("/api/me").status_code == 401


def test_revoke_all_sessions_of_a_user(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path}/r.db")
    app = create_app(provider=FakeOAuthProvider(), engine=engine, secret_key=KEY,
                     cookie_secure=False)
    tokens = []
    for _ in range(3):  # three concurrent logins
        c = TestClient(app, follow_redirects=False)
        start = c.get("/auth/github")
        state = start.headers["location"].split("state=")[1]
        c.get(f"/auth/callback?code=c&state={state}")
        tokens.append(c.cookies.get(SESSION_COOKIE))
    user_id = TestClient(app).get("/api/me", cookies={SESSION_COOKIE: tokens[0]}).json()["id"]
    assert revoke_user_sessions(engine, user_id) == 3
    for tok in tokens:
        assert resolve_session(engine, tok) is None


def test_purge_expired_sessions(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path}/p.db")
    clock = Clock()
    app = create_app(provider=FakeOAuthProvider(), engine=engine, secret_key=KEY,
                     session_ttl_hours=1, cookie_secure=False, now=clock)
    c = TestClient(app, follow_redirects=False)
    start = c.get("/auth/github")
    state = start.headers["location"].split("state=")[1]
    c.get(f"/auth/callback?code=c&state={state}")
    clock.t += 3601
    assert purge_expired_sessions(engine, now=clock) == 1
    assert purge_expired_sessions(engine, now=clock) == 0
