"""escalation-answer-cli — the CLI (`python -m loom.plan answer-escalation`) and the run
page answer form write a VP escalation answer into the escalation issue's description and
resume through the shared approval step; the VP retry receives the answer text.

SIMULATION S1-11 (durable interrupt -> resume) + GRAPH-SPEC §3.1 (escalation round-trip).
Hermetic: FakePlane, the counted fake runner, tmp sqlite + tmp checkpoint, no network.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import Session

from loom import escalation_answer as ea
from loom.config import reset_config
from loom.core.events import (
    EventLedger,
    event_escalation_answer_refused,
    event_escalation_answered,
)
from loom.core.graph_main import main as graph_main
from loom.plan.__main__ import main as plan_main
from loom.server import ui as ui_mod
from loom.server.sessions import SESSION_COOKIE, create_session
from loom.server.ui import register_ui
from loom.storage import RunStatus, User
from tests.test_graph_gates import (
    FakeAgent,
    _approve,
    _auto,
    _make_deps,
    _pid,
    _plan,
    _roadmap_json,
    _run_row,
    _seed_run,
)
from tests.test_webhooks import _FakeRunner

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _pin_unchanged_workspace_decision_off(monkeypatch):
    """Pin UNCHANGED_WORKSPACE_DECISION off (it defaults on): these tests drive fake
    implementers that leave the workspace unchanged and assert the switch-off path."""
    from loom.config import reset_config
    monkeypatch.setenv("UNCHANGED_WORKSPACE_DECISION", "false")
    reset_config()

ANSWER = "split into one plan"
_FORM = (
    '{% if answer_url %}\n<form method="post" action="{{ answer_url }}"><textarea name="answer" '
    'required></textarea><button type="submit">Answer escalation</button></form>{% endif %}'
)


@pytest.fixture
def env(tmp_path, monkeypatch):
    """test_graph_gates' env fixture, plus the escalation-answer switch pinned off."""
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "ckpt.sqlite"))
    monkeypatch.delenv("SHIP_APPROVAL", raising=False)
    monkeypatch.delenv("CI_POLL_DEADLINE_SEC", raising=False)
    monkeypatch.setenv("ESCALATION_ANSWER", "false")
    monkeypatch.setenv("BOARD_COMMENTS_ON_PAGES", "false")
    reset_config()
    yield monkeypatch
    reset_config()


def _switch_on(env) -> None:
    env.setenv("ESCALATION_ANSWER", "true")
    reset_config()


def _escalated(tmp_path, env):
    """Drive run r1 to the §3.1 escalation gate (VP invalid, retry invalid; then valid)."""
    _auto(env)
    agent = FakeAgent(["this is not a roadmap", "still not a roadmap",
                       _roadmap_json(_plan("p1", ["a.py"]))])
    deps, plane, _, engine = _make_deps(tmp_path, agent)
    _seed_run(engine)
    assert graph_main(["--run", "r1"], deps=deps) == 0
    run = _run_row(engine)
    assert run.status == RunStatus.awaiting_approval
    assert run.pending_gate["kind"] == "escalation"
    writes: list[tuple] = []
    real_update = plane.update_issue

    def counted_update(project_id, issue_id, payload):
        writes.append((project_id, issue_id, payload))
        return real_update(project_id, issue_id, payload)

    plane.update_issue = counted_update
    return deps, plane, engine, agent, run.pending_gate["issue_id"], writes


def _description(plane, issue_id: str) -> str:
    return plane.get_issue(_pid(plane), issue_id).description_html


def _kinds(tmp_path, kind: str) -> list[dict]:
    return [r for r in EventLedger(tmp_path / "state" / "events.jsonl").read() if r["kind"] == kind]


def _cli(engine, plane, runner, ledger, actor: str = "u1") -> int:
    return plan_main(["answer-escalation", "--run", "r1", "--actor", actor, "--answer", ANSWER],
                     plane_client=plane, engine=engine, runner=runner, ledger=ledger)


def _ledger(tmp_path) -> EventLedger:
    return EventLedger(tmp_path / "state" / "events.jsonl")


def _client(engine, plane, runner, user_id: str = "u1") -> TestClient:
    with Session(engine) as db:
        if db.get(User, user_id) is None:
            db.add(User(id=user_id, provider_user_id=f"pid-{user_id}", login=user_id))
            db.commit()
    app = FastAPI()
    register_ui(app, engine=engine, runner=runner, board=plane)
    client = TestClient(app)
    client.cookies.set(SESSION_COOKIE, create_session(engine, user_id, ttl_hours=1))
    return client


