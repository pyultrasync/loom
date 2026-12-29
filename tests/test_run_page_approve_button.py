"""run-page-approve-button — the run page (/runs/{run_id}) shows a plain-form Approve
button only when the viewer owns the run and the run waits on an approvable gate (the
endpoint's own CLAIMABLE + typed _waiting_issue_ids rule).

Hermetic — tmp SQLite, a bare FastAPI with only register_ui mounted, no network."""
from __future__ import annotations

from html.parser import HTMLParser

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import Session as DBSession

from loom.config import reset_config
from loom.core.events import MERGE_POLICY_HOLD_KIND
from loom.server.approval import APPROVAL_PATH, REJECT_PATH
from loom.server.sessions import SESSION_COOKIE, create_session
from loom.server.ui import register_ui
from loom.storage import Run, RunStatus, User, init_db, make_engine

pytestmark = pytest.mark.unit

_SHIP_GATE = {"kind": "ship_gate", "issue_id": "iss-1", "issue_ids": ["iss-1"]}

# (status, pending_gate, pause_state) — runs that wait on an approvable gate.
_WAITING = {
    "ship_gate": (RunStatus.awaiting_approval, _SHIP_GATE, None),
    "merge_hold": (RunStatus.resource_paused, {"kind": MERGE_POLICY_HOLD_KIND},
                   {"iss-1": {"return_state": "Approved"}}),
}
# Runs that do NOT wait on an approvable gate.
_NOT_WAITING = {
    "running": (RunStatus.running, None, None),
    "session_pause": (RunStatus.resource_paused, None, {"reason": "session limit"}),
    "ship_gate_no_ids": (RunStatus.awaiting_approval, {"kind": "ship_gate"}, None),
}


class _ApproveFormParser(HTMLParser):
    """Collects the action and the submitted fields of each POST form holding a button
    whose text is 'Approve'."""

    def __init__(self) -> None:
        super().__init__()
        self.actions: list[str] = []
        self.fields: list[dict[str, str]] = []
        self._form_fields: dict[str, str] = {}
        self._form_action: str | None = None
        self._in_button = False
        self._button_text = ""
        self._has_approve = False

    def handle_starttag(self, tag, attrs):
        attr = dict(attrs)
        if tag == "form" and (attr.get("method") or "").lower() == "post":
            self._form_action = attr.get("action") or ""
            self._has_approve = False
            self._form_fields = {}
        elif tag == "button" and self._form_action is not None:
            self._in_button = True
            self._button_text = ""
        if tag in ("input", "button") and self._form_action is not None and attr.get("name"):
            self._form_fields[attr["name"]] = attr.get("value") or ""

    def handle_data(self, data):
        if self._in_button:
            self._button_text += data

    def handle_endtag(self, tag):
        if tag == "button" and self._in_button:
            self._in_button = False
            if self._button_text.strip() == "Approve":
                self._has_approve = True
        elif tag == "form" and self._form_action is not None:
            if self._has_approve:
                self.actions.append(self._form_action)
                self.fields.append(self._form_fields)
            self._form_action = None


def _approve_actions(html: str) -> list[str]:
    parser = _ApproveFormParser()
    parser.feed(html)
    parser.close()
    return parser.actions


def _approve_form(html: str) -> tuple[str, dict[str, str]]:
    """The one Approve form as a browser submits it: (action, fields incl. the pressed button)."""
    parser = _ApproveFormParser()
    parser.feed(html)
    parser.close()
    (action,), (fields,) = parser.actions, parser.fields
    return action, fields


def _seed_run(engine, user_id: str, status: RunStatus, pending_gate: dict | None = None,
              pause_state: dict | None = None) -> str:
    run = Run(user_id=user_id, status=status, need="ship the button",
              repo_url="https://github.com/a/r", pending_gate=pending_gate,
              pause_state=pause_state)
    run_id = run.run_id
    with DBSession(engine) as db:
        db.add(run)
        db.commit()
    return run_id


def _user(engine, login: str) -> tuple[str, str]:
    user = User(provider_user_id=f"pid-{login}", login=login)
    user_id = user.id
    with DBSession(engine) as db:
        db.add(user)
        db.commit()
    return user_id, create_session(engine, user_id, ttl_hours=1)


