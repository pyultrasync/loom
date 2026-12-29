"""Hermetic unit tests for the local-board program missing-nodes hold
(plan local-board-program-missing-nodes-hold). SIMULATION E14: a program whose
persisted nodes are absent from the local board is an ENVIRONMENT failure — held at
tick/execute admission, and resume/release of that hold refused while they stay
absent. Event tests also cite B48 (typed loud-flagging).
"""
from __future__ import annotations

import json

import pytest
from sqlmodel import Session

from loom.config import config, reset_config
from loom.core.events import (
    EventLedger,
    event_program_held_local_board_nodes_missing,
    event_program_resume_refused_local_board_nodes_missing,
)
from loom.local_board import LocalBoard, LocalBoardIssue
from loom.plan.__main__ import main
from loom.plan.contracts import ProgramBrief
from loom.plan.edges import get_hold, list_hold_releases, set_hold, set_issue_advances
from loom.plan.executor import LaunchOutcome
from loom.plan.local_board_program_hold import (
    HOLD_REASON,
    PATH_TICK,
    hold_if_program_nodes_missing,
)
from loom.plane.schemas import IssueCreate, PlaneAPIError, ProjectCreate
from loom.storage import init_db, make_engine

pytestmark = pytest.mark.unit

GHOST = "ghost-iss"


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "ckpt" / "graph.db"))
    monkeypatch.setenv("LOOM_PROGRAM_LEASE_DIR", str(tmp_path / "leases"))
    monkeypatch.delenv("BOARD_BACKEND", raising=False)
    monkeypatch.delenv("LOCAL_BOARD_PROGRAM_NODES_HOLD", raising=False)
    reset_config()
    yield
    reset_config()


def _local(monkeypatch, *, knob: bool = True) -> None:
    monkeypatch.setenv("BOARD_BACKEND", "local")
    monkeypatch.setenv("LOCAL_BOARD_PROGRAM_NODES_HOLD", "true" if knob else "false")
    reset_config()


def _engine(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path}/loom.db")
    init_db(engine)
    return engine


def _program(engine) -> tuple[str, str]:
    board = LocalBoard(engine)
    pid = board.create_project(ProjectCreate(name="p", identifier="PMN")).id
    real = board.create_issue(pid, IssueCreate(name="a")).id
    with Session(engine) as session:
        set_issue_advances(session, program_id=pid, issue_id=real, advances=[])
        set_issue_advances(session, program_id=pid, issue_id=GHOST, advances=[])
    return pid, real


def _materialize_ghost(engine, pid: str) -> None:
    state = LocalBoard(engine).list_states(pid).results[0].id
    with Session(engine) as session:
        session.add(LocalBoardIssue(id=GHOST, project_id=pid, name="ghost", state=state))
        session.commit()


class _Recorder:
    def __init__(self):
        self.calls: list[str] = []

    def __call__(self, issue_id: str, _name: str, _brief_html: str) -> LaunchOutcome:
        self.calls.append(issue_id)
        return LaunchOutcome(issue_id=issue_id, success=True, run_id=f"run-{issue_id}")


class _Runner:
    def submit(self, *_args, **_kwargs) -> None:
        return None


class _World:
    def __init__(self, tmp_path):
        self.engine = _engine(tmp_path)
        self.pid, self.real = _program(self.engine)
        self.brief = tmp_path / "brief.json"
        self.brief.write_text(ProgramBrief(
            goal="g",
            config_answers={"program": "g", "repo": "https://example.com/r", "user_id": "u"},
        ).model_dump_json())
        self.recorder = _Recorder()
        self.ledger_path = tmp_path / "ev.jsonl"
        self.ledger = EventLedger(self.ledger_path)

    def main(self, argv: list[str]) -> int:
        return main(
            argv, engine=self.engine, plane_client=LocalBoard(self.engine),
            runner=_Runner(), launch=self.recorder, ledger=self.ledger,
        )

    def tick(self) -> int:
        return self.main(["tick", "--program", self.pid, "--brief", str(self.brief)])

    def hold(self):
        with Session(self.engine) as session:
            return get_hold(session, self.pid)

    def releases(self):
        with Session(self.engine) as session:
            return list_hold_releases(session, self.pid)

    def events(self, kind: str) -> list[dict]:
        if not self.ledger_path.exists():
            return []
        rows = [json.loads(line) for line in self.ledger_path.read_text().splitlines()
                if line.strip()]
        return [r for r in rows if r["kind"] == kind]


