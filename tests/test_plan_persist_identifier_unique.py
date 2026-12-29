"""plane-program-identifier-unique — under PROGRAM_IDENTIFIER_UNIQUE (default-on)
persist_plan gives a NEW program's Plane project a goal-prefix + slug-digest identifier
(name unchanged), retried only on the captured 409 within _IDENTITY_MAX_ATTEMPTS, with
one typed event per choice/conflict/exhaustion. Switch off is today's suffixed path.
Hermetic: THE FakePlane (via an observer subclass) + in-tmpdir SQLite, zero network.
SIMULATION nearest matrix row: scenario 5 (wave/DAG composition — the program-planner
substrate).
"""

from __future__ import annotations

import json
import re

import pytest

from loom import config as config_mod
from loom.core.events import (
    event_program_project_adopted,
    event_program_project_identifier_unique_chosen,
    event_program_project_identifier_unique_conflict,
    event_program_project_identifier_unique_exhausted,
    event_program_project_identity_disambiguated,
)
from loom.plan.contracts import IssueSpec, ProgramBrief, ProgramPlan
from loom.plan.persist import (
    _IDENTITY_MAX_ATTEMPTS,
    _candidate_identity,
    _identifier,
    _project_name,
    _unique_identifier,
    persist_plan,
)
from loom.plane.schemas import PlaneAPIError, ProjectCreate
from loom.storage import init_db, make_engine
from tests.fakes.plane import ERR_DUPLICATE_PROJECT, ERR_NOT_FOUND, FakePlane

pytestmark = pytest.mark.unit

_GOAL = "Greet the user from the command line"
_REPO = "https://example.com/o/greeter"
_UNIQUE_KINDS = (
    event_program_project_identifier_unique_chosen,
    event_program_project_identifier_unique_conflict,
    event_program_project_identifier_unique_exhausted,
)


@pytest.fixture(autouse=True)
def _knobs(monkeypatch):
    monkeypatch.delenv("PROGRAM_IDENTIFIER_UNIQUE", raising=False)
    monkeypatch.setenv("PROGRAM_SINGLE_OWNER", "false")  # default-on; pinned off here
    config_mod.reset_config()
    yield
    config_mod.reset_config()


def _on(monkeypatch) -> None:
    monkeypatch.setenv("PROGRAM_IDENTIFIER_UNIQUE", "true")
    config_mod.reset_config()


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


def _seed_five(fake: _SpyPlane) -> set[str]:
    idents: set[str] = set()
    for n in range(1, 6):
        name = _project_name(f"greeter-r{n}", _GOAL)
        ident = _candidate_identity(name, _identifier(_GOAL), n)[1]
        _seed(fake, ident, name)
        idents.add(ident)
    return idents


def _plan(slug: str, repo: str = _REPO, *, advances: list[str] | None = None) -> ProgramPlan:
    # ``advances`` gives the issue a persisted universe row, which adoption requires.
    return ProgramPlan(
        brief=ProgramBrief(goal=_GOAL, config_answers={"program": slug, "repo": repo}),
        issues=[IssueSpec(
            title="first issue", need="need text", complexity="standard",
            model_hint="opus", priority="high", labels=[], acceptance=["a1"],
            estimate_pts=1, scope_tag="s", advances=advances or [],
        )],
        edges=[],
    )


def _of(recs: list[dict], kind: str) -> list[dict]:
    return [r for r in recs if r.get("kind") == kind]


def _unique(recs: list[dict]) -> list[dict]:
    return [r for r in recs if r.get("kind") in _UNIQUE_KINDS]


def test_switch_default_on_and_parses(monkeypatch):
    """SIMULATION scenario 5 — unset or blank reads on; only an explicit off word reads off."""
    assert config_mod.Config().program_identifier_unique is True
    for value in ("", "  ", "TRUE", "true", "1"):
        monkeypatch.setenv("PROGRAM_IDENTIFIER_UNIQUE", value)
        assert config_mod.Config().program_identifier_unique is True, value
    for value in ("false", "0", "no", "off", " OFF "):
        monkeypatch.setenv("PROGRAM_IDENTIFIER_UNIQUE", value)
        assert config_mod.Config().program_identifier_unique is False, value


def test_switch_unset_sixth_program_saves_unique(engine):
    """SIMULATION scenario 5 — with the variable unset the identifier is made unique."""
    fake = _SpyPlane()
    seeded = _seed_five(fake)
    recs: list[dict] = []
    persist_plan(_plan("greeter-r6"), fake, engine, ledger=recs.append)
    assert [p["identifier"] for p in fake.project_payloads] == [
        _unique_identifier(_identifier(_GOAL), "greeter-r6", 1)]
    assert fake.project_payloads[0]["identifier"] not in seeded
    assert len(_of(recs, event_program_project_identifier_unique_chosen)) == 1


def test_sixth_repeated_goal_program_saves_switch_on(monkeypatch, engine):
    """SIMULATION scenario 5 — a sixth same-goal program saves with a slug-digest id."""
    _on(monkeypatch)
    fake = _SpyPlane()
    seeded = _seed_five(fake)
    recs: list[dict] = []
    result = persist_plan(_plan("greeter-r6"), fake, engine, ledger=recs.append)
    assert len(fake.project_payloads) == 1
    ident = fake.project_payloads[0]["identifier"]
    assert re.fullmatch(r"[A-Z0-9]{1,12}", ident)
    assert ident not in seeded
    assert ident == _unique_identifier(_identifier(_GOAL), "greeter-r6", 1)
    chosen = _of(recs, event_program_project_identifier_unique_chosen)
    assert len(chosen) == 1
    assert chosen[0]["reason"] == "slug_digest_identifier"
    assert chosen[0]["program_id"] == result.program_id


