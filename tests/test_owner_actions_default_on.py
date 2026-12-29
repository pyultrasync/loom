"""owner-actions-default-on — the two owner-action switches (ESCALATION_ANSWER and
OWNER_RESUME_BLOCKED) resolve ON when unset or blank and OFF only on an explicit
false/0/no/off; with every switch left unset the owner's action works and a non-owner is
still refused, and an executing run still refuses cancel. Owner cancel and page approval
are always on.

SIMULATION E5 (page approval), S1-11 (escalation answer), E8 (owner resume), R2 (owner
cancel). Hermetic: local board or THE FakePlane, the counted fake runner, tmp sqlite + tmp
checkpoint, injected clock — no network.
"""

from __future__ import annotations

import pytest

import loom.owner_cancel as oc
from loom.config import Config, config, reset_config
from loom.plane.mapping import APPROVAL_STATE
from loom.plane.schemas import IssueCreate
from loom.storage import RunStatus, init_db, make_engine
from tests.test_escalation_answer import ANSWER, _description, _escalated
from tests.test_escalation_answer import _cli as _answer_cli
from tests.test_escalation_answer import _ledger as _answer_ledger
from tests.test_graph_gates import _issue_state, _pid, _run_row
from tests.test_owner_cancel import _engine, _row
from tests.test_owner_cancel import _ledger as _cancel_ledger
from tests.test_owner_cancel import _seed as _seed_cancel
from tests.test_owner_resume import _cli as _resume_cli
from tests.test_owner_resume import _ledger as _resume_ledger
from tests.test_owner_resume import _paused
from tests.test_shared_approval_step import _client as _approval_client
from tests.test_shared_approval_step import (
    _local_board,
    _owner,
    _ship_gate,
    _state_name,
    _status,
)
from tests.test_shared_approval_step import _seed as _seed_run_row
from tests.test_webhooks import _FakeRunner

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _pin_unchanged_workspace_decision_off(monkeypatch):
    """Pin UNCHANGED_WORKSPACE_DECISION off (it defaults on): these tests drive fake
    implementers that leave the workspace unchanged and assert the switch-off path."""
    from loom.config import reset_config
    monkeypatch.setenv("UNCHANGED_WORKSPACE_DECISION", "false")
    reset_config()

KNOBS = ("ESCALATION_ANSWER", "OWNER_RESUME_BLOCKED")


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "ckpt.sqlite"))
    monkeypatch.setenv("LOOM_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PLANE_WEBHOOK_SECRET", "test-secret-32-bytes-xxxxxxxxxx")
    for name in (*KNOBS, "SHIP_APPROVAL", "CI_POLL_DEADLINE_SEC", "BOARD_BACKEND"):
        monkeypatch.delenv(name, raising=False)
    reset_config()
    yield monkeypatch
    reset_config()


@pytest.mark.parametrize("raw", [None, "", "  "])
@pytest.mark.parametrize("knob", KNOBS)
def test_unset_and_blank_resolve_on(env, knob, raw):
    """E5/S1-11/E8/R2: an unset or blank owner-action switch resolves on."""
    if raw is None:
        env.delenv(knob, raising=False)
    else:
        env.setenv(knob, raw)
    assert getattr(Config(), knob.lower()) is True


@pytest.mark.parametrize("raw", ["false", "0", "no", "off", "FALSE", " off "])
@pytest.mark.parametrize("knob", KNOBS)
def test_explicit_off_resolves_off(env, knob, raw):
    """E5/S1-11/E8/R2: an explicit false/0/no/off (any case, padded) turns a switch off."""
    env.setenv(knob, raw)
    assert getattr(Config(), knob.lower()) is False


