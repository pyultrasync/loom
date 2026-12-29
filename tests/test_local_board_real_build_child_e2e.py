"""End-to-end proof: a BOARD_BACKEND=local program reaches Done through the REAL build child.

SIMULATION E14. Proof boundary: the server program path
(board_backend.resolve_board_backend + build_board ->
idle_advance.advance_idle_programs -> execute_bindings.runner_launch ->
server.runs.create_run -> Runner.submit) composed with the REAL build child
``loom.core.graph_main.main(['--run', run_id])`` with ``deps=None``, so
``_build_default_deps`` runs for real: resolve_board_backend +
build_board(local), real engine, real GraphDeps defaults (provision via
isolation.provision, head_sha, commit_workspace, integrate_local, run_gate2
subprocess, lint/prepush discovery, wiring gate). Exactly two seams are faked:
``loom.core.transports.run_agent`` (imported at call time inside
``_build_default_deps``) and ``loom.core.ship.push`` (called at call time by
``graph._default_push`` through the ``ship`` module attribute).
"""

from pathlib import Path

import httpx
import pytest
from sqlmodel import Session, select

from loom import board_backend
from loom.config import config, reset_config
from loom.core import graph_main
from loom.core.contracts import PlanContract, RoadmapContract
from loom.core.events import EventLedger, event_board_backend_resolved
from loom.core.transports import AgentResult, TokenUsage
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
from loom.workspace.git import run_git
from tests.conftest import FakeClock

pytestmark = [pytest.mark.unit, pytest.mark.slow]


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
def _env(tmp_path, home, monkeypatch):
    monkeypatch.setenv("BOARD_BACKEND", "local")
    monkeypatch.setenv("SHIP_APPROVAL", "auto")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'loom.db'}")
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "ck.sqlite"))
    monkeypatch.setenv("LOOM_HOME", str(home))
    monkeypatch.setenv("LOOM_SECRET_KEY", "0" * 64)
    monkeypatch.setenv("LOOM_PROGRAM_LEASE_DIR", str(tmp_path / "leases"))
    monkeypatch.setenv("PROGRAM_ADVANCE_NONBLOCKING", "false")
    monkeypatch.setenv("PLANE_API_TOKEN", "")
    monkeypatch.setenv("PLANE_WORKSPACE_SLUG", "")
    monkeypatch.setenv("PLANE_BASE_URL", "http://plane.invalid")
    reset_config()
    yield
    reset_config()


@pytest.fixture
def agent_calls(monkeypatch):
    calls: list[tuple[str, str]] = []

    def fake(workspace, prompt, *, model, **_kw):
        calls.append((model, prompt))
        cfg = config()
        if model == cfg.vp_model and prompt.startswith("Produce a RoadmapContract"):
            text = RoadmapContract(
                need="build",
                plans=[PlanContract(slug="p1", title="Plan p1", objective="write greeting",
                                    allowed_files=["GREETING.md"])],
            ).model_dump_json()
        elif model == cfg.implementer_model and prompt.startswith("Implement this plan contract:"):
            (Path(workspace.path) / "GREETING.md").write_text("hello\n")
            text = "done"
        elif model == cfg.reviewer_model:
            text = '{"severity": "clean", "violations": [], "suspicion": false}'
        elif model == cfg.reviewer_escalation_model:
            text = '{"findings": []}'
        else:
            text = "done"
        return AgentResult(text=text, usage=TokenUsage(input_tokens=3, output_tokens=4))

    monkeypatch.setattr("loom.core.transports.run_agent", fake)
    return calls


@pytest.fixture
def push_calls(monkeypatch):
    calls: list[str] = []

    def fake(lease, repo_url, token, *, sleep=None, monotonic=None):
        calls.append(repo_url)

    monkeypatch.setattr("loom.core.ship.push", fake)
    return calls


def _plan(repo):
    # Non-empty advances is REQUIRED: an edgeless node is in the scheduler
    # universe only via its issue_advances row.
    return ProgramPlan(
        brief=ProgramBrief(
            goal="local build e2e",
            config_answers={"program": "local-build-e2e", "repo": repo, "user_id": "u1"},
        ),
        issues=[
            IssueSpec(
                title="write greeting",
                need="write GREETING.md",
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
    pid = 7302

    def poll(self):
        return None


def test_local_board_program_real_build_child_reaches_done_zero_plane(
    tmp_path, origin, plane_tripwire, agent_calls, push_calls
):
    """SIMULATION E14: a BOARD_BACKEND=local program reaches Done through the real
    graph_main build child (only run_agent and ship.push faked) with zero Plane calls."""
    engine = make_engine(config().database_url)
    init_db(engine)
    ledger = EventLedger(tmp_path / "server-events.jsonl")

    backend = board_backend.resolve_board_backend(config().board_backend, ledger, run_id="e2e")
    board = board_backend.build_board(backend, engine)
    assert isinstance(board, LocalBoard)

    result = persist_plan(_plan(str(origin)), board, engine)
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

    ran: set[str] = set()

    def poll_status(run_id):
        if run_id not in ran:
            ran.add(run_id)
            assert graph_main.main(["--run", run_id]) == 0
        with Session(engine) as session:
            return session.get(Run, run_id).status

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
            poll_status=poll_status,
            sleep=clock.sleep,
        ),
    )

    assert plane_tripwire == []

    [done_id] = [s.id for s in board.list_states(pid).results if s.name == "Done"]
    assert board.get_issue(pid, issue_id).state == done_id

    with Session(engine) as session:
        runs = session.exec(
            select(Run).where(Run.program_id == pid, Run.plane_issue_id == issue_id)
        ).all()
        [node] = [n for n in list_program_nodes(session, pid) if n.issue_id == issue_id]
        assert node.status == RunStatus.done.value
    assert len(runs) == 1
    [run] = runs
    assert run.status == RunStatus.done

    assert spawned == [GRAPH_RUN_ARGV(run.run_id)]
    assert push_calls == [str(origin)]
    # Real local integrate landed the build on the bare origin's main.
    run_git(["-C", str(origin), "cat-file", "-e", "main:GREETING.md"])
    assert any(m == config().vp_model for m, _ in agent_calls)
    assert any(m == config().implementer_model for m, _ in agent_calls)

    child_rows = EventLedger(tmp_path / "state" / "events.jsonl").read()
    resolved = [
        r for r in child_rows
        if r["kind"] == event_board_backend_resolved and r["run_id"] == run.run_id
    ]
    assert len(resolved) == 1
    assert resolved[0]["detail"]["value"] == "local"


def test_tripwire_guards_build_board_plane_path(tmp_path, plane_tripwire):
    """SIMULATION E14 negative control: build_board('plane') constructs PlaneClient
    through the patched class, so the zero-construction assertion is not vacuous."""
    engine = make_engine(f"sqlite:///{tmp_path / 'neg.db'}")
    init_db(engine)

    with pytest.raises(PlaneTripwire):
        board_backend.build_board("plane", engine)

    assert plane_tripwire == ["PlaneClient.__init__"]
