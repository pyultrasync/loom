"""run-page-approve-button e2e — the Approve form rendered on /runs/{run_id} by the
production app (create_app) posts to the dark owner endpoint and resumes the waiting
run exactly once, on both board backends and for both approvable gate kinds. Submitting
the form returns the owner to the run page; a second, bare POST of the same action is the
typed already_approved no-op.

Hermetic — tmp SQLite, THE existing fakes (FakePlane via _make_plane, LocalBoard,
_FakeRunner's counted submit), no sleeps, no timing."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session as DBSession

from loom.config import reset_config
from loom.core.events import (
    MERGE_POLICY_HOLD_KIND,
    event_run_owner_cancel_refused,
    event_run_owner_cancelled,
)
from loom.plane.schemas import IssueCreate
from loom.server import runs
from loom.server.app import create_app
from loom.server.approval import APPROVAL_PATH, APPROVAL_STATE, REJECT_PATH
from loom.server.sessions import SESSION_COOKIE
from loom.storage import Run, RunStatus, init_db, make_engine
from tests.fakes.oauth import FakeOAuthProvider
from tests.test_run_page_approve_button import _approve_actions, _approve_form
from tests.test_shared_approval_step import (
    _board,
    _client,
    _events,
    _owner,
    _seed,
    _ship_gate,
    _state_name,
    _status,
)
from tests.test_webhooks import _FakeRunner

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


@pytest.mark.usefixtures("plane_board")
@pytest.mark.parametrize("gate", ["ship_gate", "merge_policy_hold"])
@pytest.mark.parametrize("kind", ["plane", "local"])
def test_button_request_resumes_exactly_once(env, kind, gate):
    """SIMULATION E5 + C4: the owner's run page renders one Approve form; submitting it
    records Approved on the board, resumes the run exactly once and returns the owner to
    the run page without the button; a second, bare POST still reads already_approved
    with no second submit."""
    monkeypatch, engine = env
    board, project, ids = _board(kind, monkeypatch, engine)
    state = ids["In Review"] if gate == "ship_gate" else ids["Blocked"]
    issue = board.create_issue(project.id, IssueCreate(name="work", state=state))
    user_id, token = _owner(engine)
    if gate == "ship_gate":
        run_id = _seed(engine, RunStatus.awaiting_approval, user_id=user_id,
                       pending_gate=_ship_gate(issue.id))
    else:
        run_id = _seed(engine, RunStatus.resource_paused, user_id=user_id,
                       pending_gate={"kind": MERGE_POLICY_HOLD_KIND},
                       pause_state={issue.id: {"return_state": "Approved"}})
    runner = _FakeRunner()
    client: TestClient = _client(engine, runner, board, project, issue, token)

    page = client.get(f"/runs/{run_id}")
    assert page.status_code == 200
    actions = _approve_actions(page.text)
    assert actions == [APPROVAL_PATH.format(run_id=run_id)]

    action, fields = _approve_form(page.text)
    r = client.post(action, data=fields)
    assert [h.status_code for h in r.history] == [303]
    assert r.status_code == 200
    assert r.url.path == f"/runs/{run_id}"
    assert _approve_actions(r.text) == []
    assert runner.submit_call_count == 1
    assert _status(engine, run_id) == RunStatus.resuming
    assert _state_name(board, project, issue) == APPROVAL_STATE

    assert _approve_actions(client.get(f"/runs/{run_id}").text) == []

    again = client.post(actions[0])
    assert again.status_code == 200
    assert again.json()["status"] == "already_approved"
    assert runner.submit_call_count == 1


def _row(engine, run_id: str) -> dict:
    with DBSession(engine) as db:
        return db.get(Run, run_id).model_dump()


def _waiting_run(env, **fields):
    """An owned run waiting at the ship gate on the local board; ``fields`` override the row."""
    monkeypatch, engine = env
    board, project, ids = _board("local", monkeypatch, engine)
    issue = board.create_issue(project.id, IssueCreate(name="work", state=ids["In Review"]))
    user_id, token = _owner(engine)
    row = {"status": RunStatus.awaiting_approval, "pending_gate": _ship_gate(issue.id), **fields}
    run_id = _seed(engine, row.pop("status"), user_id=user_id, **row)
    return engine, (board, project, issue), run_id, token


def test_reject_ends_the_run_with_the_owners_reason(env):
    """SIMULATION R2: the owner's reject cancels the waiting run, records their words once
    and delivers nothing."""
    engine, work, run_id, token = _waiting_run(env)
    runner = _FakeRunner()
    client = _client(engine, runner, *work, token)
    path = REJECT_PATH.format(run_id=run_id)
    reason = "not <b>this</b> one"

    assert client.get(path).status_code == 405
    assert _status(engine, run_id) == RunStatus.awaiting_approval

    r = client.post(path, data={"reason": reason}, follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == f"/runs/{run_id}"
    assert _status(engine, run_id) == RunStatus.cancelled
    (rec,) = _events(event_run_owner_cancelled)
    assert rec["run_id"] == run_id
    assert rec["detail"]["source"] == "page"
    assert rec["detail"]["owner_reason"] == reason

    page = client.get(f"/runs/{run_id}")
    assert page.status_code == 200
    assert "<b>this</b>" not in page.text
    assert client.post(APPROVAL_PATH.format(run_id=run_id)).status_code == 409
    assert _status(engine, run_id) == RunStatus.cancelled
    assert runner.submit_call_count == 0
    assert _state_name(*work) == "In Review"


def test_reject_without_a_reason_records_none(env):
    """SIMULATION R2: the form's empty reason field adds no owner_reason key."""
    engine, work, run_id, token = _waiting_run(env)
    client = _client(engine, _FakeRunner(), *work, token)
    r = client.post(REJECT_PATH.format(run_id=run_id), data={"reason": ""},
                    follow_redirects=False)
    assert r.status_code == 303
    assert _status(engine, run_id) == RunStatus.cancelled
    (rec,) = _events(event_run_owner_cancelled)
    assert rec["detail"]["source"] == "page"
    assert "owner_reason" not in rec["detail"]


