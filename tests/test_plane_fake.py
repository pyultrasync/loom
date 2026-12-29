"""THE fake honors the recorded v1.4.0 API shapes, and the mapping layer's
issue↔contract codec round-trips. Matrix: S1-2/4/5, E7 (via mapping)."""

import json
from pathlib import Path

import pytest

from loom.core.contracts import ContractError, PlanContract
from loom.plane.mapping import (
    APPROVAL_STATE,
    GATE_STATES,
    gate_state_creates,
    issue_to_plan,
    plan_to_issue,
    transition_allowed,
)
from loom.plane.schemas import (
    IssueUpdate,
    Paginated,
    PlaneAPIError,
    PlaneIssue,
    PlaneProject,
    PlaneState,
    ProjectCreate,
)
from tests.fakes.plane import FakePlane

pytestmark = pytest.mark.unit

RECORDED = Path(__file__).parent / "fakes" / "recorded"


# ── the recorded real responses parse into our schemas (drift pin) ───


def test_recorded_project_parses():
    p = PlaneProject.model_validate(json.loads((RECORDED / "project-create.json").read_text()))
    assert p.identifier == "PROBE"


def test_recorded_states_envelope_parses():
    env = Paginated[PlaneState].model_validate(
        json.loads((RECORDED / "states-list.json").read_text())
    )
    assert env.count == 5
    assert {s.group for s in env.results} == {"backlog", "unstarted", "started", "completed", "cancelled"}


def test_recorded_issue_parses():
    i = PlaneIssue.model_validate(json.loads((RECORDED / "issue-create.json").read_text()))
    assert i.name == "Probe issue" and i.state


# ── server-observed validation rules ─────────────────────────────────


def test_project_name_special_chars_rejected_like_server():
    with pytest.raises(ValueError, match="special characters"):
        ProjectCreate(name="loom-shape-probe", identifier="PROBE")  # the probe that 400'd


def test_fake_error_bodies_match_the_recorded_server(monkeypatch):
    """Red-review #4b: the fake's error shapes must be pinned to RECORDED
    responses, not to itself. Each assertion compares the fake's body to the
    live-captured file — a fabricated shape fails here."""
    fake = FakePlane()

    # 404 unknown project / unknown issue
    recorded_404 = json.loads((RECORDED / "err-404-project.json").read_text())
    with pytest.raises(PlaneAPIError) as e:
        fake.get_project("nope")
    assert e.value.status == 404 and json.loads(e.value.body) == recorded_404

    # 409 duplicate identifier (the server does NOT use 400 here)
    recorded_dup = json.loads((RECORDED / "err-400-duplicate-identifier.json").read_text())
    fake.create_project(ProjectCreate(name="Dup One", identifier="DUP"))
    with pytest.raises(PlaneAPIError) as e:
        fake.create_project(ProjectCreate(name="Dup Two", identifier="DUP"))
    assert e.value.status == 409 and json.loads(e.value.body) == recorded_dup

    # 400 project-name special chars — our schema rejects before the wire,
    # with the same message the server returns
    recorded_name = json.loads((RECORDED / "err-400-project-name.json").read_text())
    with pytest.raises(ValueError, match="special characters"):
        ProjectCreate(name="bad-name!", identifier="BAD")
    assert "special characters" in recorded_name["non_field_errors"][0]


def test_recorded_404_shapes_agree_across_endpoints():
    proj = json.loads((RECORDED / "err-404-project.json").read_text())
    issue = json.loads((RECORDED / "err-404-issue.json").read_text())
    assert proj == issue  # one 404 body → one fake helper is correct


# ── fake lifecycle mirrors the real instance ─────────────────────────


def _project(fake):
    return fake.create_project(ProjectCreate(name="Loom Test", identifier="LOOM"))


def test_new_project_seeds_the_five_default_states():
    fake = FakePlane()
    p = _project(fake)
    env = fake.list_states(p.id)
    assert env.count == 5
    assert {s.name for s in env.results} == {"Backlog", "Todo", "In Progress", "Done", "Cancelled"}


