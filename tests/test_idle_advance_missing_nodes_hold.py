"""Hermetic unit tests for the idle-advance missing-nodes hold
(plan idle-advance-missing-nodes-hold). SIMULATION E14: a program whose persisted
nodes are absent from the local board is an ENVIRONMENT failure — the server idle
advance holds it at admission with the same guard tick/execute use, so it is never
dispatched (P-EXEC-06). Event tests also cite B48 (typed loud-flagging).
"""
from __future__ import annotations

import json

import pytest
from sqlmodel import Session

from loom.config import reset_config
from loom.core.events import EventLedger, event_program_held_local_board_nodes_missing
from loom.local_board import LocalBoard
from loom.plan import idle_advance
from loom.plan.contracts import ProgramBrief
from loom.plan.edges import get_hold, set_issue_advances, set_program_source
from loom.plan.executor import LaunchOutcome
from loom.plan.idle_advance import advance_idle_programs
from loom.plan.local_board_program_hold import HOLD_REASON, PATH_IDLE_ADVANCE
from loom.plane.schemas import IssueCreate, ProjectCreate
from loom.storage import init_db, make_engine

pytestmark = pytest.mark.unit

GHOST = "ghost-iss"
REPO = "https://example.com/r"


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "ckpt" / "graph.db"))
    monkeypatch.setenv("LOOM_PROGRAM_LEASE_DIR", str(tmp_path / "leases"))
    monkeypatch.delenv("BOARD_BACKEND", raising=False)
    monkeypatch.delenv("LOCAL_BOARD_PROGRAM_NODES_HOLD", raising=False)
    monkeypatch.setenv("PROGRAM_ADVANCE_NONBLOCKING", "false")
    reset_config()
    yield
    reset_config()


class _Recorder:
    def __init__(self):
        self.calls: list[str] = []

    def __call__(self, issue_id: str, _name: str, _brief_html: str) -> LaunchOutcome:
        self.calls.append(issue_id)
        return LaunchOutcome(issue_id=issue_id, success=True, run_id=f"run-{issue_id}")


class _World:
    def __init__(self, tmp_path, monkeypatch):
        self.engine = make_engine(f"sqlite:///{tmp_path}/loom.db")
        init_db(self.engine)
        board = LocalBoard(self.engine)
        self.pid = board.create_project(ProjectCreate(name="p", identifier="IMN")).id
        real = board.create_issue(self.pid, IssueCreate(name="a")).id
        brief = ProgramBrief(
            goal="g", config_answers={"program": "g", "repo": REPO, "user_id": "u"},
        ).model_dump_json()
        with Session(self.engine) as session:
            set_issue_advances(session, program_id=self.pid, issue_id=real, advances=[])
            set_issue_advances(session, program_id=self.pid, issue_id=GHOST, advances=[])
            set_program_source(session, program_id=self.pid, repo=REPO, brief_json=brief)
        self.ledger_path = tmp_path / "ev.jsonl"
        self.ledger = EventLedger(self.ledger_path)
        self.recorder = _Recorder()
        self.drives: list[str] = []
        original = idle_advance.program_tick_drive

        def _spy(engine, plane, pid, **kwargs):
            self.drives.append(pid)
            return original(engine, plane, pid, **kwargs)

        monkeypatch.setattr(idle_advance, "program_tick_drive", _spy)

    def advance(self) -> None:
        advance_idle_programs(
            self.engine, None, LocalBoard(self.engine), ledger=self.ledger,
            launch_factory=lambda *_a: self.recorder, restart_pending=lambda: False,
        )

    def hold(self):
        with Session(self.engine) as session:
            return get_hold(session, self.pid)

    def held_events(self) -> list[dict]:
        if not self.ledger_path.exists():
            return []
        rows = [json.loads(line) for line in self.ledger_path.read_text().splitlines()
                if line.strip()]
        return [r for r in rows if r["kind"] == event_program_held_local_board_nodes_missing]


def _world(tmp_path, monkeypatch, *, knob: bool) -> _World:
    monkeypatch.setenv("BOARD_BACKEND", "local")
    monkeypatch.setenv("LOCAL_BOARD_PROGRAM_NODES_HOLD", "true" if knob else "false")
    reset_config()
    return _World(tmp_path, monkeypatch)


def test_idle_advance_holds_program_when_nodes_missing(tmp_path, monkeypatch):
    """SIMULATION E14 + B48 + P-EXEC-06: with the knob on, one idle pass holds the
    program before the drive, launches nothing, and emits exactly one typed held event
    naming the missing node and the idle_advance path; a second pass stays held
    without a second event and still never reaches the drive."""
    w = _world(tmp_path, monkeypatch, knob=True)
    w.advance()
    assert w.drives == []
    assert w.recorder.calls == []
    assert w.hold().reason == HOLD_REASON
    (event,) = w.held_events()
    assert event["detail"]["reason"] == HOLD_REASON
    assert event["detail"]["missing_issue_ids"] == [GHOST]
    assert event["detail"]["admission_path"] == PATH_IDLE_ADVANCE
    assert event["detail"]["admission_path"] == "idle_advance"
    assert event["detail"]["failure_class"] == "environment"
    w.advance()
    assert w.hold().reason == HOLD_REASON
    assert len(w.held_events()) == 1
    assert w.drives == []


def test_idle_advance_knob_off_is_inert(tmp_path, monkeypatch):
    """SIMULATION E14 + P-EXEC-06 regression lock: with the knob off the idle pass
    reaches the drive as before, lands no hold and emits no held event."""
    w = _world(tmp_path, monkeypatch, knob=False)
    w.advance()
    assert w.drives == [w.pid]
    assert w.hold() is None
    assert w.held_events() == []
