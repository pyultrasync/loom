"""POST /api/submissions — a whole program brief planned through `python -m loom.plan run`.

Hermetic: canned planner/author transport, red battery verifier, the local board and a job list
in place of the planning thread. SIMULATION: scenario 5 (program planning), E14 (failures carry
a meaning).
"""
from __future__ import annotations

import sys
import threading

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

import loom.plan.__main__ as plan_cli
from loom.config import reset_config
from loom.core.events import EventLedger, event_brief_submission_settled
from loom.plan.contracts import ProgramBrief
from loom.plan.edges import ProgramSource
from loom.plan.program_run import StderrTee
from loom.server.app import create_app
from loom.server.sessions import SESSION_COOKIE
from loom.server.submissions import INTERRUPTED_REASON
from loom.storage import BriefSubmission, Run, SubmissionStatus, init_db, make_engine
from tests.fakes.oauth import FakeOAuthProvider
from tests.test_plan_battery_author import _cli_transport, _red, _uc
from tests.test_shared_approval_step import _owner

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "checkpoints.sqlite"))
    monkeypatch.setenv("BATTERY_DECLARED_COMMANDS_GATE", "false")  # canned scenarios declare none
    monkeypatch.setenv("PLANNING_CHECKOUT_FF_GUARD", "false")  # plain-directory checkout
    reset_config()


@pytest.fixture
def engine(tmp_path):
    init_db(e := make_engine(f"sqlite:///{tmp_path}/server.db"))
    return e


def _brief(tmp_path, **answers) -> ProgramBrief:
    (checkout := tmp_path / "co").mkdir(exist_ok=True)
    return ProgramBrief(
        goal="Ship the widget", use_cases=[_uc(1), _uc(2)],
        config_answers={"program": "prog", "repo": str(tmp_path / "target"),
                        "checkout": str(checkout)} | answers)


def _app(tmp_path, engine, *, start, transport=None):
    return create_app(
        provider=FakeOAuthProvider(), engine=engine, secret_key="a" * 32, cookie_secure=False,
        start_planning=start,
        plan_seams={"transport": transport or _cli_transport(["uc1", "uc2"]),
                    "battery_verify": _red, "battery_root": tmp_path / "battery"})


def _signed_in(app, engine, login="owner") -> tuple[TestClient, str]:
    user_id, token = _owner(engine, login)
    client = TestClient(app)
    client.cookies.set(SESSION_COOKIE, token)
    return client, user_id


def _submit(client, brief: ProgramBrief) -> str:
    resp = client.post("/api/submissions", content=brief.model_dump_json())
    assert resp.status_code == 202, resp.text
    assert resp.json()["status"] == "planning"
    return resp.json()["submission_id"]


def _rows(engine, table) -> list:
    with Session(engine) as session:
        return list(session.exec(select(table)).all())


def _settled(tmp_path) -> list[dict]:
    return [r for r in EventLedger(tmp_path / "state" / "events.jsonl").read()
            if r["kind"] == event_brief_submission_settled]


def test_submission_moves_from_planning_to_planned_with_contract_and_battery(tmp_path, engine):
    """Scenario 5: recorded before planning starts; ends linked to a saved program."""
    jobs = []
    client, user_id = _signed_in(_app(tmp_path, engine, start=jobs.append), engine)
    sid = _submit(client, _brief(tmp_path))
    before = client.get(f"/api/submissions/{sid}").json()
    assert (before["status"], before["program"]) == ("planning", None)
    assert _rows(engine, ProgramSource) == [] and len(jobs) == 1

    jobs[0]()
    after = client.get(f"/api/submissions/{sid}").json()
    [source] = _rows(engine, ProgramSource)
    assert (after["status"], after["reason"]) == ("planned", "")
    assert after["program"]["program_id"] == source.program_id
    assert after["program"]["program"] == "prog" and len(after["program"]["issues"]) == 1
    assert after["program"]["battery"] == ["scenario_01_uc1.py", "scenario_02_uc2.py"]
    stored = ProgramBrief.model_validate_json(source.brief_json)
    assert stored.config_answers["user_id"] == user_id  # runs belong to the submitter
    assert _rows(engine, Run) == []  # planned, never launched here
    [event] = _settled(tmp_path)
    assert event["run_id"] == sid and event["detail"]["program_id"] == source.program_id


def test_refused_plan_keeps_the_planners_reason_and_saves_no_program(tmp_path, engine):
    """Scenario 5: the planner's own words are the reason; nothing is left to run."""
    author = _cli_transport(["uc1", "uc2"])

    def _unparseable(prompt):
        return author(prompt) if "BATTERY SCENARIO AUTHOR" in prompt["system_brief"] else "nope"

    jobs = []
    client, _ = _signed_in(
        _app(tmp_path, engine, start=jobs.append, transport=_unparseable), engine)
    sid = _submit(client, _brief(tmp_path))
    jobs[0]()
    body = client.get(f"/api/submissions/{sid}").json()
    assert body["status"] == "refused" and body["program"] is None
    assert body["reason"].startswith("planning escalated: planner_unparseable")
    assert _rows(engine, ProgramSource) == [] and _rows(engine, Run) == []


