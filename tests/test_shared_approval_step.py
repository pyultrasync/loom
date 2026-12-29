"""shared-approval-step — the ONE record-approval-and-resume step (loom.server.approval)
behind the Plane webhook and the owner route: exactly-once
resume via the reap_then_claim CAS, a second approval (incl. Plane echoing loom's own
Approved write) is a typed run_approval_already_applied no-op, and a non-owner is refused
with a typed run_approval_refused."""
from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session as DBSession

from loom.config import config, reset_config
from loom.core.events import (
    MERGE_POLICY_HOLD_KIND,
    EventLedger,
    event_run_approval_already_applied,
    event_run_approval_board_recorded,
    event_run_approval_refused,
)
from loom.local_board import LocalBoard
from loom.plane.mapping import APPROVAL_STATE, GATE_STATES, SEEDED_STATES
from loom.plane.schemas import IssueCreate, ProjectCreate, StateCreate
from loom.server.app import create_app
from loom.server.approval import ApprovalOutcome, approve_wait
from loom.server.sessions import SESSION_COOKIE, create_session
from loom.storage import Run, RunStatus, User, init_db, make_engine
from tests.fakes.oauth import FakeOAuthProvider
from tests.test_reconciler import _issue, _make_plane
from tests.test_webhooks import _approval_body, _FakeRunner, _sign

pytestmark = pytest.mark.unit

@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("PLANE_WEBHOOK_SECRET", "test-secret-32-bytes-xxxxxxxxxx")
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "checkpoints.sqlite"))
    monkeypatch.delenv("BOARD_BACKEND", raising=False)
    reset_config()
    engine = make_engine(f"sqlite:///{tmp_path}/approval.db")
    init_db(engine)
    yield monkeypatch, engine
    reset_config()


def _events(kind: str | None = None) -> list[dict]:
    path = Path(config().graph_checkpoint_path).parent / "events.jsonl"
    if not path.exists():
        return []
    rows = EventLedger(path).read()
    return [r for r in rows if kind is None or r["kind"] == kind]


def _local_board(monkeypatch, engine):
    monkeypatch.setenv("BOARD_BACKEND", "local")
    reset_config()
    board = LocalBoard(engine)
    project = board.create_project(ProjectCreate(name="proj", identifier="LOOM"))
    for name, group in GATE_STATES:
        if name not in SEEDED_STATES:
            board.create_state(project.id, StateCreate(name=name, group=group, color="#888888"))
    ids = {s.name: s.id for s in board.list_states(project.id).results}
    return board, project, ids


def _board(kind: str, monkeypatch, engine):
    if kind == "local":
        return _local_board(monkeypatch, engine)
    return _make_plane()


def _state_name(board, project, issue) -> str:
    names = {s.id: s.name for s in board.list_states(project.id).results}
    return names[board.get_issue(project.id, issue.id).state]


def _seed(engine, status: RunStatus, *, user_id: str = "user-001", **fields) -> str:
    run = Run(user_id=user_id, status=status, **fields)
    run_id = run.run_id
    with DBSession(engine) as db:
        db.add(run)
        db.commit()
    return run_id


def _status(engine, run_id: str) -> RunStatus:
    with DBSession(engine) as db:
        return db.get(Run, run_id).status


def _ship_gate(issue_id: str) -> dict:
    return {"kind": "ship_gate", "issue_id": issue_id, "issue_ids": [issue_id]}


def _owner(engine, login: str = "owner") -> tuple[str, str]:
    user = User(provider_user_id=f"pid-{login}", login=login)
    user_id = user.id
    with DBSession(engine) as db:
        db.add(user)
        db.commit()
    return user_id, create_session(engine, user_id, ttl_hours=1)


def _client(engine, runner, board, project, issue, token: str | None = None) -> TestClient:
    app = create_app(
        provider=FakeOAuthProvider(), engine=engine, secret_key="a" * 32, runner=runner,
        cookie_secure=False, plane=board,
        approval_refs_for=lambda _rid: [(project.id, issue.id)],
    )
    client = TestClient(app)
    if token is not None:
        client.cookies.set(SESSION_COOKIE, token)
    return client


def _deliver(client, issue_id: str, delivery: str):
    raw = _approval_body(issue_id)
    return client.post("/webhooks/plane", content=raw, headers={
        "X-Plane-Signature": _sign(config().plane_webhook_secret, raw),
        "X-Plane-Delivery": delivery})


@pytest.mark.usefixtures("plane_board")
def test_webhook_resumes_ship_gate_plane_mode(env):
    """SIMULATION E5: a signed Approved webhook for a waiting ship gate resumes it once
    through the shared step (webhook behaviour unchanged)."""
    _monkeypatch, engine = env
    board, project, ids = _make_plane()
    issue = _issue(board, project, ids, APPROVAL_STATE)
    run_id = _seed(engine, RunStatus.awaiting_approval, pending_gate=_ship_gate(issue.id))
    runner = _FakeRunner()
    r = _deliver(_client(engine, runner, board, project, issue), issue.id, "d-ship-1")
    assert r.json()["status"] == "resumed"
    assert _status(engine, run_id) == RunStatus.resuming
    assert runner.submit_call_count == 1


