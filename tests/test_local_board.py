"""local-board-backend-wired — LocalBoard persists the work board in loom's own database.

SIMULATION E14 (environment class: a deployment with no Plane still has a typed board)
and the B48 no-silent-seams lens: unknown ids raise a typed PlaneAPIError, never None.
Hermetic: real sqlite file engine in tmp_path, no network."""

import pytest

from loom.local_board import LocalBoard
from loom.plane.schemas import (
    IssueCreate,
    IssueUpdate,
    LabelCreate,
    PlaneAPIError,
    ProjectCreate,
    StateCreate,
)
from loom.storage import init_db, make_engine
from tests.fakes.plane import PlaneClientProtocol

pytestmark = pytest.mark.unit


def _url(tmp_path) -> str:
    return f"sqlite:///{tmp_path / 'loom.db'}"


def _board(tmp_path) -> LocalBoard:
    engine = make_engine(_url(tmp_path))
    init_db(engine)
    return LocalBoard(engine)


def _project(board, ident="PROG"):
    return board.create_project(ProjectCreate(name="Prog", identifier=ident))


def _state_id(board, pid, name):
    return next(s.id for s in board.list_states(pid).results if s.name == name)


def _status(excinfo) -> int:
    return excinfo.value.status


def test_protocol_parity(tmp_path):
    """E14: every public PlaneClientProtocol method is callable on LocalBoard."""
    board = _board(tmp_path)
    names = [n for n in PlaneClientProtocol.__dict__ if not n.startswith("_")]
    assert names
    for name in names:
        assert callable(getattr(board, name, None)), name


def test_fresh_instance_reads_prior_writes(tmp_path):
    """E14: a fresh LocalBoard on the same database reads every prior write."""
    a = _board(tmp_path)
    p = _project(a)
    label = a.create_label(p.id, LabelCreate(name="lane"))
    parent = a.create_issue(p.id, IssueCreate(name="parent", description_html="<p>p</p>"))
    child = a.create_issue(p.id, IssueCreate(name="child", description_html="<p>need</p>",
                                             labels=[label.id], parent=parent.id))
    done = _state_id(a, p.id, "Done")
    a.update_issue(p.id, child.id, IssueUpdate(state=done))
    a.create_comment(p.id, child.id, "<p>shipped</p>")

    b = LocalBoard(make_engine(_url(tmp_path)))
    assert b.get_project(p.id).identifier == "PROG"
    assert [s.group for s in b.list_states(p.id).results] == [
        "backlog", "unstarted", "started", "completed", "cancelled"]
    got = b.get_issue(p.id, child.id)
    assert (got.state, got.parent, got.labels, got.description_html) == (
        done, parent.id, [label.id], "<p>need</p>")
    assert b.list_labels(p.id).count == 1


def test_default_state_is_backlog(tmp_path):
    """E14: an issue created without a state lands in the backlog-group state."""
    board = _board(tmp_path)
    p = _project(board)
    issue = board.create_issue(p.id, IssueCreate(name="n"))
    groups = {s.id: s.group for s in board.list_states(p.id).results}
    assert groups[issue.state] == "backlog"


def test_unknown_ids_raise_404(tmp_path):
    """E14/B48: unknown project/issue ids raise a typed 404, never None."""
    board = _board(tmp_path)
    p = _project(board)
    with pytest.raises(PlaneAPIError) as excinfo:
        board.get_project("missing")
    assert _status(excinfo) == 404
    with pytest.raises(PlaneAPIError) as excinfo:
        board.get_issue(p.id, "missing")
    assert _status(excinfo) == 404
    with pytest.raises(PlaneAPIError) as excinfo:
        board.create_comment(p.id, "missing", "<p>x</p>")
    assert _status(excinfo) == 404


def test_duplicate_identifier_409(tmp_path):
    """E14: a second project with a taken identifier raises 409 (THE fake's code)."""
    board = _board(tmp_path)
    _project(board)
    with pytest.raises(PlaneAPIError) as excinfo:
        _project(board)
    assert _status(excinfo) == 409


def test_invalid_state_400(tmp_path):
    """E14: moving an issue to an unknown state raises 400."""
    board = _board(tmp_path)
    p = _project(board)
    issue = board.create_issue(p.id, IssueCreate(name="n"))
    with pytest.raises(PlaneAPIError) as excinfo:
        board.update_issue(p.id, issue.id, IssueUpdate(state="not-a-state"))
    assert _status(excinfo) == 400


def test_fake_parity_400s(tmp_path):
    """E14: the fake's 400s hold — blank state color, empty description, foreign label."""
    board = _board(tmp_path)
    p = _project(board)
    with pytest.raises(PlaneAPIError) as excinfo:
        board.create_state(p.id, StateCreate(name="Review", group="started", color=""))
    assert _status(excinfo) == 400
    with pytest.raises(PlaneAPIError) as excinfo:
        board.create_issue(p.id, IssueCreate(name="n", description_html=""))
    assert _status(excinfo) == 400
    with pytest.raises(PlaneAPIError) as excinfo:
        board.create_issue(p.id, IssueCreate(name="n", labels=["not-a-label"]))
    assert _status(excinfo) == 400


def test_delete_project_cascades(tmp_path):
    """E14: deleting a project removes it and its issues (both then 404)."""
    board = _board(tmp_path)
    p = _project(board)
    issue = board.create_issue(p.id, IssueCreate(name="n"))
    board.delete_project(p.id)
    with pytest.raises(PlaneAPIError) as excinfo:
        board.get_project(p.id)
    assert _status(excinfo) == 404
    with pytest.raises(PlaneAPIError) as excinfo:
        board.get_issue(p.id, issue.id)
    assert _status(excinfo) == 404


def test_list_webhooks_empty(tmp_path):
    """E14: the local board has no webhook registrations."""
    assert _board(tmp_path).list_webhooks().count == 0
