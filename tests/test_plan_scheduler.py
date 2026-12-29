"""B49c stage 5 — deterministic admission scheduler (PROGRAM-PLANNER-SPEC.md §6.5).

SIMULATION nearest matrix row: scenario 5 (wave/DAG composition) — the admission
decision layer over the shipped launch-ready projection. Hermetic: in-tmpdir SQLite
for the loom-owned ``issue_edges`` rows, THE Plane fake for issue states, no network,
no live Plane, no run-spawning (the scheduler only decides).
"""

from __future__ import annotations

import pytest
from sqlmodel import Session

from loom.core.events import event_scheduler_empty_universe
from loom.plan.edges import Edge, add_edge, set_issue_advances
from loom.plan.scheduler import AdmissionDecision, decide, next_admissible
from loom.plane.schemas import IssueCreate, ProjectCreate
from loom.storage import init_db, make_engine
from tests.fakes.plane import FakePlane

pytestmark = pytest.mark.unit


@pytest.fixture
def engine(tmp_path):
    e = make_engine(f"sqlite:///{tmp_path}/sched.db")
    init_db(e)
    return e


def _groups(fake, project_id):
    return {s.group: s.id for s in fake.list_states(project_id).results}


def _seed_project(fake):
    project = fake.create_project(ProjectCreate(name="Prog", identifier="PROG"))
    return project.id, _groups(fake, project.id)


def _issue(fake, project_id, name, state_id):
    return fake.create_issue(
        project_id, IssueCreate(name=name, description_html="<p>x</p>", state=state_id)
    ).id


def _add_blocks(engine, program_id, frm, to):
    with Session(engine) as s:
        add_edge(s, Edge(program_id=program_id, from_issue_id=frm, to_issue_id=to))


def test_diamond_dag_mixed_states(engine):
    """§6.5 — diamond a→{b,c}→d with a done, b running (started), c/d unstarted:
    the sole ready-and-not-running issue (c) is admitted; d is held blocked-by its
    two undone blockers; the done blocker a and the running b are neither admitted
    nor held (a running issue is not 'launchable NOW')."""
    fake = FakePlane()
    project_id, g = _seed_project(fake)  # project id == program id (persist.py)
    a = _issue(fake, project_id, "a", g["completed"])
    b = _issue(fake, project_id, "b", g["started"])
    c = _issue(fake, project_id, "c", g["unstarted"])
    d = _issue(fake, project_id, "d", g["unstarted"])
    for frm, to in ((a, b), (a, c), (b, d), (c, d)):
        _add_blocks(engine, project_id, frm, to)

    assert next_admissible(engine, project_id, fake, project_id, max_parallel=5) == [c]
    dec = decide(engine, project_id, fake, project_id, max_parallel=5)
    assert dec.admitted == [c]
    held = {h.issue_id: h.reason for h in dec.held}
    assert held == {d: f"blocked-by {', '.join(sorted([b, c]))}"}


def test_parallel_cap_holds_excess_ready(engine):
    """§6.5 — three roots a,b,c all block sink d, all unstarted, none running: with
    max_parallel=2 exactly two roots are admitted and the third is held 'parallel
    cap'; d stays held blocked-by its three blockers."""
    fake = FakePlane()
    project_id, g = _seed_project(fake)
    a = _issue(fake, project_id, "a", g["unstarted"])
    b = _issue(fake, project_id, "b", g["unstarted"])
    c = _issue(fake, project_id, "c", g["unstarted"])
    d = _issue(fake, project_id, "d", g["unstarted"])
    roots = {a, b, c}
    for frm in roots:
        _add_blocks(engine, project_id, frm, d)

    dec = decide(engine, project_id, fake, project_id, max_parallel=2)
    assert len(dec.admitted) == 2
    assert set(dec.admitted) <= roots
    capped = [h for h in dec.held if h.reason == "parallel cap"]
    assert len(capped) == 1
    assert capped[0].issue_id in roots - set(dec.admitted)
    blocked = [h for h in dec.held if h.reason.startswith("blocked-by")]
    assert [h.issue_id for h in blocked] == [d]
    assert next_admissible(
        engine, project_id, fake, project_id, max_parallel=2
    ) == dec.admitted


def test_budget_denied_holds_everything(engine):
    """§6.5 — a falsy budget_check() holds the whole program: nothing admitted and
    every not-done, not-running issue held with reason 'budget'."""
    fake = FakePlane()
    project_id, g = _seed_project(fake)
    a = _issue(fake, project_id, "a", g["unstarted"])
    b = _issue(fake, project_id, "b", g["unstarted"])
    _add_blocks(engine, project_id, a, b)

    dec = decide(
        engine, project_id, fake, project_id, max_parallel=5, budget_check=lambda: False
    )
    assert dec.admitted == []
    assert {h.reason for h in dec.held} == {"budget"}
    assert {h.issue_id for h in dec.held} == {a, b}
    assert next_admissible(
        engine, project_id, fake, project_id, max_parallel=5, budget_check=lambda: False
    ) == []


