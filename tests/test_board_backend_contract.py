"""Shared board-backend contract suite — every backend param must pass every test.

Matrix: S1 (program persist/read-back/state walk), E7. Locks THE Plane fake
(tests/fakes/plane.py) as it behaves today; adding a backend = one new entry in
_BACKENDS + one branch in the board fixture, no copied test bodies.
"""

import html
import re

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from loom.config import reset_config
from loom.local_board import LocalBoard
from loom.plan.contracts import IssueSpec, ProgramBrief, ProgramPlan, UseCase
from loom.plan.execute_bindings import runner_launch
from loom.plan.executor import program_tick_drive
from loom.plan.persist import persist_plan
from loom.plane.schemas import IssueCreate, IssueUpdate, PlaneAPIError, ProjectCreate
from loom.server.sessions import SESSION_COOKIE
from loom.server.ui import register_ui
from loom.storage import Run, RunStatus, init_db, make_engine
from tests.fakes.plane import FakePlane
from tests.test_run_page_approve_button import _user

pytestmark = pytest.mark.unit

_BACKENDS = ("plane_fake", "local")


@pytest.fixture(params=_BACKENDS)
def board(request, tmp_path):
    if request.param == "plane_fake":
        return FakePlane()
    if request.param == "local":
        engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
        init_db(engine)
        return LocalBoard(engine)
    raise AssertionError(f"unknown board backend {request.param!r}")


def _program(board, name="Contract Program", ident="CTRP"):
    return board.create_project(ProjectCreate(name=name, identifier=ident))


def _state_id(board, pid, name):
    matches = [s.id for s in board.list_states(pid).results if s.name == name]
    assert matches, f"state {name!r} not found"
    return matches[0]


def _group_of(board, pid):
    return {s.id: s.group for s in board.list_states(pid).results}


def _nodes_by_group(board, pid, ids):
    group_of = _group_of(board, pid)
    grouped: dict[str, list[str]] = {}
    for i in ids:
        grouped.setdefault(group_of[board.get_issue(pid, i).state], []).append(i)
    return {g: sorted(members) for g, members in grouped.items()}


def _node(board, pid, name):
    return board.create_issue(pid, IssueCreate(name=name, description_html="<p>need</p>"))


def test_program_create_and_read_back(board):
    """S1: a created program reads back with the same id/name/identifier."""
    p = _program(board)
    got = board.get_project(p.id)
    assert (got.id, got.name, got.identifier) == (p.id, "Contract Program", "CTRP")


def test_program_seeds_board_states(board):
    """S1: a new program is seeded with the five default board states."""
    p = _program(board)
    states = board.list_states(p.id).results
    assert {(s.name, s.group) for s in states} == {
        ("Backlog", "backlog"),
        ("Todo", "unstarted"),
        ("In Progress", "started"),
        ("Done", "completed"),
        ("Cancelled", "cancelled"),
    }
    assert [s.name for s in states].count("Done") == 1
    assert [s.name for s in states].count("Cancelled") == 1


def test_nodes_persist_and_read_back(board):
    """S1: created nodes read back with name, description, project and backlog state."""
    p = _program(board)
    group_of = _group_of(board, p.id)
    for name in ("node-a", "node-b"):
        created = _node(board, p.id, name)
        got = board.get_issue(p.id, created.id)
        assert got.name == name
        assert got.description_html == "<p>need</p>"
        assert got.project == p.id
        assert group_of[got.state] == "backlog"


def test_node_description_update_preserves_state(board):
    """S1: a description-only update leaves the node's state untouched."""
    p = _program(board)
    n = _node(board, p.id, "node-a")
    board.update_issue(p.id, n.id, IssueUpdate(description_html="<p>echo</p>"))
    got = board.get_issue(p.id, n.id)
    assert got.description_html == "<p>echo</p>"
    assert got.state == n.state


def test_node_state_walk_to_done(board):
    """S1: a node walks Todo -> In Progress -> Done by state id."""
    p = _program(board)
    n = _node(board, p.id, "node-a")
    for name in ("Todo", "In Progress", "Done"):
        sid = _state_id(board, p.id, name)
        board.update_issue(p.id, n.id, IssueUpdate(state=sid))
        assert board.get_issue(p.id, n.id).state == sid
    assert _group_of(board, p.id)[board.get_issue(p.id, n.id).state] == "completed"


