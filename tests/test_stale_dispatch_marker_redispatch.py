"""Hermetic tests for stale-dispatch-marker-redispatch: with COMPLETION_ATTEMPT_REDISPATCH_STALE
on (the default: unset or blank = on), once per server start a completion attempt whose marker still reads 'dispatched' and is
older than COMPLETION_ATTEMPT_ACTIVE_WINDOW_SEC (the restart guard's window) is re-dispatched
exactly once — marker rewritten first (redispatched=True), one typed event, then the spawn.
An explicit off is inert.

SIMULATION R1 (server restart mid-run)."""
from __future__ import annotations

import json
import threading

import pytest
from sqlmodel import Session as DBSession

import loom.core.gc as _gc
import loom.plan.idle_advance as _idle
from loom import liveness
from loom.config import Config, reset_config
from loom.core import reconciler
from loom.core.events import (
    EventLedger,
    event_program_completion_attempt_redispatch_skipped,
    event_program_completion_attempt_redispatched,
)
from loom.plan.contracts import ProgramBrief, UseCase
from loom.plan.edges import set_program_source
from loom.programs import completion_on_idle
from loom.programs.completion_on_idle import (
    REDISPATCH_REASON,
    attempt_path,
    read_attempt,
    redispatch_stale_attempts,
)
from loom.server.app import reconciler_loop
from loom.storage import init_db, make_engine

pytestmark = pytest.mark.unit

_REPO = "https://github.com/o/r"
_PID = "prog-stale"
NOW = 10_000.0


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setattr("loom.config.load_dotenv", lambda *a, **k: None)
    monkeypatch.delenv("COMPLETION_ATTEMPT_REDISPATCH_STALE", raising=False)
    monkeypatch.delenv("COMPLETION_ATTEMPT_ACTIVE_WINDOW_SEC", raising=False)
    monkeypatch.setenv("LOOM_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "checkpoints.sqlite"))
    reset_config()
    yield
    reset_config()


def _knob_on(monkeypatch) -> None:
    monkeypatch.setenv("COMPLETION_ATTEMPT_REDISPATCH_STALE", "true")
    reset_config()


def _seed(engine, pid: str) -> None:
    brief = ProgramBrief(goal="g", config_answers={"program": "bat", "user_id": "u"},
                         use_cases=[UseCase(id="uc-1", actor="a", scenario="s",
                                            expected_outcome="o")])
    with DBSession(engine) as s:
        set_program_source(s, program_id=pid, repo=_REPO, brief_json=brief.model_dump_json())


def _marker(state, pid: str, ts, **extra) -> None:
    path = attempt_path(state, pid)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"program_id": pid, "outcome": "dispatched", "ts": ts, "battery": "bat",
               "repo": _REPO, **extra}
    path.write_text(json.dumps(payload), encoding="utf-8")


class _Harness:
    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.state = tmp_path / "state"
        self.engine = make_engine(f"sqlite:///{tmp_path}/loom.db")
        init_db(self.engine)
        _seed(self.engine, _PID)
        self.ledger = EventLedger(tmp_path / "events.jsonl")
        self.spawned: list = []

    def spawn(self, name, fn):
        self.spawned.append((name, fn))

    def run(self, now=NOW, spawn=None):
        return redispatch_stale_attempts(
            self.engine, ledger=self.ledger, state_dir=self.state,
            proof_dir=self.tmp / "proofs", battery_root=self.tmp / "battery",
            spawn=spawn or self.spawn, now=lambda: now)

    def events(self, kind):
        return [e for e in self.ledger.read() if e["kind"] == kind]

    def marker_bytes(self, pid=_PID):
        return attempt_path(self.state, pid).read_bytes()


def test_stale_marker_redispatched_once(tmp_path, monkeypatch):
    """R1: a dispatched marker past the window is re-dispatched once, marker rewritten."""
    _knob_on(monkeypatch)
    h = _Harness(tmp_path)
    _marker(h.state, _PID, NOW - 1801)
    assert h.run() == [_PID]
    assert [n for n, _ in h.spawned] == ["loom-completion-" + _PID]
    evs = h.events(event_program_completion_attempt_redispatched)
    assert len(evs) == 1
    ev = evs[0]
    assert ev["run_id"] == ev["plan_slug"] == _PID
    assert ev["detail"]["attempt_id"] == _PID
    assert ev["detail"]["marker_age_sec"] == 1801.0
    assert ev["detail"]["window_sec"] == 1800
    assert ev["detail"]["reason"] == REDISPATCH_REASON
    assert h.events(event_program_completion_attempt_redispatch_skipped) == []
    att = read_attempt(h.state, _PID)
    assert att["outcome"] == "dispatched"
    assert att["redispatched"] is True
    assert att["redispatched_from_ts"] == NOW - 1801
    assert att["ts"] == NOW
    assert att["battery"] == "bat"
    assert att["repo"] == _REPO


def test_marker_inside_window_not_redispatched(tmp_path, monkeypatch):
    """R1: a marker inside the active window may still have a live worker — untouched."""
    _knob_on(monkeypatch)
    h = _Harness(tmp_path)
    _marker(h.state, _PID, NOW - 100)
    before = h.marker_bytes()
    assert h.run() == []
    assert h.spawned == []
    assert h.events(event_program_completion_attempt_redispatched) == []
    assert h.events(event_program_completion_attempt_redispatch_skipped) == []
    assert h.marker_bytes() == before


def test_second_restart_after_redispatch_is_inert(tmp_path, monkeypatch):
    """R1: a second restart never re-dispatches an already re-dispatched attempt."""
    _knob_on(monkeypatch)
    h = _Harness(tmp_path)
    _marker(h.state, _PID, NOW - 1801)
    assert h.run() == [_PID]
    assert h.run(now=NOW + 10_000) == []
    assert len(h.spawned) == 1
    assert len(h.events(event_program_completion_attempt_redispatched)) == 1
    assert h.events(event_program_completion_attempt_redispatch_skipped) == []


