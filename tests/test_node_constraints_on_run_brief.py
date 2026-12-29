"""node-constraints-on-run-brief — a program node's persisted DeclaredConstraints
(issue_declared_constraints row) reach the run's RunBrief verbatim via runner_launch.

Hermetic: in-tmpdir SQLite + recorded PlaneClient fixtures replayed through
httpx.MockTransport, injected create_run/poll/sleep/emit seams — zero network.
SIMULATION matrix: E-NCRB-1..E-NCRB-5.
"""

from __future__ import annotations

import copy
import json
import uuid
from pathlib import Path

import httpx
import pydantic
import pytest
from sqlmodel import Session

from loom.plan.contracts import DeclaredConstraints, IssueSpec, ProgramBrief, ProgramPlan, RunBrief
from loom.plan.edges import Edge, IssueDeclaredConstraints, add_edge, get_issue_declared_constraints
from loom.plan.execute_bindings import runner_launch
from loom.plan.persist import persist_plan
from loom.plane.client import PlaneClient
from loom.storage import RunStatus, init_db, make_engine

pytestmark = pytest.mark.unit

FIXTURES = Path(__file__).parent / "fixtures"
_ISSUE_IDS = [
    "11111111-1111-1111-1111-000000000001",
    "22222222-2222-2222-2222-000000000002",
]
_REPO_URL = "https://github.com/acme/widget"


def _fixture(name: str) -> dict:
    path = FIXTURES / f"plane_persist_{name}.json"
    if not path.exists():
        raise FileNotFoundError(f"required persist fixture missing: {path}")
    return json.loads(path.read_text())


def _handler():
    proj = _fixture("create_project")
    issue = _fixture("create_issue")
    patch = _fixture("update_description")
    get = _fixture("get_issue")
    counter = {"i": 0}

    def h(request):
        path, method = request.url.path, request.method
        if method == "POST" and path.endswith("/projects/"):
            return httpx.Response(proj["status"], json=proj["response"])
        if method == "POST" and path.endswith("/issues/"):
            body = copy.deepcopy(issue["response"])
            body["id"] = _ISSUE_IDS[counter["i"]]
            counter["i"] += 1
            return httpx.Response(issue["status"], json=body)
        if method == "PATCH":
            return httpx.Response(patch["status"], json=patch["response"])
        if method == "GET":
            return httpx.Response(get["status"], json=get["response"])
        return httpx.Response(404, json={"error": "unmapped"})

    return h


def _client():
    return PlaneClient(
        base_url="http://plane.test", api_token="k", workspace_slug="acme",
        transport=httpx.MockTransport(_handler()),
    )


def _spec(title: str, constraints: DeclaredConstraints | None = None) -> IssueSpec:
    return IssueSpec(
        title=title, need="need text", complexity="standard", model_hint="opus",
        priority="high", labels=[], acceptance=["a1"], estimate_pts=1, scope_tag="s",
        declared_constraints=constraints or DeclaredConstraints(),
    )


_DECLARED = DeclaredConstraints(
    file_census=[
        {"path": "loom/b.py", "mode": "create"},
        {"path": "loom/a.py", "mode": "read-or-exists"},
        "tests/test_z.py",
    ],
    boundaries=["no edits under loom/core/", "keep CLI output byte-identical"],
)


def _plan() -> ProgramPlan:
    return ProgramPlan(
        brief=ProgramBrief(goal="Ship the widget", config_answers={"program": "widget-program"}),
        issues=[_spec("first issue", _DECLARED), _spec("second issue")],
        edges=[(0, 1)],
    )


@pytest.fixture
def engine(tmp_path):
    e = make_engine(f"sqlite:///{tmp_path}/ncrb.db")
    init_db(e)
    return e


