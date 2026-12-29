"""B49b slice 3 — read-side launch-ready projection (PROGRAM-PLANNER-SPEC.md §6.5).

SIMULATION nearest matrix row: scenario 5 (wave/DAG composition) — the derived
drive queue the deterministic scheduler (B49c) will read. Hermetic: in-tmpdir
SQLite for the loom-owned ``issue_edges`` rows, THE Plane fake (recorded-pinned)
for issue states, no network, no live Plane.
"""

from __future__ import annotations

import pytest
from sqlmodel import Session

from loom.plan.edges import Edge, add_edge
from loom.plan.projection import launch_ready, ready_order
from loom.plane.schemas import IssueCreate, IssueUpdate, ProjectCreate
from loom.storage import init_db, make_engine
from tests.fakes.plane import FakePlane

pytestmark = pytest.mark.unit


@pytest.fixture
def engine(tmp_path):
    e = make_engine(f"sqlite:///{tmp_path}/proj.db")
    init_db(e)
    return e


def _groups(fake, project_id):
    return {s.group: s.id for s in fake.list_states(project_id).results}


def _seed_project(fake):
    project = fake.create_project(ProjectCreate(name="Prog One", identifier="PROG1"))
    return project.id, _groups(fake, project.id)


def _issue(fake, project_id, name, state_id):
    return fake.create_issue(
        project_id, IssueCreate(name=name, description_html="<p>x</p>", state=state_id)
    ).id


def _add_blocks(engine, program_id, frm, to):
    with Session(engine) as s:
        add_edge(s, Edge(program_id=program_id, from_issue_id=frm, to_issue_id=to))


def test_pure_ready_order_is_deterministic():
    """§6.5 — ready_order is pure over (edges, done set) with deterministic layer
    order on a fixed diamond graph (a blocks b,c; b,c block d)."""
    edges = [
        Edge(program_id="p", from_issue_id="a", to_issue_id="b"),
        Edge(program_id="p", from_issue_id="a", to_issue_id="c"),
        Edge(program_id="p", from_issue_id="b", to_issue_id="d"),
        Edge(program_id="p", from_issue_id="c", to_issue_id="d"),
    ]
    assert ready_order(edges, set()) == ["a"]
    assert ready_order(edges, {"a"}) == ["b", "c"]
    assert ready_order(edges, {"a", "b", "c"}) == ["d"]


def test_no_unsatisfied_blocker_is_ready(engine):
    """§6.5 'no edges (all issues ready)' — an issue with no unsatisfied blocker is
    returned; the blocked issue is excluded while its blocker is not done."""
    fake = FakePlane()
    project_id, groups = _seed_project(fake)
    a = _issue(fake, project_id, "a", groups["unstarted"])
    b = _issue(fake, project_id, "b", groups["unstarted"])
    _add_blocks(engine, "prog", a, b)
    assert launch_ready(engine, "prog", fake, project_id) == [a]


def test_blocked_becomes_ready_when_blocker_done(engine):
    """§6.5 — a blocked issue is excluded until its blocker reaches the 'completed'
    (done) state, then becomes ready; the now-done blocker drops out."""
    fake = FakePlane()
    project_id, groups = _seed_project(fake)
    a = _issue(fake, project_id, "a", groups["unstarted"])
    b = _issue(fake, project_id, "b", groups["unstarted"])
    _add_blocks(engine, "prog", a, b)
    assert launch_ready(engine, "prog", fake, project_id) == [a]
    fake.update_issue(project_id, a, IssueUpdate(state=groups["completed"]))
    assert launch_ready(engine, "prog", fake, project_id) == [b]
