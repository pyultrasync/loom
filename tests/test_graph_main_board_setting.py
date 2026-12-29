"""The graph child resolves its board from BOARD_BACKEND — plan node-run-board-from-setting.

SIMULATION E14. Proof boundary: the graph child's own default wiring
(graph_main.main with deps=None -> _build_default_deps -> resolve_board_backend +
build_board). Only the agent seam (loom.core.transports.run_agent) is faked; deps
are never injected and the board builder and resolver run for real.
"""

from pathlib import Path

import httpx
import pytest
from sqlmodel import Session

from loom.config import config, reset_config
from loom.core import graph_main
from loom.core.events import (
    LOCAL_BOARD_PROJECT_MISSING_HOLD_KIND,
    EventLedger,
    event_board_backend_refused,
    event_board_backend_resolved,
)
from loom.core.transports import AgentResult, TokenUsage
from loom.local_board import LocalBoard
from loom.plane.client import PlaneClient
from loom.plane.schemas import ProjectCreate
from loom.storage import Run, RunStatus, init_db, make_engine

pytestmark = pytest.mark.unit


class PlaneTripwire(BaseException):
    """BaseException so the run path's `except Exception` cannot swallow it."""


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
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'loom.db'}")
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "ck.sqlite"))
    monkeypatch.setenv("LOOM_SECRET_KEY", "0" * 64)
    monkeypatch.setenv("PLANE_API_TOKEN", "")
    monkeypatch.setenv("PLANE_WORKSPACE_SLUG", "")
    monkeypatch.setenv("PLANE_BASE_URL", "http://plane.invalid")
    reset_config()
    yield
    reset_config()


@pytest.fixture
def agent_calls(monkeypatch):
    calls: list[str] = []

    def fake(_ws, prompt, *, model, **_kw):
        calls.append(prompt)
        return AgentResult(text="not json", usage=TokenUsage())

    monkeypatch.setattr("loom.core.transports.run_agent", fake)
    return calls


def _engine():
    return make_engine(config().database_url)


def _seed(engine, tmp_path, program_id):
    init_db(engine)
    with Session(engine) as session:
        session.add(Run(run_id="r1", user_id="u1", need="add a greeting",
                        repo_url=str(tmp_path / "repo"), program_id=program_id))
        session.commit()


def _run(engine) -> Run:
    with Session(engine) as session:
        return session.get(Run, "r1")


def _ledger_rows(kind):
    path = Path(config().graph_checkpoint_path).parent / "events.jsonl"
    return [r for r in EventLedger(path).read() if r["kind"] == kind and r["run_id"] == "r1"]


def test_local_board_program_node_run_zero_plane_calls(tmp_path, monkeypatch, plane_tripwire,
                                                       agent_calls):
    """SIMULATION E14: a program node run under BOARD_BACKEND=local escalates and
    resumes on the local board through the default wiring with zero Plane calls."""
    monkeypatch.setenv("BOARD_BACKEND", "local")
    reset_config()
    engine = _engine()
    init_db(engine)
    proj = LocalBoard(engine).create_project(ProjectCreate(name="prog", identifier="PROG"))
    _seed(engine, tmp_path, proj.id)

    assert graph_main.main(["--run", "r1"]) == 0
    run = _run(engine)
    assert run.status == RunStatus.awaiting_approval
    assert run.pending_gate["kind"] == "escalation"
    issue = LocalBoard(engine).get_issue(proj.id, run.pending_gate["issue_id"])
    assert issue.id == run.pending_gate["issue_id"]
    assert len(agent_calls) == 2

    assert graph_main.main(["--resume", "r1"]) == 0
    run = _run(engine)
    assert run.status == RunStatus.awaiting_approval
    assert run.pending_gate["kind"] != LOCAL_BOARD_PROJECT_MISSING_HOLD_KIND

    assert plane_tripwire == []
    resolved = _ledger_rows(event_board_backend_resolved)
    assert resolved
    assert all(r["detail"] == {"value": "local", "source": "operator"} for r in resolved)


def test_default_board_setting_builds_local_board(monkeypatch):
    """SIMULATION E14 regression lock: a blank BOARD_BACKEND builds the LocalBoard
    and records the default resolution."""
    monkeypatch.delenv("BOARD_BACKEND", raising=False)
    reset_config()
    init_db(_engine())

    deps = graph_main._build_default_deps("r1")

    assert isinstance(deps.plane, LocalBoard)
    resolved = _ledger_rows(event_board_backend_resolved)
    assert [r["detail"] for r in resolved] == [{"value": "local", "source": "default"}]


def test_explicit_plane_board_setting_builds_plane_client(monkeypatch):
    """SIMULATION E14: an explicit `plane` BOARD_BACKEND builds the Plane client
    and records the operator resolution."""
    monkeypatch.setenv("BOARD_BACKEND", "plane")
    reset_config()
    init_db(_engine())

    deps = graph_main._build_default_deps("r1")

    assert type(deps.plane) is PlaneClient
    resolved = _ledger_rows(event_board_backend_resolved)
    assert [r["detail"] for r in resolved] == [{"value": "plane", "source": "operator"}]


def test_unknown_board_setting_refuses_before_any_board(tmp_path, monkeypatch, plane_tripwire,
                                                        agent_calls):
    """SIMULATION E14: an unaccepted BOARD_BACKEND exits 1 with a typed refusal,
    builds no board, reaches no Plane and leaves the run queued."""
    monkeypatch.setenv("BOARD_BACKEND", "bogus")
    reset_config()
    engine = _engine()
    _seed(engine, tmp_path, None)

    assert graph_main.main(["--run", "r1"]) == 1

    refused = _ledger_rows(event_board_backend_refused)
    assert len(refused) == 1
    assert refused[0]["detail"]["reason"] == "unknown_board_backend"
    assert plane_tripwire == []
    assert agent_calls == []
    assert _run(engine).status == RunStatus.queued