class _Launcher:
    """runner_launch wired with every seam injected; records the brief create_run
    receives and every undeclared-constraints emission."""

    def __init__(self, engine, program_id: str):
        self.events: list[str] = []
        self.captured: dict = {}
        self.launch = runner_launch(
            engine, None,
            user_id="u",
            repo_url=_REPO_URL,
            now=lambda: 0.0,
            program_id=program_id,
            poll_status=lambda _r: RunStatus.done,
            sleep=lambda _s: None,
            run_brief=RunBrief(program="widget-program"),
            create_run=self._create_run,
            emit_prefix=lambda _r: None,
            emit_constraints_undeclared=self.events.append,
        )

    def _create_run(
        self, engine, runner, *, user_id, repo_url, need, now,
        program_id=None, plane_issue_id=None, brief=None,
    ):
        self.captured["brief"] = brief
        return "fixed-run-id"


def test_declared_constraints_reach_brief_exact(engine):
    """E-NCRB-1: a persisted node's declared file census + boundaries are copied onto
    its RunBrief verbatim (exact list equality: order and length), no undeclared event
    fires, and the brief round-trips through model_dump/model_validate."""
    plan = _plan()
    result = persist_plan(plan, _client(), engine)
    spec = plan.issues[0]

    launcher = _Launcher(engine, result.program_id)
    out = launcher.launch(_ISSUE_IDS[0], "first issue", "<p>need</p>")

    assert out.success is True
    brief = launcher.captured["brief"]
    assert brief.declared_file_census == spec.declared_constraints.file_census
    assert brief.declared_boundaries == spec.declared_constraints.boundaries
    assert launcher.events == []
    assert RunBrief.model_validate(brief.model_dump()) == brief


def test_undeclared_node_empty_and_event(engine):
    """E-NCRB-2: a node with default constraints has no row; its brief fields stay
    empty (never derived) and exactly one undeclared event names the issue."""
    result = persist_plan(_plan(), _client(), engine)
    with Session(engine) as s:
        assert get_issue_declared_constraints(s, result.program_id, _ISSUE_IDS[1]) is None

    launcher = _Launcher(engine, result.program_id)
    launcher.launch(_ISSUE_IDS[1], "second issue", "<p>need</p>")

    brief = launcher.captured["brief"]
    assert brief.declared_file_census == []
    assert brief.declared_boundaries == []
    assert launcher.events == [_ISSUE_IDS[1]]


def test_pre_change_program_without_row_still_launches(engine):
    """E-NCRB-3: a program seeded before this change (edges only, no constraints row)
    still launches successfully with empty fields and one undeclared event."""
    program_id = uuid.uuid4().hex
    issue_a, issue_b = uuid.uuid4().hex, uuid.uuid4().hex
    with Session(engine) as s:
        add_edge(s, Edge(program_id=program_id, from_issue_id=issue_a, to_issue_id=issue_b))

    launcher = _Launcher(engine, program_id)
    out = launcher.launch(issue_a, "legacy issue", "<p>need</p>")

    assert out.success is True
    brief = launcher.captured["brief"]
    assert brief.declared_file_census == []
    assert brief.declared_boundaries == []
    assert launcher.events == [issue_a]


def test_legacy_brief_dict_validates():
    """E-NCRB-4: a persisted brief dict predating the new fields validates with both
    fields empty (additive/optional)."""
    brief = RunBrief.model_validate({"program": "p", "use_cases": [], "program_downstream": []})
    assert brief.declared_file_census == []
    assert brief.declared_boundaries == []


def test_malformed_row_surfaces(engine):
    """E-NCRB-5: a malformed issue_declared_constraints row raises ValidationError at
    launch (never swallowed into empty fields) and create_run is never called."""
    program_id, issue_id = uuid.uuid4().hex, uuid.uuid4().hex
    with Session(engine) as s:
        s.add(IssueDeclaredConstraints(
            program_id=program_id, issue_id=issue_id, constraints={"bogus": 1}))
        s.commit()

    launcher = _Launcher(engine, program_id)
    with pytest.raises(pydantic.ValidationError):
        launcher.launch(issue_id, "bad issue", "<p>need</p>")
    assert "brief" not in launcher.captured
