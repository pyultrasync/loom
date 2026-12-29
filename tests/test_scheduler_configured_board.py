"""The scheduler dry-run CLI builds the CONFIGURED board, never Plane unconditionally.

SIMULATION nearest matrix rows: scenario 5 (wave/DAG composition — the admission
decision over the configured board) and E14 (an unknown BOARD_BACKEND is an
environment refusal with a typed event, never a silent fallback to Plane).
Hermetic: tmp SQLite for the loom-owned edges and the LocalBoard tables, THE Plane
fake for the blank default, no network, no sleeps.
"""

import io
from pathlib import Path

import pytest
from sqlmodel import Session

import loom.plan.scheduler as S
from loom.config import config, reset_config
from loom.core.events import (
    EventLedger,
    event_board_backend_refused,
    event_board_backend_resolved,
)
from loom.local_board import LocalBoard
from loom.plan.edges import Edge, add_edge
from loom.plan.scheduler import decide
from loom.plane.schemas import IssueCreate, IssueUpdate, ProjectCreate
from loom.storage import init_db, make_engine
from tests.fakes.plane import FakePlane

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _fresh_config():
    reset_config()
    yield
    reset_config()


def _db_url(tmp_path):
    return f"sqlite:///{tmp_path}/loom.db"


def _env(monkeypatch, tmp_path, backend):
    monkeypatch.setattr(S, "load_env", lambda: None)
    monkeypatch.setenv("BOARD_BACKEND", backend)
    monkeypatch.setenv("DATABASE_URL", _db_url(tmp_path))
    # Per-test state dir: the conftest pin is per-session, so events.jsonl would
    # otherwise carry other tests' board-resolution events.
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "checkpoint.db"))
    reset_config()


@pytest.fixture
def engine(tmp_path):
    e = make_engine(_db_url(tmp_path))
    init_db(e)
    return e


def _tripwire(monkeypatch):
    calls = []

    def fn(*a, **k):
        calls.append((a, k))
        raise AssertionError("PlaneClient must not be built")

    monkeypatch.setattr("loom.plane.client.PlaneClient", fn)
    return calls


def _events(kind):
    ledger = EventLedger(Path(config().graph_checkpoint_path).parent / "events.jsonl")
    return [row for row in ledger.read() if row["kind"] == kind]


def _seed(board, engine):
    project = board.create_project(ProjectCreate(name="Prog", identifier="PROG"))
    groups = {s.group: s.id for s in board.list_states(project.id).results}
    a, b = (
        board.create_issue(
            project.id,
            IssueCreate(name=name, description_html="<p>x</p>", state=groups["unstarted"]),
        ).id
        for name in ("a", "b")
    )
    with Session(engine) as s:
        add_edge(s, Edge(program_id=project.id, from_issue_id=a, to_issue_id=b))
    return project, a, b, groups


def test_main_local_board_never_builds_plane_client(monkeypatch, tmp_path, engine):
    """Scenario 5 — BOARD_BACKEND=local: main decides over LocalBoard on the engine it
    holds, prints the exact admit/hold lines, never builds PlaneClient, and emits
    exactly one board_backend_resolved event naming local."""
    _env(monkeypatch, tmp_path, "local")
    calls = _tripwire(monkeypatch)
    project, a, b, _groups = _seed(LocalBoard(engine), engine)
    buf = io.StringIO()
    assert S.main([project.id], engine=engine, out=buf) == 0
    text = buf.getvalue()
    assert f"admit  {a}" in text
    assert f"hold   {b}  blocked-by {a}" in text
    assert calls == []
    resolved = _events(event_board_backend_resolved)
    assert len(resolved) == 1
    assert resolved[0]["detail"]["value"] == "local"


def test_decide_follows_local_board_state_transitions(monkeypatch, tmp_path, engine):
    """Scenario 5 — decide reads the transitions written to the configured
    LocalBoard: a admitted while unstarted, nothing while a runs, b once a completes."""
    _env(monkeypatch, tmp_path, "local")
    board = LocalBoard(engine)
    project, a, b, groups = _seed(board, engine)
    pid = project.id
    assert decide(engine, pid, board, pid, max_parallel=5).admitted == [a]
    board.update_issue(pid, a, IssueUpdate(state=groups["started"]))
    assert decide(engine, pid, board, pid, max_parallel=5).admitted == []
    board.update_issue(pid, a, IssueUpdate(state=groups["completed"]))
    assert decide(engine, pid, board, pid, max_parallel=5).admitted == [b]


def test_main_unknown_backend_refused_typed_event(monkeypatch, tmp_path, engine):
    """E14 — an unknown BOARD_BACKEND exits 1 with one typed board_backend_refused
    event, never builds PlaneClient, and never records a resolution."""
    _env(monkeypatch, tmp_path, "bogus")
    calls = _tripwire(monkeypatch)
    buf = io.StringIO()
    assert S.main(["prog-x"], engine=engine, out=buf) == 1
    assert calls == []
    refused = _events(event_board_backend_refused)
    assert len(refused) == 1
    assert refused[0]["detail"]["reason"] == "unknown_board_backend"
    assert _events(event_board_backend_resolved) == []


def test_main_explicit_plane_backend_builds_plane_client(monkeypatch, tmp_path, engine):
    """Scenario 5 — an explicit plane BOARD_BACKEND resolves to plane (source operator)
    and builds the Plane client exactly once through the lazy loom.plane.client seam."""
    _env(monkeypatch, tmp_path, "plane")
    built = []

    def factory(*_a, **_k):
        built.append(True)
        return FakePlane()

    monkeypatch.setattr("loom.plane.client.PlaneClient", factory)
    buf = io.StringIO()
    assert S.main(["prog-x"], engine=engine, out=buf) == 0
    assert len(built) == 1
    resolved = _events(event_board_backend_resolved)
    assert len(resolved) == 1
    assert resolved[0]["detail"] == {"value": "plane", "source": "operator"}


def test_main_blank_backend_defaults_to_local(monkeypatch, tmp_path, engine):
    """Scenario 5 — a blank BOARD_BACKEND resolves to local (source default) and the
    scheduler runs on the LocalBoard without ever building the Plane client."""
    _env(monkeypatch, tmp_path, "")
    calls = _tripwire(monkeypatch)
    project, _a, _b, _groups = _seed(LocalBoard(engine), engine)
    assert S.main([project.id], engine=engine, out=io.StringIO()) == 0
    assert calls == []
    resolved = _events(event_board_backend_resolved)
    assert len(resolved) == 1
    assert resolved[0]["detail"] == {"value": "local", "source": "default"}
