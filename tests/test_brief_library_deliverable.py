"""Brief library-deliverable declaration: a ProgramBrief's typed library_deliverable
reaches the RunBrief through the shared builder, survives run-input assembly onto the
stored run, and is readable from the wiring (dead-code) gate context, while the gate
itself stays inert to it in this slice. SIMULATION E1 (run-input assembly). Hermetic:
real sqlite tmp engine, THE run-admission seam (create_run), fake spawn, real files
under tmp_path."""

from __future__ import annotations

import pytest
from sqlmodel import Session

from loom.config import reset_config
from loom.core.contracts import PlanContract
from loom.core.graph import (
    WiringGateRefusal,
    _library_deliverable_declared,
    _wiring_refusal,
)
from loom.plan.contracts import ProgramBrief, RunBrief, run_brief_of
from loom.runner import Runner
from loom.server.runs import create_run
from loom.storage import Run, init_db, make_engine
from tests.conftest import FakeClock

pytestmark = pytest.mark.unit


class _FakeProc:
    pid = 7300

    def poll(self):
        return None


class _FakeSpawn:
    def __init__(self):
        self.calls = []

    def __call__(self, argv):
        self.calls.append(argv)
        return _FakeProc()


def _engine(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    return engine


def _runner(spawn):
    clock = FakeClock()
    return Runner(per_user_max_parallel=4, max_parallel_agents=8, spawn=spawn,
                  killpg=lambda pgid, sig: None, sleep=clock.sleep,
                  monotonic=clock.monotonic)


def _stored_run(tmp_path, rb: RunBrief) -> Run:
    engine = _engine(tmp_path)
    run_id = create_run(engine, _runner(_FakeSpawn()), user_id="u",
                        repo_url="/tmp/repo", need="x", now=lambda: 10.0, brief=rb)
    with Session(engine) as session:
        return session.get(Run, run_id)


@pytest.mark.usefixtures("plane_board")
def test_declared_library_reaches_run_and_wiring_context(tmp_path):
    """E1: a brief declaring library_deliverable=True carries it through run_brief_of,
    onto the stored run.brief, and into the wiring gate context helper."""
    reset_config()
    rb = run_brief_of(ProgramBrief(goal="g", config_answers={"program": "p"},
                                   library_deliverable=True))
    assert rb.library_deliverable is True
    run = _stored_run(tmp_path, rb)
    assert run.brief["library_deliverable"] is True
    assert _library_deliverable_declared({"brief": run.brief}) is True


@pytest.mark.usefixtures("plane_board")
def test_undeclared_library_carries_false(tmp_path):
    """E1 degenerate: an undeclared, legacy or absent brief resolves to the field's
    declared default False at every hop — legacy JSON parses to an equal object."""
    reset_config()
    rb = run_brief_of(ProgramBrief(goal="g", config_answers={"program": "p"}))
    assert rb.library_deliverable is False
    run = _stored_run(tmp_path, rb)
    assert run.brief["library_deliverable"] is False
    assert _library_deliverable_declared({"brief": run.brief}) is False
    legacy = ProgramBrief.model_validate_json('{"goal":"g"}')
    assert legacy == ProgramBrief(goal="g")
    assert legacy.library_deliverable is False
    assert _library_deliverable_declared({"brief": None}) is False
    assert _library_deliverable_declared({}) is False
    assert _library_deliverable_declared({"brief": {"program": "p"}}) is False


def test_wiring_refusal_inert_with_declaration(tmp_path):
    """E1: the declaration is passed into _wiring_refusal unread in this slice — the
    refusal for an orphan module is identical with or without it."""
    (tmp_path / "loom" / "server").mkdir(parents=True)
    (tmp_path / "loom" / "server" / "app.py").write_text("def main():\n    return 1\n")
    (tmp_path / "loom" / "orphan.py").write_text("class Orphan:\n    pass\n")
    plan = PlanContract(slug="p", title="p", objective="o",
                        allowed_files=["loom/orphan.py"])
    a = _wiring_refusal(["loom/orphan.py"], str(tmp_path), plan, "p")
    b = _wiring_refusal(["loom/orphan.py"], str(tmp_path), plan, "p",
                        library_deliverable=True)
    assert isinstance(a, WiringGateRefusal)
    assert a == b
