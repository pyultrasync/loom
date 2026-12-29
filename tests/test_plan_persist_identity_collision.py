"""program-persist-identifier-collision-retry — persist_plan retries a refused project
name/identifier with a deterministic suffixed identity. Hermetic: THE FakePlane (via an
observer subclass) + in-tmpdir SQLite, zero network. SIMULATION nearest matrix row:
scenario 5 (wave/DAG composition — the program-planner substrate).
"""

from __future__ import annotations

import json

import pytest

from loom import config as config_mod
from loom.core.events import event_program_project_identity_disambiguated
from loom.plan.contracts import IssueSpec, ProgramBrief, ProgramPlan
from loom.plan.persist import (
    _IDENTITY_MAX_ATTEMPTS,
    _candidate_identity,
    _identifier,
    _is_identity_collision,
    _project_name,
    persist_plan,
)
from loom.plane.schemas import PlaneAPIError, ProjectCreate
from loom.storage import init_db, make_engine
from tests.fakes.plane import ERR_DUPLICATE_PROJECT, ERR_NOT_FOUND, FakePlane

pytestmark = pytest.mark.unit

_GOAL = "Ship the widget"
_SLUG = "widget-program"


@pytest.fixture(autouse=True)
def _identifier_unique_off(monkeypatch):
    """This file locks the suffixed-identity path: PROGRAM_IDENTIFIER_UNIQUE pinned off."""
    monkeypatch.setenv("PROGRAM_IDENTIFIER_UNIQUE", "false")
    config_mod.reset_config()
    yield
    config_mod.reset_config()


def _plan() -> ProgramPlan:
    return ProgramPlan(
        brief=ProgramBrief(goal=_GOAL, config_answers={"program": _SLUG}),
        issues=[IssueSpec(
            title="first issue", need="need text", complexity="standard",
            model_hint="opus", priority="high", labels=[], acceptance=["a1"],
            estimate_pts=1, scope_tag="s",
        )],
        edges=[],
    )


@pytest.fixture
def engine(tmp_path):
    eng = make_engine(f"sqlite:///{tmp_path}/p.db")
    init_db(eng)
    return eng


class _SpyPlane(FakePlane):
    def __init__(self, refuse: PlaneAPIError | None = None) -> None:
        super().__init__()
        self.refuse = refuse
        self.project_payloads: list[dict] = []

    def create_project(self, payload):
        self.project_payloads.append(payload.model_dump())
        if self.refuse is not None:
            raise self.refuse
        return super().create_project(payload)


def _seed(fake: _SpyPlane, ident: str, name: str):
    project = FakePlane.create_project(fake, ProjectCreate(name=name, identifier=ident))
    fake.project_payloads.clear()
    return project


def _events(recs):
    return [r for r in recs if r.get("kind") == event_program_project_identity_disambiguated]


def _base():
    return _project_name(_SLUG, _GOAL), _identifier(_GOAL)


def test_colliding_identifier_disambiguates_and_persists(engine):
    """SIMULATION scenario 5 — a taken identifier yields a suffixed identity + one event."""
    fake = _SpyPlane()
    seeded = _seed(fake, _identifier(_GOAL), "other program Ship the widget")
    recs: list[dict] = []
    result = persist_plan(_plan(), fake, engine, ledger=recs.append)
    created = fake.get_project(result.program_id)
    assert created.name != seeded.name
    assert created.identifier != seeded.identifier
    events = _events(recs)
    assert len(events) == 1
    assert events[0]["attempts"] == 2
    assert events[0]["name"] == created.name
    assert events[0]["identifier"] == created.identifier
    assert events[0]["program_id"] == result.program_id