def test_unexpected_error_is_recorded_as_failed(tmp_path, engine):
    """E14: an exception ends the submission with its reason and a failure class."""
    def _boom(_prompt):
        raise OSError("disk full")

    jobs = []
    client, _ = _signed_in(_app(tmp_path, engine, start=jobs.append, transport=_boom), engine)
    sid = _submit(client, _brief(tmp_path))
    jobs[0]()
    body = client.get(f"/api/submissions/{sid}").json()
    assert (body["status"], body["reason"]) == ("failed", "OSError: disk full")
    [event] = _settled(tmp_path)
    assert event["detail"]["failure_class"] and event["detail"]["classifying_rule"]


def test_server_calls_the_command_line_entry_point_off_the_request(tmp_path, engine, monkeypatch):
    """Scenario 5: the default start answers while `loom.plan run` is still working."""
    release, done, calls = threading.Event(), threading.Event(), []

    def _main(argv, **seams):
        calls.append((argv[:2], threading.current_thread().name))
        release.wait(10)
        print("held back", file=sys.stderr)
        done.set()
        return 1

    monkeypatch.setattr(plan_cli, "main", _main)
    client, _ = _signed_in(_app(tmp_path, engine, start=None), engine)
    sid = _submit(client, _brief(tmp_path))
    assert client.get(f"/api/submissions/{sid}").json()["status"] == "planning"
    [worker] = [t for t in threading.enumerate() if t.name == "brief-submission"]
    release.set()
    worker.join(10)
    assert done.is_set() and calls == [(["run", "--brief"], "brief-submission")]
    assert client.get(f"/api/submissions/{sid}").json()["reason"] == "held back"


@pytest.mark.parametrize("body", [
    b"", b"not json", b"{}", b'{"goal": "g", "surprise": 1}',
    b'{"goal": "  ", "config_answers": {"program": "p", "repo": "r"}}',
    b'{"goal": "g", "config_answers": {"program": "p"}}',
    b'{"goal": "g", "config_answers": {"repo": "r"}}',
    b'{"goal": "g", "config_answers": {"program": "../p", "repo": "r"}}',
    (b'{"goal": "g", "config_answers": {"program": "p", "repo": "r"}, "use_cases": '
     b'[{"id": "a/../b", "actor": "a", "scenario": "s", "expected_outcome": "o"}]}'),
    b'{"goal": "g", "config_answers": {"program": "p", "repo": "r", "user_id": "someone"}}',
])
def test_unusable_brief_is_a_client_error_and_records_nothing(tmp_path, engine, body):
    """E14: refused at the door: no submission row and no planning job."""
    jobs = []
    client, _ = _signed_in(_app(tmp_path, engine, start=jobs.append), engine)
    resp = client.post("/api/submissions", content=body)
    assert resp.status_code == 422 and resp.json()["error"].startswith("invalid brief: ")
    assert jobs == [] and _rows(engine, BriefSubmission) == []


def test_submissions_need_a_session_and_stay_with_their_owner(tmp_path, engine):
    """Tenancy: no session is 401; another user's submission reads as unknown."""
    jobs = []
    app = _app(tmp_path, engine, start=jobs.append)
    owner, _ = _signed_in(app, engine)
    sid = _submit(owner, _brief(tmp_path))
    anonymous = TestClient(app)
    assert anonymous.post("/api/submissions", content=b"{}").status_code == 401
    assert anonymous.get(f"/api/submissions/{sid}").status_code == 401
    other, _ = _signed_in(app, engine, "other")
    assert other.get(f"/api/submissions/{sid}").status_code == 404


def test_server_start_fails_a_submission_interrupted_by_a_restart(tmp_path, engine):
    """E14: only the row still in planning is closed, with a reason that says what to do."""
    with Session(engine) as session:
        session.add(BriefSubmission(submission_id="cut", user_id="u"))
        session.add(BriefSubmission(submission_id="ok", user_id="u",
                                    status=SubmissionStatus.planned, program_id="p"))
        session.commit()
    with TestClient(_app(tmp_path, engine, start=lambda _job: None)):
        rows = {r.submission_id: r for r in _rows(engine, BriefSubmission)}
    assert (rows["cut"].status, rows["cut"].reason) == (
        SubmissionStatus.failed, INTERRUPTED_REASON)
    assert (rows["ok"].status, rows["ok"].program_id) == (SubmissionStatus.planned, "p")


def test_captured_reason_holds_only_the_planning_threads_words(capsys):
    """E14: another server thread's stderr passes through but never joins the reason."""
    tee = StderrTee(sys.stderr)
    other = threading.Thread(target=lambda: tee.write("noise\n"))
    other.start()
    other.join()
    tee.write("planner words\n")
    assert tee.text == "planner words"
    assert capsys.readouterr().err == "noise\nplanner words\n"
