"""OAuth sign-in start hops to the registered callback host before the state
cookie is minted. Matrix: S1 step 1 (`/auth/github` login)."""

import pytest
from fastapi.testclient import TestClient

from loom.auth.provider import GitHubProvider
from loom.config import config, reset_config
from loom.server.app import create_app
from loom.storage import make_engine
from tests.fakes.oauth import FakeOAuthProvider

pytestmark = pytest.mark.unit

KEY = "test-secret-key-of-sufficient-entropy-length-0123456789"
CB = "http://localhost:5757/auth/callback"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv("OAUTH_CALLBACK_URL", raising=False)
    reset_config()
    yield
    reset_config()


def _app(tmp_path, provider, url):
    return create_app(
        provider=provider,
        engine=make_engine(f"sqlite:///{tmp_path}/o.db"),
        secret_key=KEY,
        cookie_secure=False,
        oauth_callback_url=url,
    )


def _github_app(tmp_path, monkeypatch):
    # GitHubProvider is used for authorize_url only: a pure string build, no network
    monkeypatch.setenv("OAUTH_CALLBACK_URL", CB)
    reset_config()
    return _app(tmp_path, GitHubProvider("cid", "csecret"), config().oauth_callback_url)


def test_setting_unset_by_default_and_env_overridable(monkeypatch):
    """S1 step 1: OAUTH_CALLBACK_URL defaults blank and is env-overridable."""
    assert config().oauth_callback_url == ""
    monkeypatch.setenv("OAUTH_CALLBACK_URL", CB)
    reset_config()
    assert config().oauth_callback_url == CB


def test_start_on_non_callback_host_hops_to_callback_host(tmp_path, monkeypatch):
    """S1 step 1: a start on 127.0.0.1 hops to the callback host, no state cookie."""
    app = _github_app(tmp_path, monkeypatch)
    r = TestClient(app, base_url="http://127.0.0.1:5757", follow_redirects=False).get("/auth/github")
    assert r.status_code == 307
    location = r.headers["location"]
    assert location == "http://localhost:5757/auth/github"
    assert "github.com" not in location
    assert "loom_oauth_state" not in r.headers.get("set-cookie", "")


def test_start_on_callback_host_proceeds_to_github(tmp_path, monkeypatch):
    """S1 step 1: a start on the callback host goes to GitHub with a matching state cookie."""
    app = _github_app(tmp_path, monkeypatch)
    r = TestClient(app, base_url="http://localhost:5757", follow_redirects=False).get("/auth/github")
    assert r.status_code == 307
    location = r.headers["location"]
    assert location.startswith("https://github.com/login/oauth/authorize?")
    state = location.split("state=")[1].split("&")[0]
    assert state
    assert f"loom_oauth_state={state}" in r.headers["set-cookie"]


def test_port_mismatch_on_same_host_hops(tmp_path, monkeypatch):
    """S1 step 1: same host on a different port still hops, no state cookie."""
    app = _github_app(tmp_path, monkeypatch)
    r = TestClient(app, base_url="http://localhost:8899", follow_redirects=False).get("/auth/github")
    assert r.status_code == 307
    assert r.headers["location"] == "http://localhost:5757/auth/github"
    assert "loom_oauth_state" not in r.headers.get("set-cookie", "")


def test_unset_setting_keeps_todays_start(tmp_path):
    """S1 step 1: blank setting -> no hop; straight to the provider with a state cookie."""
    app = _app(tmp_path, FakeOAuthProvider(), "")
    r = TestClient(app, base_url="http://127.0.0.1:5757", follow_redirects=False).get("/auth/github")
    assert r.status_code == 307
    assert r.headers["location"].startswith("https://fake.oauth.test/authorize?")
    assert "loom_oauth_state=" in r.headers["set-cookie"]


def test_hop_target_ignores_request_input(tmp_path, monkeypatch):
    """S1 step 1: the hop Location comes from the setting only, never the Host header."""
    app = _github_app(tmp_path, monkeypatch)
    client = TestClient(app, base_url="http://127.0.0.1:5757", follow_redirects=False)
    r = client.get("/auth/github", headers={"Host": "evil.example:5757"})
    assert r.status_code == 307
    assert r.headers["location"] == "http://localhost:5757/auth/github"


def test_malformed_setting_refuses_at_boot(tmp_path):
    """S1 step 1: a non-absolute http(s) setting refuses at create_app, never silently ignored."""
    with pytest.raises(ValueError, match="OAUTH_CALLBACK_URL"):
        _app(tmp_path, FakeOAuthProvider(), "localhost:5757/auth/callback")