def test_shared_step_resumes_merge_hold_local_board(env):
    """SIMULATION E13: on the local board, approve_wait records Approved on the board,
    sets the merge-policy hold's approval_recorded flag, and resumes exactly once."""
    monkeypatch, engine = env
    board, project, ids = _local_board(monkeypatch, engine)
    issue = board.create_issue(project.id, IssueCreate(name="work", state=ids["Blocked"]))
    run_id = _seed(engine, RunStatus.resource_paused,
                   pending_gate={"kind": MERGE_POLICY_HOLD_KIND},
                   pause_state={issue.id: {"return_state": "Approved"}})
    runner = _FakeRunner()
    out = approve_wait(engine, runner, issue.id, now=lambda: 100.0, board=board,
                       board_refs=[(project.id, issue.id)])
    assert out is ApprovalOutcome.CLAIMED
    assert _state_name(board, project, issue) == APPROVAL_STATE
    with DBSession(engine) as db:
        row = db.get(Run, run_id)
    assert row.pending_gate["approval_recorded"] is True
    assert row.status == RunStatus.resuming
    assert runner.submit_call_count == 1


@pytest.mark.usefixtures("plane_board")
def test_second_approval_is_typed_noop(env):
    """SIMULATION C4: a second approval of the same wait never resumes twice — it emits
    exactly one run_approval_already_applied with reason run_in_flight."""
    _monkeypatch, engine = env
    _seed(engine, RunStatus.awaiting_approval, pending_gate=_ship_gate("iss-1"))
    runner = _FakeRunner()
    results = [approve_wait(engine, runner, "iss-1", now=lambda: 100.0) for _ in range(2)]
    assert results == [ApprovalOutcome.CLAIMED, ApprovalOutcome.ALREADY_APPROVED]
    assert runner.submit_call_count == 1
    already = _events(event_run_approval_already_applied)
    assert len(already) == 1
    assert already[0]["detail"]["reason"] == "run_in_flight"


@pytest.mark.usefixtures("plane_board")
@pytest.mark.parametrize("kind", ["plane", "local"])
def test_endpoint_owner_approves(env, kind):
    """SIMULATION E5: the run's owner POSTs approve -> Approved recorded on the configured
    board, the ship gate resumes once, one run_approval_board_recorded event."""
    monkeypatch, engine = env
    board, project, ids = _board(kind, monkeypatch, engine)
    issue = board.create_issue(project.id, IssueCreate(name="work", state=ids["In Review"]))
    user_id, token = _owner(engine)
    run_id = _seed(engine, RunStatus.awaiting_approval, user_id=user_id,
                   pending_gate=_ship_gate(issue.id))
    runner = _FakeRunner()
    r = _client(engine, runner, board, project, issue, token).post(f"/api/runs/{run_id}/approve")
    assert r.status_code == 200
    assert r.json()["status"] == "claimed"
    assert _state_name(board, project, issue) == APPROVAL_STATE
    assert _status(engine, run_id) == RunStatus.resuming
    assert runner.submit_call_count == 1
    assert len(_events(event_run_approval_board_recorded)) == 1


@pytest.mark.usefixtures("plane_board")
def test_endpoint_then_webhook_echo_resumes_once(env):
    """SIMULATION C4: Plane echoing loom's own Approved write back as a webhook finds the
    run in flight -> 'unknown' + one typed run_approval_already_applied, no second resume."""
    _monkeypatch, engine = env
    board, project, ids = _make_plane()
    issue = _issue(board, project, ids, "In Review")
    user_id, token = _owner(engine)
    run_id = _seed(engine, RunStatus.awaiting_approval, user_id=user_id,
                   pending_gate=_ship_gate(issue.id))
    runner = _FakeRunner()
    client = _client(engine, runner, board, project, issue, token)
    assert client.post(f"/api/runs/{run_id}/approve").status_code == 200
    r = _deliver(client, issue.id, "d-echo-1")
    assert r.json()["status"] == "unknown"
    assert runner.submit_call_count == 1
    assert len(_events(event_run_approval_already_applied)) == 1


def test_endpoint_non_owner_refused(env):
    """SIMULATION E5 tenancy: a non-owner gets the same 404 as an unknown run plus one
    typed run_approval_refused (not_run_owner); board and run are untouched."""
    _monkeypatch, engine = env
    board, project, ids = _make_plane()
    issue = _issue(board, project, ids, "In Review")
    _user_id, token = _owner(engine)
    run_id = _seed(engine, RunStatus.awaiting_approval, user_id="someone-else",
                   pending_gate=_ship_gate(issue.id))
    runner = _FakeRunner()
    r = _client(engine, runner, board, project, issue, token).post(f"/api/runs/{run_id}/approve")
    assert r.status_code == 404
    refused = _events(event_run_approval_refused)
    assert len(refused) == 1
    assert refused[0]["detail"]["reason"] == "not_run_owner"
    assert _state_name(board, project, issue) == "In Review"
    assert _status(engine, run_id) == RunStatus.awaiting_approval
    assert runner.submit_call_count == 0


def test_endpoint_unauthenticated_401(env):
    """SIMULATION E5 auth gate: no session cookie -> 401, nothing resumes."""
    _monkeypatch, engine = env
    board, project, ids = _make_plane()
    issue = _issue(board, project, ids, "In Review")
    run_id = _seed(engine, RunStatus.awaiting_approval, pending_gate=_ship_gate(issue.id))
    runner = _FakeRunner()
    r = _client(engine, runner, board, project, issue).post(f"/api/runs/{run_id}/approve")
    assert r.status_code == 401
    assert runner.submit_call_count == 0
