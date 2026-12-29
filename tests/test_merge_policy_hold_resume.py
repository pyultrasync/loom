"""deterministic-merge-policy-hold-resume (b) — SIMULATION E13/C4 pause/resume over
the merge-policy ship hold: a run paused with pending_gate kind merge_policy_hold
NEVER resumes from the live Plane mirror (the 2026-09-07 lagging-Approved early-ship
race and the Blocked-landed stuck case). Its SOLE resume signal is the recorded
typed approval flag (pending_gate['approval_recorded']) the webhook writes — the
reconciler then resumes deterministically (RR15 poll fallback intact)."""
from __future__ import annotations

import hashlib
import hmac
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session as DBSession

from loom.config import config, reset_config
from loom.core import reconciler
from loom.core.events import (
    MERGE_POLICY_HOLD_KIND,
    EventLedger,
    event_merge_policy_approval_recorded,
)
from loom.plane.mapping import APPROVAL_STATE
from loom.runner.resume import GRAPH_RESUME_ARGV
from loom.server.app import create_app
from loom.storage import Run, RunStatus, make_engine
from tests.conftest import FakeClock
from tests.fakes.oauth import FakeOAuthProvider
from tests.test_reconciler import (
    FakeSpawn,
    _get_run,
    _insert_run,
    _issue,
    _make_engine,
    _make_plane,
    _make_runner,
)

pytestmark = pytest.mark.unit


@pytest.fixture
def checkpoint_dir(tmp_path: Path, monkeypatch) -> Path:
    """Point graph_checkpoint_path into the tmpdir so the events ledger
    (checkpoint dir / events.jsonl) stays hermetic (test_reconciler.py shape)."""
    state = tmp_path / "state"
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(state / "checkpoints.sqlite"))
    reset_config()
    yield state
    reset_config()


# ── reconciler: recorded-flag-only resume ─────────────────────────────────────


@pytest.mark.usefixtures("plane_board")
@pytest.mark.parametrize("mirror_state", [APPROVAL_STATE, "Blocked"])
def test_hold_does_not_resume_without_recorded_approval(
        tmp_path: Path, checkpoint_dir: Path, mirror_state: str) -> None:
    """SIMULATION E13/C4: a merge_policy_hold run with NO recorded approval stays
    resource_paused across ticks in BOTH mirror states — a lagging Approved mirror
    (the 2026-09-07 early-ship race) and the landed Blocked mirror — proving resume
    is never mirror-inferred for this hold kind."""
    engine = _make_engine(tmp_path, name=f"loom-{mirror_state}.db")
    clock = FakeClock()
    clock.t = 100.0
    plane, project, ids = _make_plane()
    issue = _issue(plane, project, ids, mirror_state)
    _insert_run(
        engine, "h1", RunStatus.resource_paused,
        pending_gate={"kind": MERGE_POLICY_HOLD_KIND},
        pause_state={issue.id: {"return_state": "Approved"}},
    )
    spawn = FakeSpawn()
    runner = _make_runner(spawn, clock)

    def refs_for(rid):
        return [(project.id, issue.id)]

    reconciler.tick(engine, runner, plane, now=clock.monotonic, refs_for=refs_for)
    reconciler.tick(engine, runner, plane, now=clock.monotonic, refs_for=refs_for)

    assert _get_run(engine, "h1").status == RunStatus.resource_paused
    assert spawn.calls == []  # no reap_then_claim — mirror never a resume signal