def test_switch_off_is_inert(tmp_path, monkeypatch):
    """R1: knob explicitly off returns [] before reading any program source or marker."""
    monkeypatch.setenv("COMPLETION_ATTEMPT_REDISPATCH_STALE", "false")
    reset_config()
    h = _Harness(tmp_path)
    _marker(h.state, _PID, NOW - 5000)
    before = h.marker_bytes()

    def _boom(*_a, **_k):
        raise AssertionError("switch off must not list program sources")

    monkeypatch.setattr(completion_on_idle, "list_program_sources", _boom)
    assert h.run() == []
    assert h.spawned == []
    assert h.events(event_program_completion_attempt_redispatched) == []
    assert h.events(event_program_completion_attempt_redispatch_skipped) == []
    assert h.marker_bytes() == before


def test_marker_written_before_spawn(tmp_path, monkeypatch):
    """R1: the redispatched=True marker is durable before the worker spawns."""
    _knob_on(monkeypatch)
    h = _Harness(tmp_path)
    _marker(h.state, _PID, NOW - 1801)
    seen: list = []

    def _spawn(_name, _fn):
        seen.append(read_attempt(h.state, _PID).get("redispatched"))

    assert h.run(spawn=_spawn) == [_PID]
    assert seen == [True]


def test_window_read_from_restart_guard_setting(tmp_path, monkeypatch):
    """R1: the stale boundary is the restart guard's COMPLETION_ATTEMPT_ACTIVE_WINDOW_SEC."""
    monkeypatch.setenv("COMPLETION_ATTEMPT_ACTIVE_WINDOW_SEC", "100")
    _knob_on(monkeypatch)
    h = _Harness(tmp_path)
    pid_b = "prog-fresh"
    _seed(h.engine, pid_b)
    _marker(h.state, _PID, NOW - 150)
    _marker(h.state, pid_b, NOW - 50)
    active = liveness.completion_attempt_blocks(h.state, now=lambda: NOW, enabled=True)
    active_ids = [a["program_id"] for a in active]
    assert pid_b in active_ids
    assert _PID not in active_ids
    assert h.run() == [_PID]


def test_stale_marker_missing_repo_emits_skip(tmp_path, monkeypatch):
    """R1: a stale marker lacking its repo is a typed skip, never a silent one."""
    _knob_on(monkeypatch)
    h = _Harness(tmp_path)
    path = attempt_path(h.state, _PID)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"program_id": _PID, "outcome": "dispatched",
                                "ts": NOW - 5000, "battery": "bat"}), encoding="utf-8")
    before = h.marker_bytes()
    assert h.run() == []
    assert h.spawned == []
    skips = h.events(event_program_completion_attempt_redispatch_skipped)
    assert [s["detail"]["reason"] for s in skips] == ["marker-missing-battery-or-repo"]
    assert h.marker_bytes() == before


def test_non_dispatched_marker_ignored(tmp_path, monkeypatch):
    """R1: a terminal (non-dispatched) marker is never re-dispatched."""
    _knob_on(monkeypatch)
    h = _Harness(tmp_path)
    _marker(h.state, _PID, NOW - 5000, outcome="red")
    assert h.run() == []
    assert h.spawned == []
    assert h.events(event_program_completion_attempt_redispatched) == []
    assert h.events(event_program_completion_attempt_redispatch_skipped) == []


def test_reconciler_loop_runs_redispatch_once_per_start(tmp_path, monkeypatch):
    """R1: the reconciler loop runs the re-dispatch pass once per start, never per tick."""
    monkeypatch.setattr(reconciler, "tick", lambda *a, **kw: None)
    monkeypatch.setattr(reconciler, "repause_misclassified_substrate_runs",
                        lambda *a, **kw: None)
    monkeypatch.setattr(_idle, "advance_idle_programs", lambda *a, **kw: None)
    monkeypatch.setattr(_gc, "run_gc", lambda *a, **kw: None)
    calls: list = []
    monkeypatch.setattr(completion_on_idle, "redispatch_stale_attempts",
                        lambda *a, **kw: calls.append(1) or [])
    reconciler_loop("eng", "run", "plane", interval_sec=0.0,
                    sleep=lambda s: None, max_ticks=3)()
    for t in threading.enumerate():
        if t.name == "loom-reconciler":
            t.join(timeout=5.0)
    assert len(calls) == 1


def test_stale_marker_redispatched_when_unset(tmp_path, monkeypatch):
    """R1: knob unset (the default) -> a stale dispatched marker is re-dispatched once."""
    h = _Harness(tmp_path)
    _marker(h.state, _PID, NOW - 1801)
    assert h.run() == [_PID]
    assert [n for n, _ in h.spawned] == ["loom-completion-" + _PID]
    assert len(h.events(event_program_completion_attempt_redispatched)) == 1
    assert read_attempt(h.state, _PID)["redispatched"] is True


def test_switch_reader_defaults_on(monkeypatch):
    """R1: default-on reader: unset or blank reads on; an explicit false/0/no/off
    (case- and whitespace-insensitive) reads off."""
    monkeypatch.delenv("COMPLETION_ATTEMPT_REDISPATCH_STALE", raising=False)
    assert Config().completion_attempt_redispatch_stale is True
    for raw, want in (("", True), ("true", True), ("false", False), ("0", False),
                      ("no", False), ("off", False), (" OFF ", False)):
        monkeypatch.setenv("COMPLETION_ATTEMPT_REDISPATCH_STALE", raw)
        assert Config().completion_attempt_redispatch_stale is want, raw