def test_gate_states_installable():
    fake = FakePlane()
    p = _project(fake)
    for sc in gate_state_creates():
        fake.create_state(p.id, sc)
    names = {s.name for s in fake.list_states(p.id).results}
    assert {n for n, _ in GATE_STATES} <= names
    assert APPROVAL_STATE in names


def test_issue_lifecycle_with_subissue_and_state_change():
    fake = FakePlane()
    p = _project(fake)
    plan = PlanContract(slug="alpha", title="Alpha", objective="do alpha", allowed_files=["a.py"])
    parent = fake.create_issue(p.id, plan_to_issue(plan))
    child = fake.create_issue(p.id, plan_to_issue(plan).model_copy(update={"parent": parent.id}))
    assert child.parent == parent.id
    started = next(s for s in fake.list_states(p.id).results if s.group == "started")
    updated = fake.update_issue(p.id, parent.id, IssueUpdate(state=started.id))
    assert updated.state == started.id
    assert fake.events[-1]["event"] == "issue.state_changed"


def test_unknown_state_id_rejected_like_server():
    fake = FakePlane()
    p = _project(fake)
    issue = fake.create_issue(p.id, plan_to_issue(
        PlanContract(slug="s", title="t", objective="o", allowed_files=["x"])))
    with pytest.raises(PlaneAPIError) as e:
        fake.update_issue(p.id, issue.id, IssueUpdate(state="bogus"))
    assert e.value.status == 400


# ── mapping: contract⇄issue codec + gate edges ───────────────────────


def test_plan_issue_roundtrip_preserves_contract_and_ids():
    fake = FakePlane()
    p = _project(fake)
    plan = PlanContract(slug="beta", title="Beta", objective="build beta",
                        allowed_files=["b.py"], forbidden_files=["a.py"])
    issue = fake.create_issue(p.id, plan_to_issue(plan))
    back = issue_to_plan(fake.get_issue(p.id, issue.id))
    assert back.slug == plan.slug and back.allowed_files == plan.allowed_files
    assert back.plane.issue_id == issue.id and back.plane.project_id == p.id


def test_issue_without_contract_fails_loud():
    issue = PlaneIssue(id="i", name="n", description_html="<p>just prose</p>", state="s")
    with pytest.raises(ContractError, match="no loom-contract"):
        issue_to_plan(issue)


def test_roundtrip_survives_hostile_plane_serializer():
    """Red-review #5: the REAL Plane rewrites description_html (entity-escapes
    and drops literal newlines). The fake stores bytes verbatim, so this test
    applies the damage explicitly — otherwise the codec is validated against a
    transport that doesn't exist."""
    import html as _html

    plan = PlanContract(slug="g", title="Gamma", objective='needs "quotes" & <angles>',
                        allowed_files=["a&b.py"])
    created = plan_to_issue(plan)
    damaged = PlaneIssue(
        id="i", name="n", state="s", project="p",
        description_html="<p>" + _html.escape(created.description_html).replace("\n", "<br>") + "</p>",
    )
    assert issue_to_plan(damaged).allowed_files == plan.allowed_files


def test_injected_second_token_still_fails_loud_after_mangling():
    """E7 must survive the new encoding: prose carrying its own token yields
    two tokens → ContractError, even after transport damage."""
    import html as _html

    from loom.core.contracts import embed_contract

    smuggled = embed_contract(PlanContract(slug="evil", title="E", objective="o",
                                           allowed_files=["/etc/passwd"]))
    plan = PlanContract(slug="ok", title="Ok", objective=f"innocent {smuggled}",
                        allowed_files=["a.py"])
    created = plan_to_issue(plan)
    damaged = PlaneIssue(id="i", name="n", state="s", project="p",
                         description_html=_html.escape(created.description_html))
    with pytest.raises(ContractError, match="exactly one"):
        issue_to_plan(damaged)


def test_gate_transitions_are_edges_not_suggestions():
    assert transition_allowed("In Review", "Approved")
    assert transition_allowed("Approved", "Shipped")
    assert not transition_allowed("Scoped", "Shipped")  # no gate-skipping
    assert not transition_allowed("Shipped", "Implementing")  # terminal
    with pytest.raises(ValueError, match="unknown gate state"):
        transition_allowed("Scoped", "Ready For QA")