@pytest.mark.usefixtures("plane_board")
def test_hold_resumes_on_recorded_approval(tmp_path: Path, checkpoint_dir: Path) -> None:
    """SIMULATION E13/C4: the SAME hold with approval_recorded=True resumes on the
    tick — exactly one resume submit (RR15 poll fallback owned by the reconciler)."""
    engine = _make_engine(tmp_path)
    clock = FakeClock()
    clock.t = 100.0
    plane, project, ids = _make_plane()
    issue = _issue(plane, project, ids, APPROVAL_STATE)
    _insert_run(
        engine, "h2", RunStatus.resource_paused,
        pending_gate={"kind": MERGE_POLICY_HOLD_KIND, "approval_recorded": True},
        pause_state={issue.id: {"return_state": "Approved"}},
    )
    spawn = FakeSpawn()
    runner = _make_runner(spawn, clock)

    def refs_for(rid):
        return [(project.id, issue.id)]

    reconciler.tick(engine, runner, plane, now=clock.monotonic, refs_for=refs_for)
    reconciler.tick(engine, runner, plane, now=clock.monotonic, refs_for=refs_for)

    assert _get_run(engine, "h2").status == RunStatus.resuming
    assert spawn.calls == [GRAPH_RESUME_ARGV("h2")]  # exactly ONE resume submit


# ── webhook: records the typed approval flag, then resumes ────────────────────

_ISSUE_ID = "696f5c7f-a75d-4f31-9ab7-8c0e7925bbe7"


def _sign(secret: str, raw: bytes) -> str:
    return hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()


class _FakeRunner:
    def __init__(self) -> None:
        self._runs: dict = {}
        self.submit_call_count = 0

    def reap(self) -> None:
        pass

    def submit(self, user_id: str, run_id: str, body: object) -> None:
        self.submit_call_count += 1


def _approval_body(issue_id: str) -> bytes:
    with Path("tests/fakes/recorded/webhook_issue_updated.json").open() as f:
        fixture = json.load(f)
    body = json.loads(fixture["raw_body"])
    body["data"]["state"]["name"] = APPROVAL_STATE
    body["data"]["id"] = issue_id
    return json.dumps(body).encode()


@pytest.mark.usefixtures("plane_board")
def test_webhook_records_approval_and_resumes(tmp_path, monkeypatch):
    """SIMULATION E13/C4 [RR13]: the explicit Approved webhook on a merge_policy_hold
    run persists pending_gate['approval_recorded']=True (the SOLE typed resume
    signal), appends one merge_policy_approval_recorded event, and resumes the run
    via reap_then_claim (exactly one submit)."""
    monkeypatch.setenv("PLANE_WEBHOOK_SECRET", "test-secret-32-bytes-xxxxxxxxxx")
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "checkpoints.sqlite"))
    reset_config()

    engine = make_engine(f"sqlite:///{tmp_path}/webhooks.db")
    fake_runner = _FakeRunner()
    app = create_app(
        provider=FakeOAuthProvider(),
        engine=engine,
        secret_key="a" * 32,
        runner=fake_runner,
        cookie_secure=False,
    )
    client = TestClient(app)
    run = Run(
        user_id="user-001",
        status=RunStatus.resource_paused,
        pending_gate={"kind": MERGE_POLICY_HOLD_KIND},
        pause_state={_ISSUE_ID: {"return_state": "Approved"}},
    )
    run_id = run.run_id
    with DBSession(engine) as db:
        db.add(run)
        db.commit()

    raw = _approval_body(_ISSUE_ID)
    r = client.post(
        "/webhooks/plane", content=raw,
        headers={"X-Plane-Signature": _sign(config().plane_webhook_secret, raw),
                 "X-Plane-Delivery": "delivery-mp-hold-001"},
    )
    assert r.status_code == 200
    assert r.json()["status"] == "resumed"

    with DBSession(engine) as db:
        refreshed = db.get(Run, run_id)
    assert (refreshed.pending_gate or {}).get("approval_recorded") is True
    assert refreshed.status == RunStatus.resuming
    assert fake_runner.submit_call_count == 1

    events_path = Path(config().graph_checkpoint_path).parent / "events.jsonl"
    kinds = [e["kind"] for e in EventLedger(events_path).read()
             if e.get("run_id") == run_id]
    assert kinds == [event_merge_policy_approval_recorded]

    reset_config()
