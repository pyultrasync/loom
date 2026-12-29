"""SIMULATION E13 — substrate-limit resource-state reclassification."""

import pytest
from sqlmodel import Session

from loom.core import reconciler
from loom.core.events import EventLedger
from loom.resources import parse_reset_ts
from loom.storage import Run, RunStatus, init_db, make_engine

pytestmark = pytest.mark.unit

FIXED_NOW = 1_700_000_000.0
WEEKLY_TEXT = (
    "Traceback (most recent call last):\n"
    "RuntimeError: You've hit your weekly limit · resets 3pm (America/Toronto)"
)


def _mk_engine(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    return engine


def _add_run(engine, *, run_id, status, failure_class, pending_gate=None):
    with Session(engine) as session:
        session.add(Run(
            run_id=run_id, user_id="u", repo_url="r",
            program_id="prog-1", status=status,
            failure_class=failure_class,
            pending_gate=pending_gate or {},
        ))
        session.commit()


def _ledger(tmp_path):
    return EventLedger(tmp_path / "events.jsonl", now=lambda: FIXED_NOW)


def test_incident_weekly_limit_repaused_to_resource_paused(tmp_path):
    engine = _mk_engine(tmp_path)
    _add_run(engine, run_id="r1", status=RunStatus.failed, failure_class="work")
    led = _ledger(tmp_path)
    led.append(kind="run_failure", run_id="r1", detail={"error_tail": WEEKLY_TEXT})
    out = reconciler.repause_misclassified_substrate_runs(engine, ledger=led, now=lambda: FIXED_NOW)
    assert out == ["r1"]
    with Session(engine) as s:
        run = s.get(Run, "r1")
    assert run.status == RunStatus.resource_paused
    assert run.failure_class == "resource"
    expected = parse_reset_ts(WEEKLY_TEXT, now=FIXED_NOW)
    assert expected is not None
    assert run.pending_gate["resume_after"] == expected
    assert any(e["kind"] == "run_repaused_substrate_limit" and e["run_id"] == "r1" for e in led.read())


def test_non_marker_failure_left_untouched(tmp_path):
    engine = _mk_engine(tmp_path)
    _add_run(engine, run_id="r2", status=RunStatus.failed, failure_class="work")
    led = _ledger(tmp_path)
    led.append(kind="run_failure", run_id="r2", detail={"error_tail": "RuntimeError: could not apply patch (merge conflict)"})
    out = reconciler.repause_misclassified_substrate_runs(engine, ledger=led, now=lambda: FIXED_NOW)
    assert out == []
    with Session(engine) as s:
        run = s.get(Run, "r2")
    assert run.status == RunStatus.failed
    assert run.failure_class == "work"
    assert not any(e["kind"] == "run_repaused_substrate_limit" for e in led.read())


def test_excludes_non_work_and_non_failed(tmp_path):
    engine = _mk_engine(tmp_path)
    _add_run(engine, run_id="r3", status=RunStatus.failed, failure_class="environment")
    _add_run(engine, run_id="r4", status=RunStatus.done, failure_class="work")
    led = _ledger(tmp_path)
    led.append(kind="run_failure", run_id="r3", detail={"error_tail": WEEKLY_TEXT})
    led.append(kind="run_failure", run_id="r4", detail={"error_tail": WEEKLY_TEXT})
    out = reconciler.repause_misclassified_substrate_runs(engine, ledger=led, now=lambda: FIXED_NOW)
    assert out == []
    with Session(engine) as s:
        r3 = s.get(Run, "r3")
        r4 = s.get(Run, "r4")
    assert r3.status == RunStatus.failed and r3.failure_class == "environment"
    assert r4.status == RunStatus.done and r4.failure_class == "work"


def test_repaused_run_is_relaunch_eligible_after_reset(tmp_path):
    engine = _mk_engine(tmp_path)
    _add_run(engine, run_id="r1", status=RunStatus.failed, failure_class="work")
    led = _ledger(tmp_path)
    led.append(kind="run_failure", run_id="r1", detail={"error_tail": WEEKLY_TEXT})
    reconciler.repause_misclassified_substrate_runs(engine, ledger=led, now=lambda: FIXED_NOW)
    expected = parse_reset_ts(WEEKLY_TEXT, now=FIXED_NOW)
    decision = reconciler._resource_resume_decision(
        attempts=0, updated_ts=0.0, resume_after=expected,
        pending_gate={"resume_after": expected},
        now=lambda: expected + 1,
        wall_now=lambda: 10**12,
        cooldown=10, max_hold=10**9,
    )
    assert decision == "resume"


def test_no_candidates_skips_ledger_read(tmp_path):
    """With no failed/work run the pass returns [] WITHOUT reading the ledger (the
    production ledger is MBs; the pass runs every reconciler tick)."""
    engine = _mk_engine(tmp_path)
    _add_run(engine, run_id="ok", status=RunStatus.done, failure_class=None)

    class _Boom:
        def read(self):
            raise AssertionError("ledger must not be read with zero candidates")

    assert reconciler.repause_misclassified_substrate_runs(
        engine, ledger=_Boom(), now=lambda: FIXED_NOW) == []


# ── production wiring: loom.server.app.reconciler_loop ─────────────────────

def _drive_loop(monkeypatch, ticks):
    """Run reconciler_loop for `ticks` bounded, instant iterations with tick/idle
    advance faked (the reconciler thread is joined so assertions see every tick)."""
    import threading

    import loom.plan.idle_advance as _idle
    from loom.server.app import reconciler_loop

    monkeypatch.setattr(reconciler, "tick", lambda *a, **kw: None)
    monkeypatch.setattr(_idle, "advance_idle_programs", lambda *a, **kw: None)
    start = reconciler_loop("eng", "run", "plane", interval_sec=0.0,
                            sleep=lambda s: None, max_ticks=ticks)
    start()
    for t in threading.enumerate():
        if t.name == "loom-reconciler":
            t.join(timeout=5.0)


def test_reconciler_loop_runs_repause_pass_every_tick_by_default(tmp_path, monkeypatch):
    """Default knob (ON): reconciler_loop calls repause_misclassified_substrate_runs
    once per tick on the loop's engine — the pass shipped with zero production
    callers in #378; this test fails if the loop->repause call is removed."""
    from loom.config import reset_config

    monkeypatch.delenv("RECONCILER_SUBSTRATE_REPAUSE", raising=False)
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "ckpt.sqlite"))
    reset_config()
    calls: list = []
    monkeypatch.setattr(reconciler, "repause_misclassified_substrate_runs",
                        lambda engine, **kw: calls.append(engine))
    try:
        _drive_loop(monkeypatch, ticks=2)
    finally:
        reset_config()
    assert calls == ["eng", "eng"]
    from loom.core.events import event_reconciler_substrate_repause_skipped
    events = EventLedger(tmp_path / "state" / "events.jsonl").read()
    skips = [e for e in events
             if e["kind"] == event_reconciler_substrate_repause_skipped]
    assert skips == []  # knob ON -> no skip event (heartbeat events may coexist)


def test_reconciler_loop_knob_off_skips_with_one_typed_event(tmp_path, monkeypatch):
    """RECONCILER_SUBSTRATE_REPAUSE=false: the pass never runs and exactly ONE typed
    reconciler_substrate_repause_skipped event lands per loop (inertness lock)."""
    from loom.config import reset_config
    from loom.core.events import event_reconciler_substrate_repause_skipped

    monkeypatch.setenv("RECONCILER_SUBSTRATE_REPAUSE", "false")
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "ckpt.sqlite"))
    reset_config()
    calls: list = []
    monkeypatch.setattr(reconciler, "repause_misclassified_substrate_runs",
                        lambda engine, **kw: calls.append(engine))
    try:
        _drive_loop(monkeypatch, ticks=3)
    finally:
        reset_config()
    assert calls == []
    events = EventLedger(tmp_path / "state" / "events.jsonl").read()
    skips = [e for e in events if e["kind"] == event_reconciler_substrate_repause_skipped]
    assert len(skips) == 1
    assert skips[0]["detail"] == {"knob": "RECONCILER_SUBSTRATE_REPAUSE", "value": False}