def test_disambiguated_identity_is_deterministic(engine, tmp_path, monkeypatch):
    """SIMULATION scenario 5 — identical collisions yield identical chosen identities."""
    monkeypatch.setenv("PROGRAM_SAVE_RETRY_ADOPT", "false")
    config_mod.reset_config()
    outcomes = []
    for i in range(2):
        eng = make_engine(f"sqlite:///{tmp_path}/d{i}.db")
        init_db(eng)
        fake = _SpyPlane()
        _seed(fake, _identifier(_GOAL), "other program Ship the widget")
        recs: list[dict] = []
        persist_plan(_plan(), fake, eng, ledger=recs.append)
        ev = _events(recs)[0]
        outcomes.append(((ev["name"], ev["identifier"]), fake.project_payloads))
    assert outcomes[0] == outcomes[1]


def test_every_candidate_collides_bounded_failure(engine):
    """SIMULATION scenario 5 — exhaustion is bounded, loud, and emits no event."""
    fake = _SpyPlane()
    base_name, base_ident = _base()
    for n in range(1, _IDENTITY_MAX_ATTEMPTS + 1):
        _, ident = _candidate_identity(base_name, base_ident, n)
        _seed(fake, ident, f"seed program number {'x' * n}")
    recs: list[dict] = []
    with pytest.raises(PlaneAPIError) as excinfo:
        persist_plan(_plan(), fake, engine, ledger=recs.append)
    assert excinfo.value.status == 409
    assert json.loads(excinfo.value.body) == ERR_DUPLICATE_PROJECT
    assert len(fake.project_payloads) == _IDENTITY_MAX_ATTEMPTS
    assert any("exhausted after" in n for n in excinfo.value.__notes__)
    assert _events(recs) == []


def test_no_collision_request_unchanged_and_zero_events(engine):
    """SIMULATION scenario 5 — a collision-free persist sends the unchanged request."""
    fake = _SpyPlane()
    recs: list[dict] = []
    persist_plan(_plan(), fake, engine, ledger=recs.append)
    assert fake.project_payloads == [
        ProjectCreate(name=_project_name(_SLUG, _GOAL), identifier=_identifier(_GOAL)).model_dump()
    ]
    assert _events(recs) == []


@pytest.mark.parametrize("refuse", [
    PlaneAPIError(404, json.dumps(ERR_NOT_FOUND)),
    PlaneAPIError(409, ""),
    PlaneAPIError(409, "<html>bad gateway</html>"),
])
def test_non_collision_refusal_fails_as_today(engine, refuse):
    """SIMULATION scenario 5 — a non-collision refusal re-raises unchanged, no retry."""
    fake = _SpyPlane(refuse=refuse)
    recs: list[dict] = []
    with pytest.raises(PlaneAPIError) as excinfo:
        persist_plan(_plan(), fake, engine, ledger=recs.append)
    assert excinfo.value is refuse
    assert len(fake.project_payloads) == 1
    assert _events(recs) == []


def test_candidate_identity_stays_plane_valid():
    """SIMULATION scenario 5 — suffixed candidates satisfy ProjectCreate's rules."""
    name, ident = "A" * 60, "ABCDEFGHIJKL"
    assert _candidate_identity(name, ident, 1) == (name, ident)
    for attempt in range(2, _IDENTITY_MAX_ATTEMPTS + 1):
        n, i = _candidate_identity(name, ident, attempt)
        ProjectCreate(name=n, identifier=i)
        assert len(i) <= 12
        assert i.endswith(str(attempt))


def test_is_identity_collision_exact_shape():
    """SIMULATION scenario 5 — only the exact captured 409 body is a collision."""
    body = json.dumps(ERR_DUPLICATE_PROJECT)
    assert _is_identity_collision(PlaneAPIError(409, body))
    assert _is_identity_collision(PlaneAPIError(409, '{"name":"The project name is already taken"}'))
    assert not _is_identity_collision(PlaneAPIError(400, body))
    assert not _is_identity_collision(PlaneAPIError(409, ""))
    assert not _is_identity_collision(PlaneAPIError(409, "<html>bad gateway</html>"))
    assert not _is_identity_collision(PlaneAPIError(409, '{"name": "other"}'))