def test_reject_by_a_non_owner_changes_nothing(env):
    """SIMULATION RR15: a non-owner gets the tenancy 404 and the run keeps waiting."""
    engine, work, run_id, token = _waiting_run(env)
    _other_id, other_token = _owner(engine, "other")
    runner = _FakeRunner()
    r = _client(engine, runner, *work, other_token).post(REJECT_PATH.format(run_id=run_id))
    assert r.status_code == 404
    assert _status(engine, run_id) == RunStatus.awaiting_approval
    page = _client(engine, runner, *work, token).get(f"/runs/{run_id}")
    assert _approve_actions(page.text) == [APPROVAL_PATH.format(run_id=run_id)]
    assert _events(event_run_owner_cancelled) == []
    assert runner.submit_call_count == 0


def test_reject_without_a_session_is_unauthenticated(env):
    """SIMULATION RR15: no session gets 401 and the run is unchanged."""
    engine, work, run_id, _token = _waiting_run(env)
    before = _row(engine, run_id)
    r = _client(engine, _FakeRunner(), *work).post(REJECT_PATH.format(run_id=run_id))
    assert r.status_code == 401
    assert _row(engine, run_id) == before


@pytest.mark.parametrize("first,settled,records", [
    (REJECT_PATH, RunStatus.cancelled, 1),
    (APPROVAL_PATH, RunStatus.resuming, 0),
])
def test_reject_after_a_decision_is_refused(env, first, settled, records):
    """SIMULATION C4: the first accepted decision wins; a later reject is a 409."""
    engine, work, run_id, token = _waiting_run(env)
    client = _client(engine, _FakeRunner(), *work, token)
    client.post(first.format(run_id=run_id), follow_redirects=False)
    assert _status(engine, run_id) == settled

    r = client.post(REJECT_PATH.format(run_id=run_id), follow_redirects=False)
    assert r.status_code == 409
    assert _status(engine, run_id) == settled
    assert len(_events(event_run_owner_cancelled)) == records


@pytest.mark.parametrize("fields,reason", [
    ({"status": RunStatus.resource_paused, "pending_gate": None,
      "pause_state": {"reason": "session limit"}}, "not_awaiting_approval"),
    ({"pending_gate": {**_ship_gate("iss-1"), "owner_approved_commits": {"iss-1": "abc"}}},
     "approval_already_recorded"),
])
def test_reject_needs_an_undecided_gate(env, fields, reason):
    """SIMULATION R2: no approvable gate, or an approval already recorded, refuses the
    reject with one typed event and leaves the row alone."""
    engine, work, run_id, token = _waiting_run(env, **fields)
    before = _row(engine, run_id)
    r = _client(engine, _FakeRunner(), *work, token).post(REJECT_PATH.format(run_id=run_id))
    assert r.status_code == 409
    assert r.json() == {"error": "refused", "reason": reason}
    assert _row(engine, run_id) == before
    (rec,) = _events(event_run_owner_cancel_refused)
    assert rec["detail"]["reason"] == reason
    assert rec["detail"]["source"] == "page"


def test_reject_cancels_with_the_apps_home_and_runner(env, tmp_path):
    """SIMULATION R2: the reject reaches cancel_run with create_app's home and runner, so the
    run's workspaces are removed from the right place."""
    monkeypatch, _ = env
    engine, (board, project, issue), run_id, token = _waiting_run(env)
    calls: list[tuple] = []
    original = runs.cancel_run

    def spy(engine, runner, **kwargs):
        calls.append((runner, kwargs["home"]))
        return original(engine, runner, **kwargs)

    monkeypatch.setattr(runs, "cancel_run", spy)
    runner, home = _FakeRunner(), tmp_path / "home"
    client = TestClient(create_app(
        provider=FakeOAuthProvider(), engine=engine, secret_key="a" * 32, runner=runner,
        cookie_secure=False, plane=board, home=home,
        approval_refs_for=lambda _rid: [(project.id, issue.id)],
    ))
    client.cookies.set(SESSION_COOKIE, token)
    r = client.post(REJECT_PATH.format(run_id=run_id), follow_redirects=False)
    assert r.status_code == 303
    ((used_runner, used_home),) = calls
    assert used_runner is runner
    assert used_home == home


def test_refused_page_approval_keeps_its_refusal(env):
    """SIMULATION E5: a refused approval from the run page keeps its 409 reply."""
    monkeypatch, engine = env
    board, project, ids = _board("local", monkeypatch, engine)
    issue = board.create_issue(project.id, IssueCreate(name="work", state=ids["In Review"]))
    user_id, token = _owner(engine)
    run_id = _seed(engine, RunStatus.awaiting_approval, user_id=user_id,
                   pending_gate=_ship_gate(issue.id))
    runner = _FakeRunner()
    client = _client(engine, runner, board, project, issue, token)
    action, fields = _approve_form(client.get(f"/runs/{run_id}").text)
    with DBSession(engine) as db:
        run = db.get(Run, run_id)
        run.status = RunStatus.done
        run.pending_gate = None
        db.add(run)
        db.commit()

    r = client.post(action, data=fields, follow_redirects=False)
    assert r.status_code == 409
    assert r.json() == {"error": "refused", "reason": "not_awaiting_approval"}
    assert runner.submit_call_count == 0
