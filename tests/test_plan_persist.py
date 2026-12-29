"""B49b slice 3 — persist an approved ProgramPlan into Plane + issue_edges
(PROGRAM-PLANNER-SPEC.md §6.5). Hermetic: in-tmpdir SQLite + recorded PlaneClient
fixtures replayed through httpx.MockTransport — zero live Plane/network. SIMULATION
nearest matrix row: scenario 5 (wave/DAG composition — the program-planner substrate).
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import httpx
import pytest
from sqlmodel import Session, select

from loom.plan.contracts import DeclaredConstraints, IssueSpec, ProgramBrief, ProgramPlan
from loom.plan.edges import IssueEdge, get_issue_advances, get_program_source
from loom.plan.persist import _project_name, persist_plan
from loom.plane.client import PlaneClient
from loom.storage import init_db, make_engine

pytestmark = pytest.mark.unit

FIXTURES = Path(__file__).parent / "fixtures"
_ISSUE_IDS = [
    "11111111-1111-1111-1111-000000000001",
    "22222222-2222-2222-2222-000000000002",
]


def _fixture(name: str) -> dict:
    """Load a recorded persist fixture. Absence is loud (park, never a live-call
    fallback — success criterion #5)."""
    path = FIXTURES / f"plane_persist_{name}.json"
    if not path.exists():
        raise FileNotFoundError(f"required persist fixture missing: {path}")
    return json.loads(path.read_text())


def _spec(title: str, need: str) -> IssueSpec:
    return IssueSpec(
        title=title, need=need, complexity="standard", model_hint="opus",
        priority="high", labels=[], acceptance=["a1"], estimate_pts=1, scope_tag="s",
    )


def _plan() -> ProgramPlan:
    return ProgramPlan(
        brief=ProgramBrief(goal="Ship the widget", config_answers={"program": "widget-program"}),
        issues=[_spec("first issue", "need text"), _spec("second issue", "need text")],
        edges=[(0, 1)],
    )


def _handler(*, patch_status: int = 200):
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
            if patch_status != 200:
                return httpx.Response(patch_status, json={"detail": "boom"})
            return httpx.Response(patch["status"], json=patch["response"])
        if method == "GET":
            return httpx.Response(get["status"], json=get["response"])
        return httpx.Response(404, json={"error": "unmapped"})

    return h


def _client(handler, captured=None):
    def _h(request):
        if captured is not None:
            captured.append(request)
        return handler(request)

    return PlaneClient(
        base_url="http://plane.test", api_token="k", workspace_slug="acme",
        transport=httpx.MockTransport(_h),
    )


@pytest.fixture
def engine(tmp_path):
    e = make_engine(f"sqlite:///{tmp_path}/persist.db")
    init_db(e)
    return e


def test_creates_issues_and_edges_keyed_by_returned_ids(engine):
    """issue_edges rows are keyed by the Plane issue ids returned from creation, and
    program_id is the created project's id (success criterion #3)."""
    client = _client(_handler())
    result = persist_plan(_plan(), client, engine)

    assert result.issue_ids == _ISSUE_IDS
    assert result.edges_created == 1
    assert result.program_id == _fixture("create_project")["response"]["id"]

    with Session(engine) as s:
        rows = s.exec(select(IssueEdge)).all()
    assert len(rows) == 1
    assert rows[0].program_id == result.program_id
    assert rows[0].from_issue_id == _ISSUE_IDS[0]
    assert rows[0].to_issue_id == _ISSUE_IDS[1]


def test_blocked_by_echo_appended_to_blocked_issue(engine):
    """The blocked issue gets a 'Blocked by: <blocker title>' PATCH; the unblocked
    issue is not echoed (success criterion #4)."""
    captured = []
    client = _client(_handler(), captured)
    persist_plan(_plan(), client, engine)

    patches = [r for r in captured if r.method == "PATCH"]
    assert len(patches) == 1
    assert patches[0].url.path.endswith(f"/issues/{_ISSUE_IDS[1]}/")
    body = json.loads(patches[0].content)
    assert "Blocked by:" in body["description_html"]
    assert "first issue" in body["description_html"]
    assert _ISSUE_IDS[0] not in "".join(p.url.path for p in patches)


def test_echo_failure_warns_but_all_issues_and_edges_persist(engine):
    """A failing echo PATCH yields a ledgered warning while every issue and edge still
    persists (success criterion #4, second clause)."""
    warnings = []
    client = _client(_handler(patch_status=400))
    result = persist_plan(_plan(), client, engine, ledger=warnings.append)

    echo_warnings = [w for w in warnings if w.get("op") == "echo"]
    assert len(echo_warnings) == 1
    assert echo_warnings[0]["issue"] == _ISSUE_IDS[1]
    assert "400" in echo_warnings[0]["error"]

    assert result.issue_ids == _ISSUE_IDS
    assert result.edges_created == 1
    with Session(engine) as s:
        assert len(s.exec(select(IssueEdge)).all()) == 1


def test_get_issue_fixture_reflects_echoed_description(engine):
    """The recorded get_issue fixture round-trips the echoed post-state through the
    real client, exercising the fourth fixture (success criterion #2)."""
    client = _client(_handler())
    result = persist_plan(_plan(), client, engine)
    fetched = client.get_issue(result.program_id, result.issue_ids[1])
    assert "Blocked by:" in fetched.description_html


def test_declared_constraints_survive_persist_byte_identical(engine):
    """B53: an IssueSpec's typed declared_constraints reach the emitted PersistResult
    unchanged, keyed by the created issue id, via orchestrator code (exact equality,
    never prose). SIMULATION scenario 5 (program-planner substrate)."""
    census = DeclaredConstraints(
        file_census=["loom/plan/contracts.py", "loom/plan/persist.py"],
        boundaries=["do not touch feed.py"],
        acceptance_pins=["pytest tests/test_plan_persist.py"],
    )
    first = IssueSpec(
        title="first issue", need="need text", complexity="standard",
        model_hint="opus", priority="high", labels=[], acceptance=["a1"],
        estimate_pts=1, scope_tag="s", declared_constraints=census,
    )
    plan = ProgramPlan(
        brief=ProgramBrief(goal="Ship the widget", config_answers={"program": "widget-program"}),
        issues=[first, _spec("second issue", "need text")],
        edges=[(0, 1)],
    )
    result = persist_plan(plan, _client(_handler()), engine)

    assert result.declared_constraints == {_ISSUE_IDS[0]: census}
    assert result.declared_constraints[_ISSUE_IDS[0]].file_census == census.file_census


def test_no_declared_constraints_emits_empty_map(engine):
    """B53 degenerate: issues declaring no constraints emit an empty map — no spurious
    field noise, existing persist behavior unchanged. SIMULATION scenario 5."""
    result = persist_plan(_plan(), _client(_handler()), engine)
    assert result.declared_constraints == {}


def test_advances_persisted_and_round_trip_exact(engine):
    """loom-issue-advances-typed-mapping: an IssueSpec's typed advances are persisted at
    issue-creation time into the (program_id, issue_id) issue_advances table and read
    back byte-identical, keyed by the created Plane issue id (exact list equality, never
    re-derived from slug). A non-advancing issue has no row -> []. SIMULATION scenario 5."""
    advancing = IssueSpec(
        title="first issue", need="need text", complexity="standard",
        model_hint="opus", priority="high", labels=[], acceptance=["a1"],
        estimate_pts=1, scope_tag="s", advances=["uc-cli-twin", "uc-completion-proof"],
    )
    plan = ProgramPlan(
        brief=ProgramBrief(goal="Ship the widget", config_answers={"program": "widget-program"}),
        issues=[advancing, _spec("second issue", "need text")],
        edges=[(0, 1)],
    )
    result = persist_plan(plan, _client(_handler()), engine)

    with Session(engine) as s:
        assert get_issue_advances(s, result.program_id, _ISSUE_IDS[0]) == [
            "uc-cli-twin", "uc-completion-proof",
        ]
        assert get_issue_advances(s, result.program_id, _ISSUE_IDS[1]) == []


def test_missing_fixture_is_loud_no_live_fallback():
    """An absent fixture raises rather than falling back to a live call (success
    criterion #5)."""
    with pytest.raises(FileNotFoundError):
        _fixture("does_not_exist")


def test_project_name_salted_distinct_for_identical_goal_distinct_slug():
    """SC1/distinct: identical goal text under two distinct real program slugs yields
    distinct project names — the collision the captured Plane 409 flagged. Uses the two
    real captured program slugs. SIMULATION scenario 5."""
    goal = "Program observability"
    a = _project_name("loom-obs-clean", goal)
    b = _project_name("loom-program-observability", goal)
    assert a != b
    assert a.startswith("loom obs clean")
    assert b.startswith("loom program observability")


def test_project_name_idempotent_byte_identical():
    """SC-idempotence: re-deriving from the same slug+goal is byte-identical (pure
    derivation, no timestamp/random). SIMULATION scenario 5."""
    assert _project_name("loom-obs-clean", "Program observability") == _project_name(
        "loom-obs-clean", "Program observability"
    )


def test_project_name_capped_at_60_keeps_slug_prefix():
    """SC1: name capped at 60 and the slug prefix is never trimmed. SIMULATION scenario 5."""
    name = _project_name("loom-obs-clean", "x" * 200)
    assert len(name) <= 60
    assert name.startswith("loom obs clean")


def test_persist_stores_brief_and_repo_read_back_unchanged(engine):
    """persist-program-brief-and-target: persist writes a durable ProgramSource row (target
    repo + full brief JSON) keyed by program_id at persist time; get_program_source reads
    both back unchanged, so a later read needs no re-supplied brief path (success criteria
    #1/#2/#3). SIMULATION scenario 5."""
    brief = ProgramBrief(
        goal="Ship the widget",
        config_answers={"program": "widget-program", "repo": "git@github.com:acme/widget.git"},
    )
    plan = ProgramPlan(
        brief=brief,
        issues=[_spec("first issue", "need text"), _spec("second issue", "need text")],
        edges=[(0, 1)],
    )
    result = persist_plan(plan, _client(_handler()), engine)
    with Session(engine) as s:
        src = get_program_source(s, result.program_id)
    assert src is not None
    assert src.repo == "git@github.com:acme/widget.git"
    assert ProgramBrief.model_validate_json(src.brief_json) == brief


def test_missing_program_slug_raises_before_any_plane_call(engine):
    """SC4: missing/empty program slug raises a loud ValueError naming the 'program'
    field BEFORE any Plane HTTP call — no unsalted fallback. SIMULATION scenario 5."""
    captured = []
    client = _client(_handler(), captured)
    plan = ProgramPlan(
        brief=ProgramBrief(goal="slugless goal"),
        issues=[_spec("first issue", "need text")],
        edges=[],
    )
    with pytest.raises(ValueError, match="program"):
        persist_plan(plan, client, engine)
    assert captured == []


def test_persist_without_repo_ledgers_no_repo_and_still_persists(engine):
    """No-silent-seams: a brief carrying no 'repo' still persists a ProgramSource row (empty
    repo, full brief) and emits exactly one typed no-repo ledger record — never a silent skip
    (success criterion #1). SIMULATION scenario 5."""
    warnings = []
    result = persist_plan(_plan(), _client(_handler()), engine, ledger=warnings.append)
    source_warnings = [w for w in warnings if w.get("op") == "source"]
    assert len(source_warnings) == 1
    assert source_warnings[0]["reason"] == "no-repo"
    with Session(engine) as s:
        src = get_program_source(s, result.program_id)
    assert src is not None
    assert src.repo == ""
    assert ProgramBrief.model_validate_json(src.brief_json).config_answers["program"] == "widget-program"


def test_plane_409_name_taken_fixture_pinned():
    """SC5: the captured Plane 409 body is pinned verbatim; salting makes that collision
    unreachable for two distinct programs sharing a goal. SIMULATION scenario 5."""
    body = json.loads((FIXTURES / "plane_409_name_taken.json").read_text())
    assert body == {"name": "The project name is already taken"}
    goal = "Ship the widget"
    assert _project_name("loom-obs-clean", goal) != _project_name(
        "loom-program-observability", goal
    )
