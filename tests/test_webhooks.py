from __future__ import annotations

import hashlib
import hmac
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session as DBSession

from loom.config import config, reset_config
from loom.plane.mapping import APPROVAL_STATE
from loom.server.app import create_app
from loom.storage import Run, RunStatus, make_engine
from tests.fakes.oauth import FakeOAuthProvider

pytestmark = pytest.mark.unit

_ISSUE_ID = "696f5c7f-a75d-4f31-9ab7-8c0e7925bbe7"


def _sign(secret: str, raw: bytes) -> str:
    return hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()


class _FakeRunner:
    def __init__(self) -> None:
        self._runs: dict = {}
        self.reap_call_count = 0
        self.submit_call_count = 0

    def reap(self) -> None:
        self.reap_call_count += 1

    def submit(self, user_id: str, run_id: str, body: object) -> None:
        self.submit_call_count += 1


@pytest.fixture
def webhook_client(monkeypatch, tmp_path):
    monkeypatch.setenv("PLANE_WEBHOOK_SECRET", "test-secret-32-bytes-xxxxxxxxxx")
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "checkpoints.sqlite"))
    reset_config()

    engine = make_engine(f"sqlite:///{tmp_path}/webhooks.db")
    provider = FakeOAuthProvider()
    fake_runner = _FakeRunner()

    app = create_app(
        provider=provider,
        engine=engine,
        secret_key="a" * 32,
        runner=fake_runner,
        cookie_secure=False,
    )

    yield TestClient(app), engine, fake_runner, config().plane_webhook_secret

    reset_config()


def _approval_body(issue_id: str) -> bytes:
    with Path("tests/fakes/recorded/webhook_issue_updated.json").open() as f:
        fixture = json.load(f)
    body = json.loads(fixture["raw_body"])
    body["data"]["state"]["name"] = APPROVAL_STATE
    body["data"]["id"] = issue_id
    return json.dumps(body).encode()


def _seed_run(engine, issue_id: str) -> str:
    run = Run(
        user_id="user-001",
        status=RunStatus.awaiting_approval,
        pending_gate={"issue_id": issue_id},
    )
    run_id = run.run_id  # default_factory sets this at creation; capture before commit expires it
    with DBSession(engine) as db:
        db.add(run)
        db.commit()
    return run_id


@pytest.mark.usefixtures("plane_board")
def test_duplicate_delivery_no_op(webhook_client):
    """§9 E5: same X-Plane-Delivery → first resumes, second is a 200 duplicate no-op."""
    client, engine, runner, secret = webhook_client
    _seed_run(engine, _ISSUE_ID)
    raw = _approval_body(_ISSUE_ID)
    sig = _sign(secret, raw)
    headers = {"X-Plane-Signature": sig, "X-Plane-Delivery": "delivery-e5-001"}

    r1 = client.post("/webhooks/plane", content=raw, headers=headers)
    assert r1.status_code == 200
    assert r1.json()["status"] == "resumed"

    r2 = client.post("/webhooks/plane", content=raw, headers=headers)
    assert r2.status_code == 200
    assert r2.json()["status"] == "duplicate"

    assert runner.submit_call_count == 1


def test_unknown_issue_200(webhook_client):
    """§9 E6: Approved event for an issue_id that matches no claimable run → 200 unknown."""
    client, _engine, runner, secret = webhook_client
    raw = _approval_body("no-such-issue-id-0000")
    sig = _sign(secret, raw)
    headers = {"X-Plane-Signature": sig, "X-Plane-Delivery": "delivery-e6-001"}

    r = client.post("/webhooks/plane", content=raw, headers=headers)
    assert r.status_code == 200
    assert r.json()["status"] == "unknown"
    assert runner.submit_call_count == 0


@pytest.mark.usefixtures("plane_board")
def test_race_single_resume(webhook_client):
    """§9 C4: two deliveries with different ids → CAS ensures exactly one runner.submit."""
    client, engine, runner, secret = webhook_client
    run_id = _seed_run(engine, _ISSUE_ID)
    raw = _approval_body(_ISSUE_ID)
    sig = _sign(secret, raw)

    client.post(
        "/webhooks/plane",
        content=raw,
        headers={"X-Plane-Signature": sig, "X-Plane-Delivery": "delivery-c4-001"},
    )
    client.post(
        "/webhooks/plane",
        content=raw,
        headers={"X-Plane-Signature": sig, "X-Plane-Delivery": "delivery-c4-002"},
    )

    assert runner.submit_call_count == 1

    with DBSession(engine) as db:
        refreshed = db.get(Run, run_id)
    assert refreshed.status == RunStatus.resuming


def test_bad_signature_401(webhook_client):
    """§9 HMAC reject: wrong sig and absent sig both return 401; no state change."""
    client, engine, runner, _secret = webhook_client
    run_id = _seed_run(engine, _ISSUE_ID)
    raw = _approval_body(_ISSUE_ID)

    r_wrong = client.post("/webhooks/plane", content=raw, headers={"X-Plane-Signature": "deadbeef"})
    assert r_wrong.status_code == 401

    r_absent = client.post("/webhooks/plane", content=raw)
    assert r_absent.status_code == 401

    assert runner.submit_call_count == 0
    with DBSession(engine) as db:
        run = db.get(Run, run_id)
    assert run.status == RunStatus.awaiting_approval


def test_malformed_and_ping_200(webhook_client):
    """§9 malformed+ping: registration ping and invalid JSON → 200, no 500."""
    client, _engine, runner, secret = webhook_client

    with Path("tests/fakes/recorded/webhook_registration_ping.json").open() as f:
        fixture = json.load(f)
    ping_raw = fixture["raw_body"].encode()
    r_ping = client.post(
        "/webhooks/plane",
        content=ping_raw,
        headers={"X-Plane-Signature": _sign(secret, ping_raw)},
    )
    assert r_ping.status_code == 200
    assert r_ping.json()["status"] in ("ignored", "ok")

    bad_raw = b"{not json"
    r_bad = client.post(
        "/webhooks/plane",
        content=bad_raw,
        headers={"X-Plane-Signature": _sign(secret, bad_raw)},
    )
    assert r_bad.status_code == 200
    assert r_bad.json()["status"] in ("ignored", "ok")

    assert runner.submit_call_count == 0


def test_bookkeeping_ok(webhook_client):
    """§9 bookkeeping: unmodified issue_updated (state 'In Progress') → 200 ok, no resume."""
    client, _engine, runner, secret = webhook_client

    with Path("tests/fakes/recorded/webhook_issue_updated.json").open() as f:
        fixture = json.load(f)
    raw = fixture["raw_body"].encode()
    sig = _sign(secret, raw)
    r = client.post(
        "/webhooks/plane",
        content=raw,
        headers={"X-Plane-Signature": sig, "X-Plane-Delivery": "delivery-book-001"},
    )
    assert r.status_code == 200
    assert r.json()["status"] == "ok"
    assert runner.submit_call_count == 0


def test_unset_secret_route_absent(monkeypatch, tmp_path):
    """§9 RR15: empty PLANE_WEBHOOK_SECRET → /webhooks/plane not registered (404/405)."""
    monkeypatch.setenv("PLANE_WEBHOOK_SECRET", "")
    reset_config()
    try:
        engine = make_engine(f"sqlite:///{tmp_path}/absent.db")
        app = create_app(
            provider=FakeOAuthProvider(),
            engine=engine,
            secret_key="a" * 32,
            cookie_secure=False,
        )
        client = TestClient(app)
        r = client.post("/webhooks/plane", content=b"ping")
        assert r.status_code in (404, 405)
    finally:
        reset_config()