def test_blocked_can_return_to_approved_for_ship_resume():
    """GRAPH-SPEC §5.2 (red-review round-1 F2): a pause AT SHIP (E8 push denied
    after human approval) records return_state=Approved; without this edge the
    resume would raise at the exact moment the run succeeded."""
    assert transition_allowed("Approved", "Blocked")
    assert transition_allowed("Blocked", "Approved")
    # Shipped stays unreachable from Blocked — a shipped issue is never blocked.
    assert not transition_allowed("Blocked", "Shipped")


def test_escalation_label_is_namespaced_constant():
    """GRAPH-SPEC §3.1: escalation issues are LABEL-marked, never token-marked,
    so contract scans skip them structurally."""
    from loom.plane.mapping import ESCALATION_LABEL
    assert ESCALATION_LABEL == "loom:escalation"


def test_paused_issue_description_still_yields_its_contract():
    """GRAPH-SPEC §5.2 regression (red-review round-2 F1): a pause stores state
    in the DB and adds only a human-readable COMMENT in Plane — the issue
    description is untouched, so issue_to_plan on a paused issue works. This
    pins the invariant that no pause path may embed a second token."""
    plan = PlanContract(slug="paused", title="P", objective="o",
                        allowed_files=["x.py"])
    created = plan_to_issue(plan)
    # The issue as it looks while Blocked: same description, state changed.
    paused = PlaneIssue(id="i", name="n", state="Blocked", project="p",
                        description_html=created.description_html)
    assert issue_to_plan(paused).slug == "paused"


def test_comment_roundtrip_and_recorded_shape(tmp_path):
    """GRAPH-SPEC §3.1/§5.2 comment seam (run loom-95e23864 escalated on its
    absence): the fake round-trips comments and the REAL recorded response
    shape (comment-create.json, live v1.4.0 capture) validates as PlaneComment."""
    import json
    from pathlib import Path

    from loom.plane.schemas import IssueCreate, PlaneComment, ProjectCreate
    from tests.fakes.plane import FakePlane

    fake = FakePlane()
    proj = fake.create_project(ProjectCreate(name="c", identifier="CMT"))
    issue = fake.create_issue(proj.id, IssueCreate(name="i"))
    c = fake.create_comment(proj.id, issue.id, "<p>remedy: re-auth and resume</p>")
    assert c.issue == issue.id
    assert fake.comments[issue.id][0].comment_html == "<p>remedy: re-auth and resume</p>"
    recorded = json.loads(
        (Path(__file__).parent / "fakes" / "recorded" / "comment-create.json").read_text())
    parsed = PlaneComment.model_validate(recorded)
    assert parsed.id and parsed.comment_html and parsed.issue


def test_comment_on_unknown_issue_fails_loud():
    import pytest as _pytest

    from loom.plane.schemas import PlaneAPIError, ProjectCreate
    from tests.fakes.plane import FakePlane

    fake = FakePlane()
    proj = fake.create_project(ProjectCreate(name="c2", identifier="CMT2"))
    with _pytest.raises(PlaneAPIError):
        fake.create_comment(proj.id, "no-such-issue", "<p>x</p>")


def test_empty_string_description_rejected_like_real_plane():
    """Captured (soak run 3): description_html='' -> 400 'Invalid HTML passed';
    omission (None) and '<p></p>' both pass. IssueCreate now omits by default."""
    import pytest as _pytest

    from loom.plane.schemas import IssueCreate, PlaneAPIError, ProjectCreate
    from tests.fakes.plane import FakePlane

    fake = FakePlane()
    proj = fake.create_project(ProjectCreate(name="h", identifier="HTML"))
    assert IssueCreate(name="x").description_html is None  # omit by default
    fake.create_issue(proj.id, IssueCreate(name="ok-none"))
    fake.create_issue(proj.id, IssueCreate(name="ok-p", description_html="<p></p>"))
    with _pytest.raises(PlaneAPIError) as exc:
        fake.create_issue(proj.id, IssueCreate(name="bad", description_html=""))
    assert exc.value.status == 400