def _held_events(w: _World) -> list[dict]:
    return w.events(event_program_held_local_board_nodes_missing)


def _refused_events(w: _World) -> list[dict]:
    return w.events(event_program_resume_refused_local_board_nodes_missing)


def test_knob_off_is_inert(tmp_path, monkeypatch):
    """SIMULATION E14: BOARD_BACKEND=local with the knob explicitly off — the guard returns
    False, lands no hold and emits nothing; tick is not refused as held (exit 3) and
    keeps its prior behavior: the scheduler's own board read 404s on the absent node."""
    _local(monkeypatch, knob=False)
    w = _World(tmp_path)
    assert hold_if_program_nodes_missing(
        w.engine, w.pid, path=PATH_TICK, ledger=w.ledger) is False
    assert w.hold() is None
    assert _held_events(w) == []
    with pytest.raises(PlaneAPIError) as exc:
        w.tick()
    assert exc.value.status == 404
    assert w.hold() is None
    assert _held_events(w) == []


@pytest.mark.usefixtures("plane_board")
def test_plane_backend_is_inert(tmp_path, monkeypatch):
    """SIMULATION E14: knob on but BOARD_BACKEND=plane — the guard is inert."""
    monkeypatch.setenv("LOCAL_BOARD_PROGRAM_NODES_HOLD", "true")
    reset_config()
    w = _World(tmp_path)
    assert hold_if_program_nodes_missing(
        w.engine, w.pid, path=PATH_TICK, ledger=w.ledger) is False
    assert w.hold() is None


def test_tick_holds_program_when_nodes_missing(tmp_path, monkeypatch):
    """SIMULATION E14 + B48: tick holds the program (exit 3), launches nothing, and
    emits exactly one typed held event naming the missing node; a second tick stays
    held without a second event."""
    _local(monkeypatch)
    w = _World(tmp_path)
    assert w.tick() == 3
    assert w.recorder.calls == []
    assert w.hold().reason == HOLD_REASON
    (event,) = _held_events(w)
    assert event["detail"]["missing_issue_ids"] == [GHOST]
    assert event["detail"]["admission_path"] == "tick"
    assert event["detail"]["failure_class"] == "environment"
    assert w.tick() == 3
    assert len(_held_events(w)) == 1


def test_execute_holds_program_when_nodes_missing(tmp_path, monkeypatch):
    """SIMULATION E14 + B48: execute holds the program at admission (exit 3)."""
    _local(monkeypatch)
    w = _World(tmp_path)
    rc = w.main(["execute", "--program", w.pid, "--brief", str(w.brief)])
    assert rc == 3
    assert w.recorder.calls == []
    (event,) = _held_events(w)
    assert event["detail"]["admission_path"] == "execute"


def test_resume_refused_leaves_hold(tmp_path, monkeypatch):
    """SIMULATION E14 + B48: resume while nodes are missing is refused (exit 1), the
    hold row is unchanged, and one typed refused event names the missing node."""
    _local(monkeypatch)
    w = _World(tmp_path)
    assert w.tick() == 3
    before = w.hold()
    assert w.main(["resume", "--program", w.pid]) == 1
    after = w.hold()
    assert after is not None
    assert (after.reason, after.held_at) == (before.reason, before.held_at)
    (event,) = _refused_events(w)
    assert event["detail"]["op"] == "resume"
    assert event["detail"]["missing_issue_ids"] == [GHOST]


