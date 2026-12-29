"""loom-plan-cli-persist-only-entry — the `persist --plan <artifact>` CLI entry
consumes a durable approved-plan artifact and runs ONLY the persistence step. Hermetic:
in-tmpdir SQLite, recorded PlaneClient fixtures / no plane at all, no live model/network.
SIMULATION nearest matrix row: scenario 5 (the program-planner substrate).

Covers the roadmap success criteria not yet asserted at HEAD:
  #2 persist-only on a valid artifact runs the SAME persist_plan path -> persisted plan;
  #3 the planning/approval stage is NEVER invoked on the persist path (patched-to-raise);
  #4 missing / empty / malformed artifact each fail loud with a typed error.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError
from sqlmodel import Session, select

import loom.plan.__main__ as M
from loom.plan.__main__ import main
from loom.plan.contracts import ProgramPlan
from loom.plan.edges import IssueEdge
from loom.plan.persist import write_approved_plan
from loom.storage import init_db, make_engine
from tests.test_plan_cli import _plan_json
from tests.test_plan_persist import _client, _handler

pytestmark = pytest.mark.unit


@pytest.fixture
def engine(tmp_path):
    e = make_engine(f"sqlite:///{tmp_path}/persist_only.db")
    init_db(e)
    return e


def test_persist_only_on_valid_artifact_persists_via_shared_path(engine, tmp_path, capsys):
    """`persist --plan <artifact>` reads the durable plan and completes persistence over
    the SAME persist_plan path `run` uses, over the b49b recorded fixtures (success #2).
    SIMULATION scenario 5."""
    plan = ProgramPlan.model_validate_json(_plan_json())
    art = write_approved_plan(plan, state_dir=tmp_path)
    captured = []
    client = _client(_handler(), captured)
    code = main(["persist", "--plan", str(art)], plane_client=client, engine=engine)
    assert code == 0
    out = capsys.readouterr().out
    assert "issues: 2" in out
    assert "edges: 1" in out
    assert "program_id:" in out
    assert any(r.method == "POST" for r in captured)
    with Session(engine) as s:
        assert len(s.exec(select(IssueEdge)).all()) == 1


def test_persist_only_never_invokes_planning_stage(engine, tmp_path, monkeypatch):
    """The planning/approval stage is NEVER called on the persist-only path: run_planning
    AND run_battery_authoring are patched-to-raise, yet persist still succeeds (#3).
    SIMULATION scenario 5."""
    plan = ProgramPlan.model_validate_json(_plan_json())
    art = write_approved_plan(plan, state_dir=tmp_path)

    def _boom(*a, **k):
        raise AssertionError("planning stage must not run on the persist-only path")

    monkeypatch.setattr(M, "run_planning", _boom)
    monkeypatch.setattr(M, "run_battery_authoring", _boom)
    client = _client(_handler(), [])
    code = main(["persist", "--plan", str(art)], plane_client=client, engine=engine)
    assert code == 0


def test_persist_only_missing_empty_malformed_fail_loud(engine, tmp_path):
    """Missing, empty, and malformed artifacts each fail loud with a typed error — never
    a silent no-op persist (#4). SIMULATION scenario 5."""
    missing = tmp_path / "nope.json"
    with pytest.raises(FileNotFoundError):
        main(["persist", "--plan", str(missing)], engine=engine)

    empty = tmp_path / "empty.json"
    empty.write_text("")
    with pytest.raises(ValidationError):
        main(["persist", "--plan", str(empty)], engine=engine)

    malformed = tmp_path / "bad.json"
    malformed.write_text("{not valid json")
    with pytest.raises(ValidationError):
        main(["persist", "--plan", str(malformed)], engine=engine)