def _vp_retry_got_answer(deps, agent) -> None:
    before = len(agent.prompts)
    assert graph_main(["--resume", "r1"], deps=deps) == 0
    assert agent.vp_responses == []  # the VP retry consumed the valid roadmap
    assert any(f"Operator guidance:\n{ANSWER}" in p for p in agent.prompts[before:])
    assert _run_row(deps.engine).status == RunStatus.done


@pytest.mark.usefixtures("plane_board")
@pytest.mark.slow
def test_cli_answer_writes_issue_and_vp_retry_gets_text(tmp_path, env):
    """S1-11 / §3.1: the owner's CLI answer lands in the description, resumes exactly once,
    and the VP retry prompt carries the answer."""
    deps, plane, engine, agent, issue_id, _ = _escalated(tmp_path, env)
    _switch_on(env)
    runner = _FakeRunner()
    assert _cli(engine, plane, runner, _ledger(tmp_path)) == 0
    assert _description(plane, issue_id) == f"<p>{ANSWER}</p>"
    assert runner.submit_call_count == 1
    assert _run_row(engine).status == RunStatus.resuming
    _vp_retry_got_answer(deps, agent)


@pytest.mark.usefixtures("plane_board")
def test_cli_one_typed_event(tmp_path, env):
    """S1-11 / §3.1: exactly one escalation_answered, source cli."""
    _, plane, engine, _, issue_id, _ = _escalated(tmp_path, env)
    _switch_on(env)
    assert _cli(engine, plane, _FakeRunner(), _ledger(tmp_path)) == 0
    events = _kinds(tmp_path, event_escalation_answered)
    assert len(events) == 1
    detail = events[0]["detail"]
    assert detail["issue_id"] == issue_id
    assert detail["actor"] == "u1"
    assert detail["source"] == ea.SOURCE_CLI
    assert _kinds(tmp_path, event_escalation_answer_refused) == []


def test_cli_non_owner_refused(tmp_path, env):
    """S1-11 / §3.1: a non-owner is refused typed; nothing written, nothing resumed."""
    _, plane, engine, _, issue_id, writes = _escalated(tmp_path, env)
    _switch_on(env)
    runner = _FakeRunner()
    assert _cli(engine, plane, runner, _ledger(tmp_path), actor="u2") == 1
    assert _description(plane, issue_id) == "<p></p>"
    assert writes == []
    assert runner.submit_call_count == 0
    assert _run_row(engine).status == RunStatus.awaiting_approval
    refused = _kinds(tmp_path, event_escalation_answer_refused)
    assert [r["detail"]["reason"] for r in refused] == [ea.REFUSE_NOT_OWNER]
    assert _kinds(tmp_path, event_escalation_answered) == []


@pytest.mark.usefixtures("plane_board")
@pytest.mark.slow
def test_cli_switch_off_regression_lock(tmp_path, env):
    """S1-11 / §3.1: switch off -> typed switch_off refusal, no board write, no submit;
    the Plane-description path still answers and resumes the run."""
    deps, plane, engine, _, issue_id, writes = _escalated(tmp_path, env)
    runner = _FakeRunner()
    assert _cli(engine, plane, runner, _ledger(tmp_path)) == 1
    assert writes == []
    assert runner.submit_call_count == 0
    refused = _kinds(tmp_path, event_escalation_answer_refused)
    assert [r["detail"]["reason"] for r in refused] == [ea.REFUSE_SWITCH_OFF]

    from loom.plane.schemas import IssueUpdate

    pid = _pid(plane)
    plane.update_issue(pid, issue_id, IssueUpdate(description_html=f"<p>{ANSWER}</p>"))
    _approve(plane, pid, issue_id)
    assert graph_main(["--resume", "r1"], deps=deps) == 0
    assert _run_row(engine).status == RunStatus.done