@pytest.mark.parametrize("owner", [True, False])
def test_approve_unset_owner_and_non_owner(tmp_path, env, owner):
    """E5: the owner's page approval records Approved and
    resumes once; a non-owner gets 404 and nothing moves."""
    engine = make_engine(f"sqlite:///{tmp_path}/approval.db")
    init_db(engine)
    board, project, ids = _local_board(env, engine)
    issue = board.create_issue(project.id, IssueCreate(name="work", state=ids["In Review"]))
    user_id, token = _owner(engine)
    run_id = _seed_run_row(engine, RunStatus.awaiting_approval,
                           user_id=user_id if owner else "someone-else",
                           pending_gate=_ship_gate(issue.id))
    runner = _FakeRunner()

    r = _approval_client(engine, runner, board, project, issue, token).post(
        f"/api/runs/{run_id}/approve")

    if owner:
        assert r.status_code == 200
        assert _status(engine, run_id) == RunStatus.resuming
        assert _state_name(board, project, issue) == APPROVAL_STATE
        assert runner.submit_call_count == 1
    else:
        assert r.status_code == 404
        assert _status(engine, run_id) == RunStatus.awaiting_approval
        assert _state_name(board, project, issue) == "In Review"
        assert runner.submit_call_count == 0


@pytest.mark.usefixtures("plane_board")
@pytest.mark.parametrize("owner", [True, False])
def test_answer_unset_owner_and_non_owner(tmp_path, env, owner):
    """S1-11: ESCALATION_ANSWER unset — the owner's answer is written and resumes once; a
    non-owner is refused with no board write and the run still awaiting approval."""
    _deps, plane, engine, _, issue_id, writes = _escalated(tmp_path, env)
    runner = _FakeRunner()

    rc = _answer_cli(engine, plane, runner, _answer_ledger(tmp_path),
                     actor="u1" if owner else "u2")

    if owner:
        assert rc == 0
        assert _description(plane, issue_id) == f"<p>{ANSWER}</p>"
        assert runner.submit_call_count == 1
    else:
        assert rc == 1
        assert _description(plane, issue_id) == "<p></p>"
        assert writes == []
        assert runner.submit_call_count == 0
        assert _run_row(engine).status == RunStatus.awaiting_approval


@pytest.mark.slow
@pytest.mark.usefixtures("plane_board")
@pytest.mark.parametrize("owner", [True, False])
def test_resume_unset_owner_and_non_owner(tmp_path, env, owner):
    """E8: OWNER_RESUME_BLOCKED unset — the owner's resume restores Approved and clears the
    pause entry; a non-owner is refused and the issue stays Blocked."""
    _deps, plane, engine, issue_id = _paused(tmp_path, env)

    rc = _resume_cli(plane, engine, _resume_ledger(tmp_path), issue_id,
                     actor="u1" if owner else "u2")

    state = _issue_state(plane, _pid(plane), issue_id)
    if owner:
        assert rc == 0
        assert state == "Approved"
        assert _run_row(engine).pause_state == {}
    else:
        assert rc == 1
        assert state == "Blocked"
        assert _run_row(engine).pause_state[issue_id]["return_state"] == "Approved"


@pytest.mark.parametrize("owner", [True, False])
def test_cancel_unset_owner_and_non_owner(tmp_path, env, owner):
    """R2: the owner cancels a not-executing run; a non-owner is
    refused not_run_owner and the row is unchanged."""
    engine = _engine(tmp_path)
    _seed_cancel(engine)
    before = _row(engine)

    res = oc.owner_cancel(engine, "r1", actor="u1" if owner else "u2", source=oc.SOURCE_CLI,
                          now=lambda: 50.0, ledger=_cancel_ledger(tmp_path),
                          home=config().loom_home)

    if owner:
        assert res.outcome is oc.CancelOutcome.CANCELLED
        assert _row(engine)["status"] == RunStatus.cancelled
    else:
        assert res.reason == oc.REFUSE_NOT_OWNER
        assert _row(engine) == before


@pytest.mark.parametrize("status", [RunStatus.running, RunStatus.resuming, RunStatus.queued])
def test_executing_still_refused_unset(tmp_path, status):
    """R2: an executing run still refuses the owner's cancel
    (run_executing) and the row is unchanged."""
    engine = _engine(tmp_path)
    _seed_cancel(engine, "r1", status)
    before = _row(engine)

    res = oc.owner_cancel(engine, "r1", actor="u1", source=oc.SOURCE_CLI, now=lambda: 50.0,
                          ledger=_cancel_ledger(tmp_path), home=config().loom_home)

    assert res.reason == oc.REFUSE_EXECUTING
    assert _row(engine) == before