def test_release_refused_while_nodes_missing(tmp_path, monkeypatch):
    """SIMULATION E14 + B48: release while nodes are missing is refused (exit 1),
    the hold is unchanged and no ProgramHoldRelease row is written."""
    _local(monkeypatch)
    w = _World(tmp_path)
    assert w.tick() == 3
    before = w.hold()
    rc = w.main(["release", "--program", w.pid, "--actor", "op", "--reason", "r"])
    assert rc == 1
    after = w.hold()
    assert (after.reason, after.held_at) == (before.reason, before.held_at)
    assert w.releases() == []
    (event,) = _refused_events(w)
    assert event["detail"]["op"] == "release"


def test_release_succeeds_once_nodes_present(tmp_path, monkeypatch):
    """SIMULATION E14 + B48: once the missing node exists, release clears the hold
    with one attribution row and no refused event; the next tick is not held again."""
    _local(monkeypatch)
    w = _World(tmp_path)
    assert w.tick() == 3
    _materialize_ghost(w.engine, w.pid)
    rc = w.main(["release", "--program", w.pid, "--actor", "op", "--reason", "r"])
    assert rc == 0
    assert w.hold() is None
    assert len(w.releases()) == 1
    assert _refused_events(w) == []
    assert w.tick() != 3
    assert w.hold() is None
    assert len(_held_events(w)) == 1


def test_resume_succeeds_once_nodes_present(tmp_path, monkeypatch):
    """SIMULATION E14: once the missing node exists, resume clears the hold."""
    _local(monkeypatch)
    w = _World(tmp_path)
    assert w.tick() == 3
    _materialize_ghost(w.engine, w.pid)
    assert w.main(["resume", "--program", w.pid]) == 0
    assert w.hold() is None


def test_operator_hold_not_overwritten(tmp_path, monkeypatch):
    """SIMULATION E14 + B48: an existing operator hold is never overwritten by the
    missing-nodes reason, emits no held event, and its resume is not guarded."""
    _local(monkeypatch)
    w = _World(tmp_path)
    with Session(w.engine) as session:
        set_hold(session, program_id=w.pid, reason="disk full")
    assert w.tick() == 3
    assert w.hold().reason == "disk full"
    assert _held_events(w) == []
    assert w.main(["resume", "--program", w.pid]) == 0
    assert w.hold() is None


def test_knob_reader_defaults_on(monkeypatch):
    """SIMULATION E14: the LOCAL_BOARD_PROGRAM_NODES_HOLD reader is default-on — unset or
    blank reads on, and only an explicit false/0/no/off word reads off."""
    name = "LOCAL_BOARD_PROGRAM_NODES_HOLD"
    monkeypatch.delenv(name, raising=False)
    reset_config()
    assert config().local_board_program_nodes_hold is True
    for value in ("", "true"):
        monkeypatch.setenv(name, value)
        reset_config()
        assert config().local_board_program_nodes_hold is True
    for value in ("false", "0", "no", "off", " False "):
        monkeypatch.setenv(name, value)
        reset_config()
        assert config().local_board_program_nodes_hold is False


def test_knob_unset_holds_program_when_nodes_missing(tmp_path, monkeypatch):
    """SIMULATION E14 + B48: BOARD_BACKEND=local with the knob unset holds the program
    whose persisted nodes are missing, with one typed held event naming them."""
    monkeypatch.setenv("BOARD_BACKEND", "local")
    monkeypatch.delenv("LOCAL_BOARD_PROGRAM_NODES_HOLD", raising=False)
    reset_config()
    w = _World(tmp_path)
    assert w.tick() == 3
    assert w.recorder.calls == []
    assert w.hold().reason == HOLD_REASON
    (event,) = _held_events(w)
    assert event["detail"]["missing_issue_ids"] == [GHOST]


def test_unset_backend_holds_like_local(tmp_path, monkeypatch):
    """SIMULATION E14 (board-unset-means-local-everywhere): knob on and BOARD_BACKEND unset
    takes the local-board path, so tick holds the program with missing nodes."""
    monkeypatch.setenv("LOCAL_BOARD_PROGRAM_NODES_HOLD", "true")
    reset_config()
    w = _World(tmp_path)
    assert w.tick() == 3
    assert w.hold().reason == HOLD_REASON
