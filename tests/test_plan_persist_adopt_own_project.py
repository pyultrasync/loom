"""program-persist-adopt-own-project — a repeat persist_plan of the SAME repo + program
slug adopts loom's OWN already-persisted project (durable ProgramSource record, verified
present in Plane with persisted work items) instead of creating a disambiguated twin.
Hermetic: THE FakePlane + in-tmpdir SQLite, zero network. SIMULATION nearest matrix
row: scenario 5 (wave/DAG composition — the program-planner substrate).
"""

from __future__ import annotations

import json

import pytest
from sqlmodel import Session

from loom import config as config_mod
from loom.core.events import (
    event_program_project_adopted,
    event_program_project_adoption_skipped,
    event_program_project_identity_disambiguated,
)
from loom.plan.contracts import IssueSpec, ProgramBrief, ProgramPlan
from loom.plan.edges import list_edges
from loom.plan.persist import SingleOwnerConflict, _identifier, _project_name, persist_plan
from loom.plane.schemas import PlaneAPIError, ProjectCreate
from loom.storage import init_db, make_engine
from tests.fakes.plane import FakePlane

pytestmark = pytest.mark.unit

_REPO = "https://example.com/o/widget"
_GOAL = "Ship the widget"
_SLUG = "widget-program"


@pytest.fixture(autouse=True)
def _knobs(monkeypatch):
    monkeypatch.setenv("PROGRAM_SINGLE_OWNER", "false")  # default-on; pinned off here
    monkeypatch.setenv("PROGRAM_IDENTIFIER_UNIQUE", "false")
    config_mod.reset_config()
    yield
    config_mod.reset_config()


@pytest.fixture
def engine(tmp_path):
    eng = make_engine(f"sqlite:///{tmp_path}/p.db")
    init_db(eng)
    return eng


def _issue(title: str, advances: list[str] | None = None) -> IssueSpec:
    return IssueSpec(
        title=title, need="need text", complexity="standard", model_hint="opus",
        priority="high", labels=[], acceptance=["a1"], estimate_pts=1, scope_tag="s",
        advances=advances or [],
    )


def _plan(repo: str = _REPO, *, tracked: bool = True) -> ProgramPlan:
    brief = ProgramBrief(goal=_GOAL, config_answers={"program": _SLUG, "repo": repo})
    if tracked:
        issues = [_issue("first", ["uc-widget"]), _issue("second")]
        edges = [(0, 1)]
    else:
        issues = [_issue("lone")]
        edges = []
    return ProgramPlan(brief=brief, issues=issues, edges=edges)


def _of(recs: list[dict], kind: str) -> list[dict]:
    return [r for r in recs if r.get("kind") == kind]


def _adopted(recs):
    return _of(recs, event_program_project_adopted)


def _skipped(recs):
    return [(r["program_id"], r["reason"])
            for r in _of(recs, event_program_project_adoption_skipped)]


def _disambiguated(recs):
    return _of(recs, event_program_project_identity_disambiguated)


def test_repeat_persist_adopts_own_project(engine):
    """SIMULATION scenario 5 — the second persist of the same repo+slug adopts the
    first project: no new project/items/edges, one adopted event, no disambiguation."""
    fake = FakePlane()
    recs: list[dict] = []
    first = persist_plan(_plan(), fake, engine, ledger=recs.append)
    second = persist_plan(_plan(), fake, engine, ledger=recs.append)
    pid = first.program_id
    assert list(fake._projects) == [pid]
    project = fake.get_project(pid)
    assert (project.name, project.identifier) == (_project_name(_SLUG, _GOAL), _identifier(_GOAL))
    assert len(fake._issues[pid]) == 2
    with Session(engine) as session:
        assert len(list_edges(session, pid)) == 1
    assert second.program_id == first.program_id
    assert second.issue_ids == sorted(first.issue_ids)
    assert second.edges_created == 0
    adopted = _adopted(recs)
    assert len(adopted) == 1
    assert adopted[0]["program_id"] == first.program_id
    assert _disambiguated(recs) == []


