"""SIMULATION E13 (resource_paused) / E10 (quota_paused) — held-program paused-run
notice: a paused run whose program carries a durable ProgramHold is REPORTED once per
(run, hold epoch) via a typed event and its attention entry; status and updated_ts are
never touched."""

import pytest
import sqlalchemy.exc
from sqlmodel import Session

from loom.core import reconciler
from loom.core.attention import HELD_PROGRAM_NOTICE_KEY, aggregate_attention
from loom.core.events import (
    EventLedger,
    event_held_program_check_skipped,
    event_held_program_paused_run,
    event_held_program_paused_run_cleared,
)
from loom.plan import edges
from loom.storage import Run, RunStatus, init_db, make_engine

pytestmark = pytest.mark.unit

FIXED_NOW = 1_700_000_000.0
HOLD_REASON = "operator freeze for audit"
T1 = 1_600_000_000.0
T2 = 1_600_000_500.0


def _mk_engine(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    return engine


def _add_run(engine, *, run_id, status, program_id, pending_gate=None, updated_ts=123.0):
    with Session(engine) as session:
        session.add(Run(
            run_id=run_id, user_id="u", repo_url="r",
            program_id=program_id, status=status,
            pending_gate=pending_gate or {},
            updated_ts=updated_ts,
        ))
        session.commit()


def _ledger(tmp_path):
    return EventLedger(tmp_path / "events.jsonl", now=lambda: FIXED_NOW)


def _kinds(led, kind):
    return [e for e in led.read() if e["kind"] == kind]


def _hold(engine, program_id, reason=HOLD_REASON, at=T1):
    with Session(engine) as session:
        edges.set_hold(session, program_id=program_id, reason=reason, now=lambda: at)


def _run_row(engine, run_id):
    with Session(engine) as session:
        run = session.get(Run, run_id)
        return run.status, run.updated_ts, dict(run.pending_gate or {})


def _pass(engine, led):
    return reconciler.report_held_program_paused_runs(engine, ledger=led, now=lambda: FIXED_NOW)


def _attention_detail(engine, run_id, status):
    _, _, gate = _run_row(engine, run_id)
    items = aggregate_attention([{"run_id": run_id, "status": status, "need": "n"}],
                                pending_gates={run_id: gate})
    assert len(items) == 1
    return items[0].detail


def test_held_program_paused_runs_reported_once_status_unchanged(tmp_path):
    engine = _mk_engine(tmp_path)
    _hold(engine, "prog-held")
    seeded = {
        "rp": (RunStatus.resource_paused, "prog-held", 10.0),
        "qp": (RunStatus.quota_paused, "prog-held", 20.0),
        "free": (RunStatus.resource_paused, "prog-free", 30.0),
        "live": (RunStatus.running, "prog-held", 40.0),
    }
    for run_id, (status, program_id, ts) in seeded.items():
        _add_run(engine, run_id=run_id, status=status, program_id=program_id, updated_ts=ts)
    led = _ledger(tmp_path)
    first = _pass(engine, led)
    second = _pass(engine, led)
    assert sorted(first) == ["qp", "rp"]
    assert second == []
    events = _kinds(led, event_held_program_paused_run)
    assert sorted(e["run_id"] for e in events) == ["qp", "rp"]
    for e in events:
        assert e["detail"]["program_id"] == "prog-held"
        assert e["detail"]["hold_reason"] == HOLD_REASON
        assert e["detail"]["run_id"] == e["run_id"]
    for run_id, (status, _, ts) in seeded.items():
        got_status, got_ts, _ = _run_row(engine, run_id)
        assert got_status == status
        assert got_ts == ts


def test_attention_entry_names_hold(tmp_path):
    engine = _mk_engine(tmp_path)
    _hold(engine, "prog-held")
    _add_run(engine, run_id="rp", status=RunStatus.resource_paused, program_id="prog-held")
    _pass(engine, _ledger(tmp_path))
    detail = _attention_detail(engine, "rp", "resource_paused")
    assert HOLD_REASON in detail
    assert "prog-held" in detail


def test_unheld_program_paused_run_no_event_attention_unchanged(tmp_path):
    engine = _mk_engine(tmp_path)
    _add_run(engine, run_id="free", status=RunStatus.resource_paused, program_id="prog-free")
    before = _attention_detail(engine, "free", "resource_paused")
    led = _ledger(tmp_path)
    assert _pass(engine, led) == []
    after = _attention_detail(engine, "free", "resource_paused")
    assert before == after == "n"
    _, _, gate = _run_row(engine, "free")
    assert gate == {}
    for kind in (event_held_program_paused_run, event_held_program_paused_run_cleared,
                 event_held_program_check_skipped):
        assert _kinds(led, kind) == []


def test_empty_hold_reason_uses_placeholder(tmp_path):
    engine = _mk_engine(tmp_path)
    _hold(engine, "prog-held", reason="")
    _add_run(engine, run_id="rp", status=RunStatus.resource_paused, program_id="prog-held")
    led = _ledger(tmp_path)
    assert _pass(engine, led) == ["rp"]
    [event] = _kinds(led, event_held_program_paused_run)
    assert event["detail"]["hold_reason"] == reconciler.HOLD_REASON_EMPTY
    assert event["detail"]["hold_reason_recorded"] is False
    assert reconciler.HOLD_REASON_EMPTY in _attention_detail(engine, "rp", "resource_paused")


def test_rehold_after_release_reports_again(tmp_path):
    engine = _mk_engine(tmp_path)
    _hold(engine, "prog-held", at=T1)
    _add_run(engine, run_id="rp", status=RunStatus.resource_paused, program_id="prog-held")
    led = _ledger(tmp_path)
    assert _pass(engine, led) == ["rp"]
    assert len(_kinds(led, event_held_program_paused_run)) == 1

    with Session(engine) as session:
        edges.clear_hold(session, "prog-held")
    assert _pass(engine, led) == []
    [cleared] = _kinds(led, event_held_program_paused_run_cleared)
    assert cleared["run_id"] == "rp"
    assert cleared["detail"]["prior_held_at"] == T1
    _, _, gate = _run_row(engine, "rp")
    assert HELD_PROGRAM_NOTICE_KEY not in gate

    _hold(engine, "prog-held", at=T2)
    assert _pass(engine, led) == ["rp"]
    events = _kinds(led, event_held_program_paused_run)
    assert len(events) == 2
    assert events[-1]["detail"]["held_at"] == T2
    status, ts, _ = _run_row(engine, "rp")
    assert status == RunStatus.resource_paused
    assert ts == 123.0


def test_unreadable_hold_is_typed_skip(tmp_path, monkeypatch):
    engine = _mk_engine(tmp_path)
    _hold(engine, "prog-held")
    _add_run(engine, run_id="rp", status=RunStatus.resource_paused, program_id="prog-held")

    def _boom(session, program_id):
        raise sqlalchemy.exc.OperationalError("select", {}, Exception("boom"))

    # get_hold is imported lazily inside the pass, so patching the SOURCE module takes effect.
    monkeypatch.setattr(edges, "get_hold", _boom)
    led = _ledger(tmp_path)
    assert _pass(engine, led) == []
    [skipped] = _kinds(led, event_held_program_check_skipped)
    assert skipped["run_id"] == "rp"
    assert "OperationalError" in skipped["detail"]["error"]
    assert _kinds(led, event_held_program_paused_run) == []
    status, ts, gate = _run_row(engine, "rp")
    assert status == RunStatus.resource_paused
    assert ts == 123.0
    assert HELD_PROGRAM_NOTICE_KEY not in gate


def test_tick_invokes_report_pass(tmp_path, monkeypatch):
    engine = _mk_engine(tmp_path)
    calls = []

    def _recorder(eng, **kwargs):
        calls.append(eng)
        return []

    monkeypatch.setattr(reconciler, "report_held_program_paused_runs", _recorder)

    class _Runner:
        def __init__(self):
            self._runs = {}

        def reap(self):
            return None

    reconciler.tick(engine, _Runner(), None, refs_for=lambda r: [])
    assert calls == [engine]
