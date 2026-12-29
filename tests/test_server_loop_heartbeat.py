"""server-loop-heartbeat-isolation: reconciler background loop emits a typed
per-pass heartbeat and isolates each sub-pass behind a typed pass_failed event so
one raising pass never starves the others (SIMULATION R1; no-silent-seams B48).
"""
import threading

import pytest

import loom.core.gc as _gc
import loom.plan.idle_advance as _idle
from loom.config import reset_config
from loom.core import reconciler
from loom.core.events import (
    EventLedger,
    event_server_loop_heartbeat,
    event_server_loop_pass_failed,
)
from loom.programs import completion_on_idle
from loom.server.app import reconciler_loop

pytestmark = pytest.mark.unit


def _join_loop():
    for t in threading.enumerate():
        if t.name == "loom-reconciler":
            t.join(timeout=5.0)


def _events(tmp_path):
    return EventLedger(tmp_path / "state" / "events.jsonl").read()


def test_heartbeat_event_emitted_once_per_pass(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "ckpt.sqlite"))
    reset_config()
    monkeypatch.setattr(reconciler, "tick", lambda *a, **kw: None)
    monkeypatch.setattr(reconciler, "repause_misclassified_substrate_runs",
                        lambda *a, **kw: None)
    monkeypatch.setattr(completion_on_idle, "redispatch_stale_attempts", lambda *a, **kw: [])
    monkeypatch.setattr(_idle, "advance_idle_programs", lambda *a, **kw: None)
    monkeypatch.setattr(_gc, "run_gc", lambda *a, **kw: None)
    try:
        reconciler_loop("eng", "run", "plane", interval_sec=0.0,
                        sleep=lambda s: None, max_ticks=3)()
        _join_loop()
        beats = [e for e in _events(tmp_path)
                 if e["kind"] == event_server_loop_heartbeat]
    finally:
        reset_config()
    assert [b["detail"]["tick"] for b in beats] == [0, 1, 2]  # once per pass, monotonic


def test_raising_gc_isolated_others_run_and_heartbeat_advances(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "ckpt.sqlite"))
    reset_config()
    ran = []
    monkeypatch.setattr(reconciler, "tick",
                        lambda *a, **kw: ran.append("reap"))  # reap runs inside tick
    monkeypatch.setattr(reconciler, "repause_misclassified_substrate_runs",
                        lambda *a, **kw: None)
    monkeypatch.setattr(completion_on_idle, "redispatch_stale_attempts", lambda *a, **kw: [])
    monkeypatch.setattr(_idle, "advance_idle_programs",
                        lambda *a, **kw: ran.append("idle"))

    def _boom(*a, **kw):
        raise RuntimeError("worktree remove: GitError")

    monkeypatch.setattr(_gc, "run_gc", _boom)
    try:
        reconciler_loop("eng", "run", "plane", interval_sec=0.0,
                        sleep=lambda s: None, max_ticks=1)()
        _join_loop()
        evs = _events(tmp_path)
    finally:
        reset_config()
    fails = [e for e in evs if e["kind"] == event_server_loop_pass_failed]
    assert [f["detail"]["pass"] for f in fails] == ["gc"]      # (a) pass_failed for gc
    assert fails[0]["detail"]["exc"] == "RuntimeError"
    assert ran == ["reap", "idle"]                             # (b) reap + idle still run
    assert any(e["kind"] == event_server_loop_heartbeat for e in evs)  # (c) heartbeat advanced
