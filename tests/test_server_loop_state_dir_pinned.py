"""server-loop-state-dir-pinned-past-test-end: the reconciler loop pins its state dir at start; a pass that fails after the test state redirect is undone still lands its server_loop_pass_failed event in the pinned dir, never the live ledger (SIMULATION R1; no-silent-seams B48)."""

import threading
from pathlib import Path

import pytest

import loom.core.gc as _gc
import loom.plan.idle_advance as _idle
from loom import liveness
from loom.config import reset_config
from loom.core import reconciler
from loom.core.events import EventLedger, event_server_loop_heartbeat, event_server_loop_pass_failed
from loom.programs import completion_on_idle
from loom.server.app import reconciler_loop

pytestmark = pytest.mark.unit


def _join_loop():
    for t in threading.enumerate():
        if t.name == "loom-reconciler":
            t.join(timeout=10.0)


def _files(root: Path) -> list[Path]:
    return sorted(p for p in root.rglob("*") if p.is_file())


def test_late_failing_pass_writes_only_to_pinned_state_dir(tmp_path, monkeypatch):
    """SIMULATION R1: a loop started under a test state dir keeps writing pass-failure and heartbeat events there after the redirect is undone (teardown-equivalent) and the resolution points at a stand-in live dir."""
    pinned = tmp_path / "pinned"
    live = tmp_path / "live"
    live.mkdir()
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(pinned / "state" / "ckpt.sqlite"))
    monkeypatch.setattr(liveness, "LIVENESS_DIR", pinned / "liveness")
    reset_config()

    monkeypatch.setattr(reconciler, "tick", lambda *a, **kw: None)
    monkeypatch.setattr(reconciler, "repause_misclassified_substrate_runs", lambda *a, **kw: None)
    monkeypatch.setattr(_idle, "advance_idle_programs", lambda *a, **kw: None)
    monkeypatch.setattr(completion_on_idle, "redispatch_stale_attempts", lambda *a, **kw: [])

    def _boom(*a, **kw):
        raise RuntimeError("late gc failure")

    monkeypatch.setattr(_gc, "run_gc", _boom)

    first_pass_done = threading.Event()
    resume = threading.Event()

    def _sleep(_s):
        if not first_pass_done.is_set():
            first_pass_done.set()
            resume.wait(timeout=10.0)

    try:
        reconciler_loop("eng", "run", "plane", interval_sec=0.0, sleep=_sleep, max_ticks=2)()
        assert first_pass_done.wait(timeout=10.0)
        # Teardown-equivalent restore, pointed at the stand-in live dir.
        monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(live / "state" / "ckpt.sqlite"))
        monkeypatch.setattr(liveness, "LIVENESS_DIR", live / "liveness")
        reset_config()
        resume.set()
        _join_loop()
        assert not any(t.name == "loom-reconciler" and t.is_alive() for t in threading.enumerate())
    finally:
        resume.set()
        _join_loop()
        reset_config()

    evs = EventLedger(pinned / "state" / "events.jsonl").read()
    fails = [e for e in evs if e["kind"] == event_server_loop_pass_failed]
    assert [f["detail"]["pass"] for f in fails] == ["gc", "gc"]  # the second one is the late pass
    assert [e["detail"]["tick"] for e in evs if e["kind"] == event_server_loop_heartbeat] == [0, 1]
    assert _files(live) == []
    assert all(p.is_relative_to(pinned) for p in _files(tmp_path))
