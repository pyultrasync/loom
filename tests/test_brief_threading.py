"""Brief threading: a run's typed ProgramBrief carrier (program slug + use_cases)
survives run-input assembly to the graph_main call-site boundary; an absent brief
is an explicit typed None, never a crash. SIMULATION E1 (run-input assembly feeding
the roadmap/done-evidence path). Hermetic: real sqlite tmp engine, THE run-admission
seam (create_run) with a local repo (no network/creds), fake spawn."""

from __future__ import annotations

import pytest
from sqlmodel import Session

from loom.config import reset_config
from loom.plan.contracts import RunBrief, UseCase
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


def _seed_state(run: Run) -> dict:
    """Mirror graph_main.main's fresh-run RunState seed (the call-site boundary)."""
    return {"run_id": run.run_id, "user_id": run.user_id, "need": run.need,
            "repo_url": run.repo_url, "brief": run.brief, "log": []}


@pytest.mark.usefixtures("plane_board")
def test_brief_survives_run_input_assembly_to_call_site(tmp_path):
    """E1: a run whose inputs include a ProgramBrief carries slug + use_cases,
    intact, to the graph_main call-site seed — not re-synthesized by any hop."""
    reset_config()
    engine = _engine(tmp_path)
    brief = RunBrief(program="widget-prog",
                     use_cases=[UseCase(id="uc1", actor="op", scenario="glance",
                                        expected_outcome="sees status")])
    run_id = create_run(engine, _runner(_FakeSpawn()), user_id="u",
                        repo_url="/tmp/repo", need="x", now=lambda: 10.0, brief=brief)
    with Session(engine) as session:
        run = session.get(Run, run_id)
    assert run.brief == brief.model_dump()
    seed = _seed_state(run)
    assert RunBrief.model_validate(seed["brief"]) == brief
    assert seed["brief"]["program"] == "widget-prog"
    assert [uc["id"] for uc in seed["brief"]["use_cases"]] == ["uc1"]


@pytest.mark.usefixtures("plane_board")
def test_absent_brief_is_typed_none_never_crash(tmp_path):
    """E1 degenerate: a run WITHOUT a brief seeds an explicit None at the call
    site — legacy/direct runs never crash or get a silent default."""
    reset_config()
    engine = _engine(tmp_path)
    run_id = create_run(engine, _runner(_FakeSpawn()), user_id="u",
                        repo_url="/tmp/repo", need="x", now=lambda: 10.0)
    with Session(engine) as session:
        run = session.get(Run, run_id)
    assert run.brief is None
    assert _seed_state(run)["brief"] is None
