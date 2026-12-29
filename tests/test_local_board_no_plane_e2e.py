"""End-to-end proof: a BOARD_BACKEND=local program reaches Done with zero Plane calls.

SIMULATION E14. Proof boundary: covers the server program path
(board_backend.resolve_board_backend + build_board ->
idle_advance.advance_idle_programs -> executor.program_tick_drive ->
scheduler.next_admissible -> execute_bindings.runner_launch ->
server.runs.create_run -> Runner.submit). The graph child (graph_main) is
faked and is NOT covered.
"""

import httpx
import pytest
from sqlmodel import Session, select

from loom import board_backend
from loom.config import config, reset_config
from loom.core.events import (
    EventLedger,
    event_board_backend_resolved,
    event_plane_preflight_skipped,
    event_program_idle_tick,
)
from loom.local_board import LocalBoard
from loom.plan.contracts import IssueSpec, ProgramBrief, ProgramPlan
from loom.plan.edges import list_program_nodes
from loom.plan.execute_bindings import runner_launch
from loom.plan.idle_advance import advance_idle_programs
from loom.plan.persist import persist_plan
from loom.plane.client import PlaneClient
from loom.runner import Runner
from loom.server.runs import GRAPH_RUN_ARGV
from loom.storage import Run, RunStatus, init_db, make_engine
from tests.conftest import FakeClock

pytestmark = pytest.mark.unit


class PlaneTripwire(BaseException):
    """BaseException so `_drive_program`'s `except Exception` cannot swallow it."""


@pytest.fixture
def plane_tripwire(monkeypatch):
    calls: list[str] = []

    def trip(name):
        def _tripped(*a, **k):
            calls.append(name)
            raise PlaneTripwire(name)

        return _tripped

    monkeypatch.setattr(PlaneClient, "__init__", trip("PlaneClient.__init__"))
    monkeypatch.setattr(PlaneClient, "_request", trip("PlaneClient._request"))
    monkeypatch.setattr(
        httpx.HTTPTransport,
        "handle_request",
        trip("httpx.HTTPTransport.handle_request"),
    )
    return calls


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("BOARD_BACKEND", "local")
    monkeypatch.setenv("PLANE_API_TOKEN", "")
    monkeypatch.setenv("PLANE_WORKSPACE_SLUG", "")
    monkeypatch.setenv("PLANE_BASE_URL", "http://plane.invalid")
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "ck.sqlite"))
    monkeypatch.setenv("LOOM_PROGRAM_LEASE_DIR", str(tmp_path / "leases"))
    monkeypatch.setenv("PROGRAM_ADVANCE_NONBLOCKING", "false")
    reset_config()
    yield
    reset_config()


def _plan(repo):
    # Non-empty advances is REQUIRED: an edgeless node is in the scheduler
    # universe only via its issue_advances row.
    return ProgramPlan(
        brief=ProgramBrief(
            goal="local e2e",
            config_answers={"program": "local-e2e", "repo": repo, "user_id": "u1"},
        ),
        issues=[
            IssueSpec(
                title="only node",
                need="do it",
                complexity="standard",
                model_hint="opus",
                priority="high",
                acceptance=["a1"],
                estimate_pts=1,
                scope_tag="s",
                advances=["uc-1"],
            )
        ],
        edges=[],
    )


class _FakeProc:
    pid = 7301

    def poll(self):
        return None


def test_local_board_program_reaches_done_with_zero_plane_calls(tmp_path, plane_tripwire):
    """SIMULATION E14: a BOARD_BACKEND=local program reaches Done on the server path
    with zero Plane calls (graph child faked via the poll_status seam)."""
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    ledger = EventLedger(tmp_path / "events.jsonl")

    backend = board_backend.resolve_board_backend(config().board_backend, ledger, run_id="e2e")
    board = board_backend.build_board(backend, engine)
    assert backend == "local"
    assert isinstance(board, LocalBoard)

    result = persist_plan(_plan(str(tmp_path / "repo")), board, engine)
    pid = result.program_id
    [issue_id] = result.issue_ids

    clock = FakeClock()
    spawned = []
    runner = Runner(
        per_user_max_parallel=4,
        max_parallel_agents=8,
        spawn=lambda argv: spawned.append(argv) or _FakeProc(),
        killpg=lambda _p, _s: None,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
    )

    def _finish(run_id):
        with Session(engine) as session:
            run = session.get(Run, run_id)
            run.status = RunStatus.done
            session.add(run)
            session.commit()
        return RunStatus.done

    advance_idle_programs(
        engine,
        runner,
        board,
        ledger=ledger,
        now=lambda: 10.0,
        restart_pending=lambda: False,
        launch_factory=lambda p, u, r, b: runner_launch(
            engine,
            runner,
            user_id=u,
            repo_url=r,
            now=lambda: 10.0,
            program_id=p,
            run_brief=b,
            poll_status=_finish,
            sleep=clock.sleep,
        ),
    )

    assert plane_tripwire == []

    [done_id] = [s.id for s in board.list_states(pid).results if s.name == "Done"]
    assert board.get_issue(pid, issue_id).state == done_id

    with Session(engine) as session:
        [node] = [n for n in list_program_nodes(session, pid) if n.issue_id == issue_id]
        assert node.status == RunStatus.done.value
        runs = session.exec(
            select(Run).where(Run.program_id == pid, Run.plane_issue_id == issue_id)
        ).all()
    assert len(runs) == 1
    [run] = runs
    assert run.status == RunStatus.done

    assert len(spawned) == 1
    assert spawned[0] == GRAPH_RUN_ARGV(run.run_id)

    rows = ledger.read()
    resolved = [r for r in rows if r["kind"] == event_board_backend_resolved]
    assert len(resolved) == 1
    assert resolved[0]["detail"] == {"value": "local", "source": "operator"}
    skipped = [r for r in rows if r["kind"] == event_plane_preflight_skipped]
    assert len(skipped) == 1
    assert skipped[0]["run_id"] == run.run_id
    ticks = [r for r in rows if r["kind"] == event_program_idle_tick and r["run_id"] == pid]
    assert len(ticks) == 1
    assert ticks[0]["detail"]["reason"] == "advanced"
    assert ticks[0]["detail"]["launched"] == [issue_id]


def test_tripwire_catches_every_plane_path(tmp_path, plane_tripwire):
    """SIMULATION E14 negative control: every Plane path the tripwire guards is live,
    so the zero-calls assertion above cannot pass vacuously."""
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)

    with pytest.raises(PlaneTripwire):
        PlaneClient()
    bare = object.__new__(PlaneClient)  # __init__ is tripped; set what _projects() reads
    bare._workspace = "w"
    with pytest.raises(PlaneTripwire):
        bare.get_project("x")
    with pytest.raises(PlaneTripwire):
        httpx.Client().get("http://plane.invalid/")
    with pytest.raises(PlaneTripwire):
        board_backend.build_board("plane", engine)

    assert plane_tripwire == [
        "PlaneClient.__init__",
        "PlaneClient._request",
        "httpx.HTTPTransport.handle_request",
        "PlaneClient.__init__",
    ]