@pytest.mark.usefixtures("plane_board")
@pytest.mark.slow
def test_page_answer_writes_and_resumes(tmp_path, env):
    """S1-11 / §3.1: the owner's page form POST writes the answer and resumes the run."""
    deps, plane, engine, agent, issue_id, _ = _escalated(tmp_path, env)
    _switch_on(env)
    runner = _FakeRunner()
    client = _client(engine, plane, runner)
    page = client.get("/runs/r1")
    assert ea.ANSWER_PATH.format(run_id="r1") in page.text
    r = client.post(ea.ANSWER_PATH.format(run_id="r1"), content=f"answer={ANSWER}",
                    headers={"content-type": "application/x-www-form-urlencoded"},
                    follow_redirects=False)
    assert r.status_code == 303
    assert _description(plane, issue_id) == f"<p>{ANSWER}</p>"
    assert runner.submit_call_count == 1
    _vp_retry_got_answer(deps, agent)


@pytest.mark.usefixtures("plane_board")
def test_page_one_typed_event_source_page(tmp_path, env):
    """S1-11 / §3.1: exactly one escalation_answered, source page."""
    _, plane, engine, _, issue_id, _ = _escalated(tmp_path, env)
    _switch_on(env)
    client = _client(engine, plane, _FakeRunner())
    r = client.post(ea.ANSWER_PATH.format(run_id="r1"), data={"answer": ANSWER},
                    follow_redirects=False)
    assert r.status_code == 303
    events = _kinds(tmp_path, event_escalation_answered)
    assert len(events) == 1
    assert events[0]["detail"]["source"] == ea.SOURCE_PAGE
    assert events[0]["detail"]["issue_id"] == issue_id


def test_page_non_owner_refused(tmp_path, env):
    """S1-11 / §3.1: a non-owner's POST is a 404 (no existence leak), nothing written."""
    _, plane, engine, _, issue_id, writes = _escalated(tmp_path, env)
    _switch_on(env)
    runner = _FakeRunner()
    client = _client(engine, plane, runner, user_id="u2")
    r = client.post(ea.ANSWER_PATH.format(run_id="r1"), data={"answer": ANSWER},
                    follow_redirects=False)
    assert r.status_code == 404
    assert writes == []
    assert _description(plane, issue_id) == "<p></p>"
    assert runner.submit_call_count == 0
    refused = _kinds(tmp_path, event_escalation_answer_refused)
    assert [x["detail"]["reason"] for x in refused] == [ea.REFUSE_NOT_OWNER]


def test_page_switch_off_lock(tmp_path, env):
    """S1-11 / §3.1: switch off -> no form, page byte-identical to the pre-knob template,
    POST refused switch_off (409) with nothing written."""
    _, plane, engine, _, issue_id, writes = _escalated(tmp_path, env)
    runner = _FakeRunner()
    client = _client(engine, plane, runner)
    body = client.get("/runs/r1").text
    assert ea.ANSWER_PATH.format(run_id="r1") not in body
    assert 'name="answer"' not in body

    assert _FORM in ui_mod._DETAIL_TEMPLATE
    env.setattr(ui_mod, "_DETAIL_TEMPLATE", ui_mod._DETAIL_TEMPLATE.replace(_FORM, ""))
    assert _client(engine, plane, runner).get("/runs/r1").text == body

    r = client.post(ea.ANSWER_PATH.format(run_id="r1"), data={"answer": ANSWER},
                    follow_redirects=False)
    assert r.status_code == 409
    assert writes == []
    assert _description(plane, issue_id) == "<p></p>"
    assert runner.submit_call_count == 0
    refused = _kinds(tmp_path, event_escalation_answer_refused)
    assert [x["detail"]["reason"] for x in refused] == [ea.REFUSE_SWITCH_OFF]


def test_escalation_ref_missing_checkpoint_returns_none(tmp_path, env):
    """S1-11 / §3.1: a missing checkpoint resolves no ref; the answer refuses typed."""
    _, plane, engine, _, _, writes = _escalated(tmp_path, env)
    _switch_on(env)
    env.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "absent" / "ckpt.sqlite"))
    reset_config()
    assert ea.escalation_ref("r1") is None
    runner = _FakeRunner()
    ledger = _ledger(tmp_path)
    result = ea.answer_escalation(engine, runner, plane, "r1", actor="u1", answer=ANSWER,
                                  source=ea.SOURCE_CLI, now=lambda: 1.0, ledger=ledger)
    assert result.outcome is ea.AnswerOutcome.REFUSED
    assert result.reason == ea.REFUSE_REF_UNRESOLVED
    assert writes == []
    assert runner.submit_call_count == 0