def test_switch_on_name_is_todays_name(monkeypatch, engine):
    """SIMULATION scenario 5 — the switch changes the identifier only, never the name."""
    _on(monkeypatch)
    fake = _SpyPlane()
    persist_plan(_plan("greeter-r6"), fake, engine, ledger=lambda _r: None)
    assert fake.project_payloads[0]["name"] == _project_name("greeter-r6", _GOAL)


def test_switch_on_adopts_own_project_no_create(monkeypatch, engine):
    """SIMULATION scenario 5 — adoption of loom's own project still precedes creation."""
    _on(monkeypatch)
    fake = _SpyPlane()
    plan = _plan("greeter-r6", advances=["uc-greet"])
    first = persist_plan(plan, fake, engine, ledger=lambda _r: None)
    fake.project_payloads.clear()
    recs: list[dict] = []
    second = persist_plan(plan, fake, engine, ledger=recs.append)
    assert fake.project_payloads == []
    assert second.program_id == first.program_id
    assert len(_of(recs, event_program_project_adopted)) == 1
    assert _of(recs, event_program_project_identifier_unique_chosen) == []


def test_switch_on_conflict_moves_to_next_attempt(monkeypatch, engine):
    """SIMULATION scenario 5 — a taken digest id emits a conflict and tries attempt 2."""
    _on(monkeypatch)
    fake = _SpyPlane()
    base = _identifier(_GOAL)
    _seed(fake, _unique_identifier(base, "greeter-r6", 1), "other program")
    recs: list[dict] = []
    result = persist_plan(_plan("greeter-r6"), fake, engine, ledger=recs.append)
    assert fake.get_project(result.program_id).identifier == _unique_identifier(
        base, "greeter-r6", 2)
    unique = _unique(recs)
    assert [r["kind"] for r in unique] == [
        event_program_project_identifier_unique_conflict,
        event_program_project_identifier_unique_chosen,
    ]
    assert unique[0]["reason"] == "identity_taken_409"
    assert unique[0]["attempt"] == 1
    assert unique[1]["attempt"] == 2


def test_switch_on_exhaustion_bounded_and_loud(monkeypatch, engine):
    """SIMULATION scenario 5 — every attempt taken: bounded, typed event, loud re-raise."""
    _on(monkeypatch)
    fake = _SpyPlane()
    base = _identifier(_GOAL)
    for n in range(1, _IDENTITY_MAX_ATTEMPTS + 1):
        _seed(fake, _unique_identifier(base, "greeter-r6", n), f"seed program {n}")
    recs: list[dict] = []
    with pytest.raises(PlaneAPIError) as excinfo:
        persist_plan(_plan("greeter-r6"), fake, engine, ledger=recs.append)
    assert excinfo.value.status == 409
    assert len(fake.project_payloads) == _IDENTITY_MAX_ATTEMPTS
    assert any("unique identifier selection exhausted" in n
               for n in excinfo.value.__notes__)
    assert len(_of(recs, event_program_project_identifier_unique_exhausted)) == 1
    assert _of(recs, event_program_project_identifier_unique_chosen) == []


def test_switch_on_non_collision_refusal_reraised(monkeypatch, engine):
    """SIMULATION scenario 5 — a non-collision refusal re-raises at once, no retry."""
    _on(monkeypatch)
    fake = _SpyPlane(refuse=PlaneAPIError(404, json.dumps(ERR_NOT_FOUND)))
    recs: list[dict] = []
    with pytest.raises(PlaneAPIError) as excinfo:
        persist_plan(_plan("greeter-r6"), fake, engine, ledger=recs.append)
    assert excinfo.value.status == 404
    assert len(fake.project_payloads) == 1
    assert _unique(recs) == []


@pytest.mark.parametrize("value", ["false", "0", "no", "off"])
def test_switch_off_sixth_program_regression_lock(monkeypatch, engine, value):
    """SIMULATION scenario 5 — explicit off: the earlier suffixed requests and refusal, exactly."""
    monkeypatch.setenv("PROGRAM_IDENTIFIER_UNIQUE", value)
    config_mod.reset_config()
    fake = _SpyPlane()
    _seed_five(fake)
    recs: list[dict] = []
    with pytest.raises(PlaneAPIError) as excinfo:
        persist_plan(_plan("greeter-r6"), fake, engine, ledger=recs.append)
    assert excinfo.value.status == 409
    assert json.loads(excinfo.value.body) == ERR_DUPLICATE_PROJECT
    assert any("project identity disambiguation exhausted after 5 attempts" in n
               for n in excinfo.value.__notes__)
    assert fake.project_payloads == [
        ProjectCreate(name=nm, identifier=i).model_dump()
        for nm, i in (_candidate_identity(_project_name("greeter-r6", _GOAL),
                                          _identifier(_GOAL), n) for n in range(1, 6))
    ]
    assert _unique(recs) == []
    assert _of(recs, event_program_project_identity_disambiguated) == []


def test_unique_identifier_valid_and_deterministic():
    """SIMULATION scenario 5 — digest ids are Plane-valid, pure and distinct per attempt."""
    for goal in (_GOAL, "x", "!!!"):
        for slug in ("a", "greeter-r6"):
            seen = []
            for attempt in range(1, 6):
                ident = _unique_identifier(_identifier(goal), slug, attempt)
                ProjectCreate(name="loom program", identifier=ident)
                assert ident == _unique_identifier(_identifier(goal), slug, attempt)
                seen.append(ident)
            assert len(set(seen)) == len(seen)