@pytest.fixture
def rig(monkeypatch, tmp_path):
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "checkpoints.sqlite"))
    monkeypatch.setenv("BOARD_COMMENTS_ON_PAGES", "false")
    reset_config()
    engine = make_engine(f"sqlite:///{tmp_path}/ui.db")
    init_db(engine)
    owner_id, owner_token = _user(engine, "owner")
    other_id, other_token = _user(engine, "other")
    app = FastAPI()
    register_ui(app, engine=engine, events_path=tmp_path / "events.jsonl")

    def client(token: str) -> TestClient:
        c = TestClient(app)
        c.cookies.set(SESSION_COOKIE, token)
        return c

    yield {
        "engine": engine, "owner_id": owner_id,
        "owner": client(owner_token), "other_id": other_id, "other": client(other_token),
    }
    reset_config()


@pytest.mark.parametrize("case", sorted(_WAITING))
def test_owner_sees_approve_for_waiting_gate(rig, case):
    """SIMULATION E5 — owner + approvable gate (ship gate or merge hold)
    renders exactly one Approve form posting to the endpoint's APPROVAL_PATH."""
    status, gate, pause = _WAITING[case]
    run_id = _seed_run(rig["engine"], rig["owner_id"], status, gate, pause)
    r = rig["owner"].get(f"/runs/{run_id}")
    assert r.status_code == 200
    assert _approve_actions(r.text) == [APPROVAL_PATH.format(run_id=run_id)]


@pytest.mark.parametrize("case", sorted({**_WAITING, **_NOT_WAITING}))
def test_reject_is_shown_exactly_where_approve_is(rig, case):
    """SIMULATION E5 — Reject shares Approve's display condition: both or neither."""
    status, gate, pause = {**_WAITING, **_NOT_WAITING}[case]
    run_id = _seed_run(rig["engine"], rig["owner_id"], status, gate, pause)
    r = rig["owner"].get(f"/runs/{run_id}")
    assert r.status_code == 200
    reject_path = REJECT_PATH.format(run_id=run_id)
    control = ('<details><summary>Reject</summary>'
               f'<form method="post" action="{reject_path}">')
    assert (control in r.text) == (case in _WAITING)
    if _approve_actions(r.text):
        assert r.text.count(control) == 1
    else:
        assert "<summary>Reject</summary>" not in r.text
        assert reject_path not in r.text


def test_reject_first_step_only_reveals_confirmation(rig):
    """SIMULATION E5 — Reject opens a closed, script-free confirmation; showing the page
    changes nothing."""
    status, gate, pause = _WAITING["ship_gate"]
    run_id = _seed_run(rig["engine"], rig["owner_id"], status, gate, pause)
    r = rig["owner"].get(f"/runs/{run_id}")
    assert r.status_code == 200
    assert "Confirm rejection" in r.text

    tags: list[tuple[str, list[str]]] = []

    class _Tags(HTMLParser):
        def handle_starttag(self, tag, attrs):
            tags.append((tag, [name for name, _ in attrs]))

    parser = _Tags()
    parser.feed(r.text)
    parser.close()
    # The Reject control and Technical details, neither of them open.
    assert [names for tag, names in tags if tag == "details"] == [[], []]
    assert "script" not in [tag for tag, _ in tags]
    assert not [name for _, names in tags for name in names if name.startswith("on")]
    with DBSession(rig["engine"]) as db:
        assert db.get(Run, run_id).status == status


def test_non_owner_sees_no_button(rig):
    """SIMULATION RR15 — a non-owner gets the tenancy 404 and no Approve form."""
    status, gate, pause = _WAITING["ship_gate"]
    run_id = _seed_run(rig["engine"], rig["owner_id"], status, gate, pause)
    r = rig["other"].get(f"/runs/{run_id}")
    assert r.status_code == 404
    assert _approve_actions(r.text) == []


@pytest.mark.parametrize("case", sorted(_NOT_WAITING))
def test_owner_no_waiting_gate_no_button(rig, case):
    """SIMULATION E5 — no approvable gate (running, session pause,
    ship gate without issue ids): no Approve form."""
    status, gate, pause = _NOT_WAITING[case]
    run_id = _seed_run(rig["engine"], rig["owner_id"], status, gate, pause)
    r = rig["owner"].get(f"/runs/{run_id}")
    assert r.status_code == 200
    assert _approve_actions(r.text) == []