def test_list_nodes_by_state(board):
    """S1: nodes group by state via list_states + get_issue per known id."""
    p = _program(board)
    a, b, c = (_node(board, p.id, f"node-{x}").id for x in "abc")
    board.update_issue(p.id, a, IssueUpdate(state=_state_id(board, p.id, "Done")))
    board.update_issue(p.id, b, IssueUpdate(state=_state_id(board, p.id, "In Progress")))
    assert _nodes_by_group(board, p.id, [a, b, c]) == {
        "completed": [a],
        "started": [b],
        "backlog": [c],
    }


def test_unknown_node_read_is_loud(board):
    """S1, E7: reading an unknown node raises a typed 404."""
    p = _program(board)
    with pytest.raises(PlaneAPIError) as excinfo:
        board.get_issue(p.id, "missing")
    assert excinfo.value.status == 404


def test_unknown_state_move_is_loud(board):
    """S1, E7: moving a node to an unknown state raises a typed 400 and changes nothing."""
    p = _program(board)
    n = _node(board, p.id, "node-a")
    with pytest.raises(PlaneAPIError) as excinfo:
        board.update_issue(p.id, n.id, IssueUpdate(state="not-a-state"))
    assert excinfo.value.status == 400
    assert board.get_issue(p.id, n.id).state == n.state


@pytest.fixture
def launched(board, tmp_path, monkeypatch):
    """Persist a one-issue program, launch it, and return the (stored, displayed) need."""
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "ck.sqlite"))
    monkeypatch.setenv("LOOM_PROGRAM_LEASE_DIR", str(tmp_path / "leases"))
    monkeypatch.setenv("BOARD_COMMENTS_ON_PAGES", "false")
    reset_config()
    engine = make_engine(f"sqlite:///{tmp_path / 'runs.db'}")
    init_db(engine)
    owner_id, token = _user(engine, "owner")
    repo_url = "https://github.com/o/r"

    def fake_create_run(engine, _runner, *, user_id, repo_url, need, now,
                        program_id=None, plane_issue_id=None, brief=None):
        with Session(engine) as session:
            run = Run(user_id=user_id, repo_url=repo_url, need=need, status=RunStatus.done,
                      program_id=program_id, plane_issue_id=plane_issue_id)
            session.add(run)
            session.commit()
            return run.run_id

    def go(need, acceptance):
        plan = ProgramPlan(
            brief=ProgramBrief(
                goal="round trip",
                config_answers={"program": "p", "repo": repo_url, "user_id": owner_id},
                use_cases=[UseCase(id="uc-a", actor="a", scenario="s", expected_outcome="o")]),
            issues=[IssueSpec(
                title="A", need=need, acceptance=[acceptance], complexity="mechanical",
                model_hint="haiku", priority="none", estimate_pts=1, scope_tag="s",
                advances=["uc-a"])])
        pid = persist_plan(plan, board, engine).program_id
        program_tick_drive(engine, board, pid, launch=runner_launch(
            engine, None, user_id=owner_id, repo_url=repo_url, now=lambda: 0.0,
            program_id=pid, poll_status=lambda _rid: RunStatus.done, sleep=lambda _s: None,
            create_run=fake_create_run, emit_prefix=lambda _r: None))
        with Session(engine) as session:
            run = session.exec(select(Run)).one()
            run_id, stored = run.run_id, run.need
        app = FastAPI()
        register_ui(app, engine=engine, events_path=tmp_path / "events.jsonl")
        client = TestClient(app)
        client.cookies.set(SESSION_COOKIE, token)
        response = client.get(f"/runs/{run_id}")
        assert response.status_code == 200
        shown = re.search(r"<p>need:</p>\s*<pre>(.*?)</pre>", response.text, re.DOTALL)
        assert shown, "the run page shows no need"
        return stored, html.unescape(shown.group(1))

    yield go
    monkeypatch.undo()
    reset_config()


def test_need_and_acceptance_reach_builder_and_page_unchanged(launched):
    """S1: `<version>` and `a < b` reach the builder's need and the run page as written."""
    need = "run catalogd <version> if a < b"
    for text in launched(need, "prints <version> when a < b"):
        assert need in text
        assert "acceptance: prints <version> when a < b" in text
        assert "&lt;" not in text
        assert "&gt;" not in text


def test_literal_entity_and_tag_text_is_decoded_once(launched):
    """S1: text that itself spells an entity or a known tag is decoded exactly once."""
    for text in launched("write &lt; not <code>", "keeps &amp;lt; and <p>"):
        assert "write &lt; not <code>" in text
        assert "acceptance: keeps &amp;lt; and <p>" in text
