"""GET/POST /ui/submissions — the dashboard page that submits a program brief and lists the
signed-in user's submissions.

Hermetic: production app assembly on a tmp SQLite database; planning jobs are collected and
never run. SIMULATION: scenario 5 (program planning), E14 (failures carry a meaning).
"""
from __future__ import annotations

from html import escape

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from loom.config import reset_config
from loom.server.app import create_app
from loom.storage import BriefSubmission, SubmissionStatus, init_db, make_engine
from loom.ui import programs_router
from loom.ui.bus import EventBus
from loom.ui.render import render_nav
from tests.fakes.oauth import FakeOAuthProvider
from tests.test_brief_submissions import _brief, _rows, _signed_in

pytestmark = pytest.mark.unit

PAGE = "/ui/submissions"
SCRIPT = "<script>alert(1)</script>"


@pytest.fixture
def page(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "checkpoints.sqlite"))
    reset_config()
    monkeypatch.setattr(programs_router, "read_battery_results", lambda *a: [])
    monkeypatch.setattr(programs_router, "read_proof_artifacts", lambda *a: [])
    init_db(engine := make_engine(f"sqlite:///{tmp_path}/server.db"))
    jobs = []
    app = create_app(
        provider=FakeOAuthProvider(), engine=engine, secret_key="a" * 32, cookie_secure=False,
        ui_bus=EventBus(), start_planning=jobs.append)
    client, user_id = _signed_in(app, engine)
    yield client, user_id, engine, jobs


def _add(engine, **fields) -> None:
    with Session(engine) as session:
        session.add(BriefSubmission(**fields))
        session.commit()


def test_form_records_one_submission_and_lists_it_as_planning(page, tmp_path):
    """Scenario 5: the form records the brief, starts planning once and redirects to the list."""
    client, user_id, engine, jobs = page
    empty = client.get(PAGE)
    assert empty.status_code == 200
    assert f'<form method="post" action="{PAGE}">' in empty.text
    assert 'name="brief"' in empty.text and "No submissions yet." in empty.text
    assert render_nav() in empty.text

    brief = _brief(tmp_path)
    resp = client.post(PAGE, data={"brief": brief.model_dump_json()}, follow_redirects=False)
    assert (resp.status_code, resp.headers["location"]) == (303, PAGE)
    [row] = _rows(engine, BriefSubmission)
    assert row.user_id == user_id and row.brief["goal"] == brief.goal
    assert row.brief["config_answers"] == {**brief.config_answers, "user_id": user_id}
    assert len(jobs) == 1

    listed = client.get(PAGE).text
    assert f'data-submission="{row.submission_id}" data-status="planning"' in listed
    assert "Status: planning" in listed and brief.goal in listed
    assert "open program" not in listed and "No submissions yet." not in listed
    assert len(_rows(engine, BriefSubmission)) == 1 and len(jobs) == 1


def test_refused_submission_shows_its_reason_and_no_program_link(page):
    """Scenario 5: a refused plan shows the planner's own words and nothing to open."""
    client, user_id, engine, _ = page
    _add(engine, user_id=user_id, status=SubmissionStatus.refused,
         reason="planning escalated: planner_unparseable")
    text = client.get(PAGE).text
    assert "Status: refused" in text and "planning escalated: planner_unparseable" in text
    assert "open program" not in text


def test_planned_submission_links_to_its_program_page(page):
    """Scenario 5: a planned submission leads to the program page, and that link resolves."""
    client, user_id, engine, _ = page
    _add(engine, user_id=user_id, status=SubmissionStatus.planned, program_id="prog-1")
    text = client.get(PAGE).text
    assert "Status: planned" in text and 'href="/ui/programs/prog-1"' in text
    program = client.get("/ui/programs/prog-1")
    assert program.status_code == 200 and "Program: prog-1" in program.text


def test_submitted_text_is_escaped(page):
    """E14: a reason, goal or program name holding markup is shown as text, never run."""
    client, user_id, engine, _ = page
    reason, goal, program = (f"{field} {SCRIPT}" for field in ("reason", "goal", "program"))
    _add(engine, user_id=user_id, status=SubmissionStatus.refused, reason=reason,
         brief={"goal": goal, "config_answers": {"program": program}})
    text = client.get(PAGE).text
    assert SCRIPT not in text
    for value in (reason, goal, program):
        assert escape(value) in text


@pytest.mark.parametrize("draft", ["", f"not json {SCRIPT}"])
def test_unusable_draft_is_refused_and_kept_in_the_form(page, draft):
    """E14: refused at the door with the reason and the typed text; nothing is recorded."""
    client, _, engine, jobs = page
    resp = client.post(PAGE, data={"brief": draft}, follow_redirects=False)
    assert resp.status_code == 422 and "invalid brief: " in resp.text
    assert f">{escape(draft)}</textarea>" in resp.text
    assert SCRIPT not in resp.text
    assert _rows(engine, BriefSubmission) == [] and jobs == []


def test_page_needs_a_session_and_lists_only_the_users_own_rows(page, tmp_path):
    """Scenario 5 (tenancy): another user's row stays hidden; no session means sign in first."""
    client, _, engine, jobs = page
    _add(engine, submission_id="theirs", user_id="someone-else", brief={"goal": "Their goal"})
    text = client.get(PAGE).text
    assert "theirs" not in text and "Their goal" not in text and "No submissions yet." in text

    anonymous = TestClient(client.app)
    body = {"brief": _brief(tmp_path).model_dump_json()}
    for resp in (anonymous.get(PAGE, follow_redirects=False),
                 anonymous.post(PAGE, data=body, follow_redirects=False)):
        assert (resp.status_code, resp.headers["location"]) == (303, "/auth/github")
    assert [r.submission_id for r in _rows(engine, BriefSubmission)] == ["theirs"]
    assert jobs == []
