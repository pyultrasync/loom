"""The real httpx Plane client honors PlaneClientProtocol and the recorded
v1.4.0 shapes, mapping every non-2xx to PlaneAPIError(status, body). No live
network — an httpx.MockTransport is the only seam. Matrix: S1-2/4/5, E7."""

import json
from pathlib import Path

import httpx
import pytest

from loom.plane.client import PlaneClient
from loom.plane.schemas import (
    IssueCreate,
    IssueUpdate,
    Paginated,
    PlaneAPIError,
    PlaneIssue,
    PlaneProject,
    ProjectCreate,
)
from tests.fakes.plane import PlaneClientProtocol

pytestmark = pytest.mark.unit

RECORDED = Path(__file__).parent / "fakes" / "recorded"
FIXTURES = Path(__file__).parent / "fixtures"

_PROTOCOL_METHODS = (
    "create_project", "get_project", "delete_project", "list_states",
    "create_state", "create_issue", "get_issue", "update_issue",
)


def _client(handler, captured=None):
    def _h(request):
        if captured is not None:
            captured.append(request)
        return handler(request)
    return PlaneClient(
        base_url="http://plane.test",
        api_token="secret-key",
        workspace_slug="acme",
        transport=httpx.MockTransport(_h),
    )


def test_satisfies_plane_client_protocol():
    for name in _PROTOCOL_METHODS:
        assert callable(getattr(PlaneClient, name))
    client: PlaneClientProtocol = _client(lambda r: httpx.Response(200, json={}))
    assert client is not None


def test_recorded_project_parses_and_url_and_header():
    body = (RECORDED / "project-create.json").read_bytes()
    captured = []
    c = _client(lambda r: httpx.Response(200, content=body), captured)
    p = c.create_project(ProjectCreate(name="Loom Test", identifier="LOOM"))
    assert isinstance(p, PlaneProject) and p.identifier == "PROBE"
    req = captured[0]
    assert req.method == "POST"
    assert req.url.path == "/api/v1/workspaces/acme/projects/"
    assert req.headers["X-API-Key"] == "secret-key"


def test_recorded_states_envelope_parses_through_return_type():
    body = (RECORDED / "states-list.json").read_bytes()
    c = _client(lambda r: httpx.Response(200, content=body))
    env = c.list_states("PID")
    assert isinstance(env, Paginated) and env.count == 5


def test_recorded_issue_parses_through_return_type():
    body = (RECORDED / "issue-create.json").read_bytes()
    c = _client(lambda r: httpx.Response(200, content=body))
    i = c.create_issue("PID", IssueCreate(name="Probe issue"))
    assert isinstance(i, PlaneIssue) and i.name == "Probe issue"


def test_429_rate_limit_carries_status_and_retry_after():
    body = b'{"error_code":5900,"error_message":"RATE_LIMIT_EXCEEDED"}'
    c = _client(lambda r: httpx.Response(429, content=body, headers={"Retry-After": "30"}))
    with pytest.raises(PlaneAPIError) as e:
        c.get_project("nope")
    assert e.value.status == 429
    assert e.value.retry_after == 30


def test_429_without_retry_after_header_yields_none():
    c = _client(lambda r: httpx.Response(429, content=b"{}"))
    with pytest.raises(PlaneAPIError) as e:
        c.get_project("nope")
    assert e.value.status == 429
    assert e.value.retry_after is None


def test_404_body_maps_to_plane_api_error():
    body = (RECORDED / "err-404-project.json").read_bytes()
    c = _client(lambda r: httpx.Response(404, content=body))
    with pytest.raises(PlaneAPIError) as e:
        c.get_project("nope")
    assert e.value.status == 404
    assert json.loads(e.value.body) == json.loads(body)


def test_409_duplicate_identifier_maps_to_plane_api_error():
    body = (RECORDED / "err-400-duplicate-identifier.json").read_bytes()
    c = _client(lambda r: httpx.Response(409, content=body))
    with pytest.raises(PlaneAPIError) as e:
        c.create_project(ProjectCreate(name="Dup", identifier="DUP"))
    assert e.value.status == 409
    assert json.loads(e.value.body) == json.loads(body)


def test_create_comment_parses_recorded_shape():
    """POST .../comments/ against the RECORDED live response (comment-create.json)."""
    import json

    body = (RECORDED / "comment-create.json").read_bytes()
    captured = []
    c = _client(lambda r: httpx.Response(201, content=body), captured)
    comment = c.create_comment("proj-1", "issue-1", "<p>drift report</p>")
    recorded = json.loads(body)
    assert comment.id == recorded["id"]
    assert comment.issue == recorded["issue"]
    req = captured[0]
    assert req.method == "POST"
    assert req.url.path.endswith("/projects/proj-1/issues/issue-1/comments/")
    assert json.loads(req.content) == {"comment_html": "<p>drift report</p>"}


def test_update_issue_explicit_none_emits_null():
    """B19: a field explicitly set to None serializes as null so the server
    clears it. Matrix: S1-2/4/5, E7."""
    captured = []
    c = _client(
        lambda r: httpx.Response(200, json={"id": "i1", "name": "n", "state": "s1"}),
        captured,
    )
    c.update_issue("PID", "IID", IssueUpdate(name="n", parent=None))
    body = json.loads(captured[0].content)
    assert body["parent"] is None
    assert body["name"] == "n"


def test_update_issue_unset_field_omitted():
    """B19: a field left unset is omitted entirely (leave-alone != clear).
    Matrix: S1-2/4/5, E7."""
    captured = []
    c = _client(
        lambda r: httpx.Response(200, json={"id": "i1", "name": "n", "state": "s1"}),
        captured,
    )
    c.update_issue("PID", "IID", IssueUpdate(name="n"))
    body = json.loads(captured[0].content)
    assert body == {"name": "n"}
    assert "parent" not in body and "state" not in body


def test_list_states_paginates_until_flag_false():
    """B19: list endpoints iterate until next_page_results is false, passing the
    returned next_cursor back as the cursor param. Pages derived from the
    states-list.json capture. Matrix: S1-2/4/5, E7."""
    page1 = (FIXTURES / "plane_list_page_nonfinal.json").read_bytes()
    page2 = (FIXTURES / "plane_list_page_final.json").read_bytes()
    captured = []
    c = _client(
        lambda r: httpx.Response(200, content=page2 if "cursor" in r.url.params else page1),
        captured,
    )
    env = c.list_states("PID")
    assert [s.name for s in env.results] == [
        "Backlog", "Todo", "In Progress", "Done", "Cancelled"
    ]
    assert env.count == 5
    assert len(captured) == 2
    assert "cursor" not in captured[0].url.params
    assert captured[1].url.params["cursor"] == "1000:1:0"


def test_list_states_single_page_issues_no_second_request():
    """B19 degenerate: a final page (next_page_results=false) stops after one
    request. Matrix: S1-2/4/5, E7."""
    body = (RECORDED / "states-list.json").read_bytes()
    captured = []
    c = _client(lambda r: httpx.Response(200, content=body), captured)
    env = c.list_states("PID")
    assert env.count == 5
    assert len(captured) == 1
    assert "cursor" not in captured[0].url.params