def test_first_persist_emits_no_adoption(engine):
    """SIMULATION scenario 5 — a first persist neither adopts nor skips adoption."""
    fake = FakePlane()
    recs: list[dict] = []
    persist_plan(_plan(), fake, engine, ledger=recs.append)
    assert _adopted(recs) == []
    assert _skipped(recs) == []


def test_unrecorded_collision_still_disambiguates(engine):
    """SIMULATION scenario 5 — a foreign project with the same identifier (no loom
    record) is never adopted; today's disambiguation path runs."""
    fake = FakePlane()
    fake.create_project(ProjectCreate(name="foreign Ship the widget",
                                      identifier=_identifier(_GOAL)))
    recs: list[dict] = []
    persist_plan(_plan(), fake, engine, ledger=recs.append)
    assert len(fake._projects) == 2
    assert len(_disambiguated(recs)) == 1
    assert _adopted(recs) == []


def test_other_repo_same_slug_is_not_adopted(engine):
    """SIMULATION scenario 5 — the same slug on another repo is a different program."""
    fake = FakePlane()
    recs: list[dict] = []
    persist_plan(_plan(_REPO), fake, engine, ledger=recs.append)
    persist_plan(_plan("https://example.com/o/other"), fake, engine, ledger=recs.append)
    assert len(fake._projects) == 2
    assert _adopted(recs) == []
    assert len(_disambiguated(recs)) == 1


def test_record_naming_absent_project_falls_back(engine):
    """SIMULATION scenario 5 — a record whose project Plane no longer holds is passed
    over with a typed skip note; persist creates afresh."""
    fake = FakePlane()
    recs: list[dict] = []
    first = persist_plan(_plan(), fake, engine, ledger=recs.append)
    fake.delete_project(first.program_id)
    second = persist_plan(_plan(), fake, engine, ledger=recs.append)
    assert second.program_id != first.program_id
    assert list(fake._projects) == [second.program_id]
    assert _adopted(recs) == []
    assert _skipped(recs) == [(first.program_id, "project_absent_in_plane")]


def test_record_without_persisted_items_falls_back(engine):
    """SIMULATION scenario 5 — a record with no persisted work items is passed over
    with a typed skip note; persist falls back to today's disambiguate path."""
    fake = FakePlane()
    recs: list[dict] = []
    first = persist_plan(_plan(tracked=False), fake, engine, ledger=recs.append)
    persist_plan(_plan(tracked=False), fake, engine, ledger=recs.append)
    assert len(fake._projects) == 2
    assert _adopted(recs) == []
    assert _skipped(recs) == [(first.program_id, "no_persisted_items")]
    assert len(_disambiguated(recs)) == 1


def test_non_404_lookup_error_fails_loud(engine, monkeypatch):
    """SIMULATION scenario 5 — a non-404 Plane refusal on lookup re-raises unchanged."""
    fake = FakePlane()
    recs: list[dict] = []
    persist_plan(_plan(), fake, engine, ledger=recs.append)
    refusal = PlaneAPIError(500, json.dumps({"error": "boom"}))

    def _boom(project_id: str):
        raise refusal

    monkeypatch.setattr(fake, "get_project", _boom)
    with pytest.raises(PlaneAPIError) as excinfo:
        persist_plan(_plan(), fake, engine, ledger=recs.append)
    assert excinfo.value is refusal
    assert _adopted(recs) == []


def test_single_owner_refusal_stands_without_adoption(engine, monkeypatch):
    """SIMULATION scenario 5 — PROGRAM_SINGLE_OWNER refuses BEFORE adoption runs."""
    monkeypatch.setenv("PROGRAM_SINGLE_OWNER", "true")
    config_mod.reset_config()
    fake = FakePlane()
    recs: list[dict] = []
    persist_plan(_plan(), fake, engine, ledger=recs.append)
    with pytest.raises(SingleOwnerConflict):
        persist_plan(_plan(), fake, engine, ledger=recs.append)
    assert len(fake._projects) == 1
    assert _adopted(recs) == []