class _RecLedger:
    def __init__(self):
        self.events = []
    def append(self, **kw):
        self.events.append(kw)


def test_edgeless_single_issue_launches(engine):
    """scheduler-full-issue-universe (SIMULATION scenario 5) — a one-issue program with
    NO edges: the sole persisted issue (issue_advances row, no issue_edges row) is a
    root and is admitted."""
    fake = FakePlane()
    project_id, g = _seed_project(fake)
    a = _issue(fake, project_id, "a", g["unstarted"])
    with Session(engine) as s:
        set_issue_advances(s, program_id=project_id, issue_id=a, advances=[])
    assert next_admissible(engine, project_id, fake, project_id, max_parallel=5) == [a]


def test_edgeless_issue_launches_alongside_edge_nodes(engine):
    """scheduler-full-issue-universe (SIMULATION scenario 5) — a->b edge plus an edgeless
    independent issue z, all persisted: edge root a AND edgeless z are both admitted; b
    stays held blocked-by a."""
    fake = FakePlane()
    project_id, g = _seed_project(fake)
    a = _issue(fake, project_id, "a", g["unstarted"])
    b = _issue(fake, project_id, "b", g["unstarted"])
    z = _issue(fake, project_id, "z", g["unstarted"])
    _add_blocks(engine, project_id, a, b)
    with Session(engine) as s:
        for i in (a, b, z):
            set_issue_advances(s, program_id=project_id, issue_id=i, advances=[])
    dec = decide(engine, project_id, fake, project_id, max_parallel=5)
    assert set(dec.admitted) == {a, z}
    held = {h.issue_id: h.reason for h in dec.held}
    assert held == {b: f"blocked-by {a}"}


def test_empty_universe_emits_typed_event(engine):
    """scheduler-full-issue-universe (SIMULATION scenario 5) — a program with NO persisted
    issues and NO edges: decide emits exactly one scheduler_empty_universe event carrying
    the program id, returns an empty decision, and emits no bare 'advanced' launched=[]
    tick."""
    fake = FakePlane()
    project_id, _ = _seed_project(fake)
    rec = _RecLedger()
    dec = decide(engine, project_id, fake, project_id, max_parallel=5, ledger=rec)
    assert dec == AdmissionDecision(admitted=[], held=[])
    assert [e["kind"] for e in rec.events] == [event_scheduler_empty_universe]
    assert rec.events[0]["detail"]["program_id"] == project_id


def test_cancelled_issue_never_admitted(engine):
    """A Plane ``cancelled``-group issue (the group the executor writes a FAILED node
    into) is NEVER admitted — held with reason "cancelled" — and as a blocker it stays
    unsatisfied for its dependents. Before this guard a failed node re-appeared ready
    on every tick and relied on the program_nodes mirror alone to avoid relaunch."""
    fake = FakePlane()
    project_id, g = _seed_project(fake)
    a = _issue(fake, project_id, "a", g["cancelled"])
    b = _issue(fake, project_id, "b", g["unstarted"])
    z = _issue(fake, project_id, "z", g["cancelled"])
    _add_blocks(engine, project_id, a, b)
    with Session(engine) as s:
        for i in (a, b, z):
            set_issue_advances(s, program_id=project_id, issue_id=i, advances=[])
    dec = decide(engine, project_id, fake, project_id, max_parallel=5)
    assert dec.admitted == []
    held = {h.issue_id: h.reason for h in dec.held}
    assert held == {a: "cancelled", z: "cancelled", b: f"blocked-by {a}"}
    assert next_admissible(engine, project_id, fake, project_id, max_parallel=5) == []


def test_cancelled_issue_held_as_cancelled_under_budget_denial(engine):
    """Budget denial holds everything, but a cancelled issue keeps its own reason
    (never re-labelled "budget") so the operator reads why it will never launch."""
    fake = FakePlane()
    project_id, g = _seed_project(fake)
    a = _issue(fake, project_id, "a", g["cancelled"])
    b = _issue(fake, project_id, "b", g["unstarted"])
    with Session(engine) as s:
        for i in (a, b):
            set_issue_advances(s, program_id=project_id, issue_id=i, advances=[])
    dec = decide(engine, project_id, fake, project_id, max_parallel=5,
                 budget_check=lambda: False)
    assert dec.admitted == []
    assert {h.issue_id: h.reason for h in dec.held} == {a: "cancelled", b: "budget"}
