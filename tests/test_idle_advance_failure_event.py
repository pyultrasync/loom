"""Hermetic tests for idle-pass-program-advance-failure-event: when one program's idle-pass
advance (program_tick_drive) raises, the pass records ONE typed program_advance_failed per
failure signature (exception_class + bounded reason) per program, re-records on a new
signature or after a successful advance, keeps advancing the other programs, and prunes the
signature of a removed program. Inline (non-handoff) path only; no threads, no network.

SIMULATION program-execution matrix: P-EXEC (idle-pass advance failure typed + deduplicated)."""
from __future__ import annotations

from pathlib import Path

import pytest
from sqlmodel import Session as DBSession
from sqlmodel import select

import loom.plan.idle_advance as idle
from loom.config import reset_config
from loom.core.events import EventLedger, event_program_advance_failed, event_program_idle_tick
from loom.plan.contracts import ProgramBrief
from loom.plan.edges import ProgramSource, set_program_source
from loom.plan.executor import ExecutionResult
from loom.storage import init_db, make_engine
from tests.fakes.plane import FakePlane

pytestmark = pytest.mark.unit

_REPO = "https://github.com/o/r"


@pytest.fixture(autouse=True)
def _hermetic():
    idle._HANDOFF_INFLIGHT.clear()
    idle._ADVANCE_FAILURE_SIG.clear()
    yield
    idle._HANDOFF_INFLIGHT.clear()
    idle._ADVANCE_FAILURE_SIG.clear()
    reset_config()


class _Env:
    def __init__(self, engine, ledger: EventLedger) -> None:
        self.engine = engine
        self.ledger = ledger
        self.drive: list[str] = []
        self.plan: list[BaseException | None] = [None]

    def run_pass(self, exc: BaseException | None) -> None:
        self.plan[0] = exc
        idle.advance_idle_programs(
            self.engine, runner=None, plane=FakePlane(), ledger=self.ledger,
            launch_factory=lambda *_a, **_k: (lambda *_a2, **_k2: None),
        )

    def failures(self) -> list[dict]:
        return [e for e in self.ledger.read() if e["kind"] == event_program_advance_failed]


def _setup(root: Path, monkeypatch) -> _Env:
    monkeypatch.setenv("LOOM_HOME", str(root / "home"))
    monkeypatch.setenv("LOOM_PROGRAM_LEASE_DIR", str(root / "leases"))
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(root / "state" / "checkpoints.sqlite"))
    monkeypatch.setenv("PROGRAM_ADVANCE_NONBLOCKING", "false")
    monkeypatch.setattr("loom.programs.program_evidence.default_battery_root",
                        lambda: root / "battery")
    reset_config()
    root.mkdir(parents=True, exist_ok=True)
    engine = make_engine(f"sqlite:///{root}/loom.db")
    init_db(engine)
    brief = ProgramBrief(goal="g", config_answers={"program": "p", "user_id": "u", "repo": _REPO})
    with DBSession(engine) as s:
        for pid in ("prog-bad", "prog-ok"):
            set_program_source(s, program_id=pid, repo=_REPO, brief_json=brief.model_dump_json())
    env = _Env(engine, EventLedger(root / "events.jsonl"))

    def _drive(_engine, _plane, pid, **_k):
        env.drive.append(pid)
        if pid == "prog-bad" and isinstance(env.plan[0], BaseException):
            raise env.plan[0]
        return ExecutionResult(program_id=pid, launched=[])

    monkeypatch.setattr(idle, "program_tick_drive", _drive)
    return env


def test_same_failure_three_passes_records_once_then_new_class_records_again(
        tmp_path, monkeypatch):
    """SIMULATION P-EXEC: a repeating failure signature is recorded once; the other program
    keeps advancing every pass; a new exception class records again."""
    env = _setup(tmp_path, monkeypatch)
    for _ in range(3):
        env.run_pass(RuntimeError("boom"))
    fails = env.failures()
    assert len(fails) == 1
    assert fails[0]["detail"] == {"program_id": "prog-bad", "exception_class": "RuntimeError",
                                  "reason": "boom"}
    assert fails[0]["run_id"] == "prog-bad"
    assert env.drive.count("prog-ok") == 3
    ok_ticks = [e for e in env.ledger.read()
                if e["kind"] == event_program_idle_tick
                and e["detail"].get("program_id") == "prog-ok"
                and e["detail"].get("reason") == "advanced"]
    assert len(ok_ticks) == 3

    env.run_pass(ValueError("boom"))
    fails = env.failures()
    assert len(fails) == 2
    assert fails[1]["detail"]["exception_class"] == "ValueError"


def test_fail_succeed_fail_same_signature_records_twice(tmp_path, monkeypatch):
    """SIMULATION P-EXEC: a successful advance clears the signature, so the same failure
    afterwards is recorded again."""
    env = _setup(tmp_path, monkeypatch)
    env.run_pass(RuntimeError("boom"))
    env.run_pass(None)
    env.run_pass(RuntimeError("boom"))
    assert len(env.failures()) == 2


def test_same_class_new_reason_records_again(tmp_path, monkeypatch):
    """SIMULATION P-EXEC: same exception class with a new reason is a new signature."""
    env = _setup(tmp_path, monkeypatch)
    env.run_pass(RuntimeError("a"))
    env.run_pass(RuntimeError("b"))
    fails = env.failures()
    assert len(fails) == 2
    assert [f["detail"]["reason"] for f in fails] == ["a", "b"]


def test_removed_program_signature_pruned(tmp_path, monkeypatch):
    """SIMULATION P-EXEC: a removed program's recorded signature is pruned on the next pass."""
    env = _setup(tmp_path, monkeypatch)
    env.run_pass(RuntimeError("boom"))
    assert "prog-bad" in idle._ADVANCE_FAILURE_SIG
    with DBSession(env.engine) as s:
        row = s.exec(select(ProgramSource).where(ProgramSource.program_id == "prog-bad")).one()
        s.delete(row)
        s.commit()
    env.run_pass(None)
    assert "prog-bad" not in idle._ADVANCE_FAILURE_SIG


def test_long_reason_bounded(tmp_path, monkeypatch):
    """SIMULATION P-EXEC: the recorded reason is bounded to 500 chars and dedup compares the
    bounded value, so an identical long failure is not re-recorded."""
    env = _setup(tmp_path, monkeypatch)
    env.run_pass(RuntimeError("x" * 2000))
    fails = env.failures()
    assert len(fails) == 1
    assert len(fails[0]["detail"]["reason"]) == 500
    env.run_pass(RuntimeError("x" * 2000))
    assert len(env.failures()) == 1
