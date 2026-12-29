"""Hermetic unit tests for probe-completion-announce-once (PROBE_COMPLETION_ANNOUNCE_ONCE).

All tests cite SIMULATION E14 (resource/environment-pause + resume) and use
injected seams only: no git, no network, no subprocess, injected clocks.
"""
from __future__ import annotations

import functools

import pytest

import loom.rerun_bindings as RB
from loom import config as config_mod
from loom.core.events import EventLedger, event_probe_hold_already_proven
from loom.plan.proof import CompletionProof
from loom.probe_ledger import ProbeLedger
from loom.rerun_bindings import already_proven_reader, notify_binding
from loom.rerun_watchdog import (
    COMPLETED_STOP,
    HOLD_ALREADY_PROVEN,
    HOLD_MID_EXECUTION,
    watchdog_tick,
)
from loom.storage import init_db, make_engine

pytestmark = pytest.mark.unit

# 2025-01-15 17:00:00 UTC — same stable base as tests/test_rerun_watchdog.py.
_BASE_TS = 1_736_960_400.0
_PID = "probe-1"


@pytest.fixture
def switch(monkeypatch):
    def _set(value):
        if value is None:
            monkeypatch.delenv("PROBE_COMPLETION_ANNOUNCE_ONCE", raising=False)
        else:
            monkeypatch.setenv("PROBE_COMPLETION_ANNOUNCE_ONCE", value)
        config_mod.reset_config()

    yield _set
    config_mod.reset_config()


def _proof_factory():
    dates = iter(["2025-01-15", "2025-01-16", "2025-01-17"])

    def _make_proof(_results=None):
        return CompletionProof(
            program_id=_PID,
            date=next(dates),
            probe_id="p-001",
            sha="abc123",
            timestamp="2025-01-15T17:00:00Z",
            outcome_ref="SUCCESS",
        )

    return _make_proof


def _tick(tmp_path, clock, events, status, *, completion_proof, run_battery,
          already_proven=None):
    return watchdog_tick(
        read_status=lambda: status,
        head_advanced=lambda _s: False,
        refire=lambda: pytest.fail("refire must not be called"),
        ledger=ProbeLedger(tmp_path / "ledger.jsonl", now=lambda: clock[0]),
        notify=notify_binding(events, _PID),
        completion_proof=completion_proof,
        run_battery=run_battery,
        already_proven=(already_proven if already_proven is not None
                        else already_proven_reader(events, _PID)),
        proof_dir=tmp_path / "integration",
        daily_bound=4,
        now=lambda: clock[0],
    )


def _battery_spy():
    calls: list[int] = []

    def _run():
        calls.append(1)
        return []

    return calls, _run


def _proofs(tmp_path):
    return sorted((tmp_path / "integration").glob(f"PROOF-{_PID}-*.md"))


def _rows(events):
    return [r for r in events.read() if r.get("plan_slug") == _PID]


def _events(tmp_path, clock):
    return EventLedger(tmp_path / "events.jsonl", now=lambda: clock[0])


def test_on_two_passes_prove_and_announce_once(tmp_path, switch):
    """SIMULATION E14: switch ON, two COMPLETION passes -> the first proves and
    announces, the second emits ONE typed probe_hold_already_proven and writes no
    proof, runs no battery, records no probe_completion."""
    switch("true")
    clock = [_BASE_TS]
    events = _events(tmp_path, clock)
    battery_calls, run_battery = _battery_spy()
    make_proof = _proof_factory()

    verdicts = [
        _tick(tmp_path, clock, events, "COMPLETION",
              completion_proof=make_proof, run_battery=run_battery)
        for _ in range(2)
    ]

    assert verdicts == [COMPLETED_STOP, HOLD_ALREADY_PROVEN]
    assert len(_proofs(tmp_path)) == 1
    rows = _rows(events)
    assert [r["kind"] for r in rows] == ["probe_completion", event_probe_hold_already_proven]
    assert rows[1]["detail"] == {"reason": "already-proven"}
    assert len(battery_calls) == 1


def test_off_two_passes_byte_identical_regression_lock(tmp_path, switch):
    """SIMULATION E14: switch explicitly OFF -> both COMPLETION passes prove and
    announce exactly as before; the already_proven seam is never called."""
    switch("false")
    clock = [_BASE_TS]
    events = _events(tmp_path, clock)
    _calls, run_battery = _battery_spy()
    make_proof = _proof_factory()
    seam_calls: list[int] = []

    def _spy():
        seam_calls.append(1)
        return "already-proven"

    verdicts = [
        _tick(tmp_path, clock, events, "COMPLETION", completion_proof=make_proof,
              run_battery=run_battery, already_proven=_spy)
        for _ in range(2)
    ]

    assert verdicts == [COMPLETED_STOP, COMPLETED_STOP]
    assert len(_proofs(tmp_path)) == 2
    kinds = [r["kind"] for r in _rows(events)]
    assert kinds == ["probe_completion", "probe_completion"]
    assert event_probe_hold_already_proven not in kinds
    assert seam_calls == []


def test_on_restart_still_held(tmp_path, switch):
    """SIMULATION E14: switch ON, a restart between passes (a NEW EventLedger and
    reader over the same durable path) still holds — no new proof."""
    switch("true")
    clock = [_BASE_TS]
    _calls, run_battery = _battery_spy()
    make_proof = _proof_factory()

    first = _tick(tmp_path, clock, _events(tmp_path, clock), "COMPLETION",
                  completion_proof=make_proof, run_battery=run_battery)
    restarted = _events(tmp_path, clock)
    second = _tick(tmp_path, clock, restarted, "COMPLETION",
                   completion_proof=make_proof, run_battery=run_battery)

    assert [first, second] == [COMPLETED_STOP, HOLD_ALREADY_PROVEN]
    assert len(_proofs(tmp_path)) == 1


def test_on_reopened_program_reproves(tmp_path, switch):
    """SIMULATION E14: switch ON, COMPLETION -> RUNNING -> COMPLETION: the
    mid-execution row re-arms, so the genuine re-completion proves again."""
    switch("true")
    clock = [_BASE_TS]
    events = _events(tmp_path, clock)
    _calls, run_battery = _battery_spy()
    make_proof = _proof_factory()

    verdicts = [
        _tick(tmp_path, clock, events, status,
              completion_proof=make_proof, run_battery=run_battery)
        for status in ("COMPLETION", "RUNNING", "COMPLETION")
    ]

    assert verdicts == [COMPLETED_STOP, HOLD_MID_EXECUTION, COMPLETED_STOP]
    assert [r["kind"] for r in _rows(events)] == [
        "probe_completion", "probe_hold_mid_execution", "probe_completion"]
    assert len(_proofs(tmp_path)) == 2


def test_switch_defaults_on_and_explicit_off(switch):
    """SIMULATION E14: PROBE_COMPLETION_ANNOUNCE_ONCE unset or blank resolves on; an
    explicit false/0/no/off (any case, surrounding space) resolves off."""
    for value in (None, "", "  ", "true", "1", "on"):
        switch(value)
        assert config_mod.config().probe_completion_announce_once is True, value
    for value in ("0", "false", "no", "off", "FALSE", " Off "):
        switch(value)
        assert config_mod.config().probe_completion_announce_once is False, value


def test_build_bindings_wires_reader(tmp_path, monkeypatch, switch):
    """SIMULATION E14: build_bindings binds already_proven to the reader over the
    same EventLedger the notify seam writes; the WatchdogBindings default is inert."""
    switch(None)
    brief = tmp_path / "brief.json"
    brief.write_text('{"use_cases": []}')
    monkeypatch.setenv("PROBE_PROGRAM_ID", _PID)
    monkeypatch.setenv("PROBE_BRIEF_PATH", str(brief))
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "graph.db"))
    monkeypatch.delenv("BATTERY_PROGRAM_ID", raising=False)
    monkeypatch.delenv("BATTERY_REPO_PATH", raising=False)
    config_mod.reset_config()
    engine = make_engine(f"sqlite:///{tmp_path}/t.db")
    init_db(engine)
    events = EventLedger(tmp_path / "events.jsonl")
    build = functools.partial(
        RB.build_bindings, engine=engine, events=events,
        plan_main=lambda _argv: pytest.fail("plan_main must not be called"),
        head_sha=lambda: "sha",
    )

    b = build()
    assert b.already_proven() is None
    events.append(kind="probe_completion", run_id=_PID, plan_slug=_PID)
    assert b.already_proven() == "already-proven"

    default = RB.WatchdogBindings(
        read_status=b.read_status, head_advanced=b.head_advanced, refire=b.refire,
        ledger=b.ledger, notify=b.notify, completion_proof=b.completion_proof,
        proof_dir=b.proof_dir,
    )
    assert default.already_proven() is None


def test_default_three_passes_prove_and_announce_once(tmp_path, switch):
    """SIMULATION E14: switch UNSET (default on), three COMPLETION passes -> one proof,
    one probe_completion, and no battery run on passes two and three."""
    switch(None)
    clock = [_BASE_TS]
    events = _events(tmp_path, clock)
    battery_calls, run_battery = _battery_spy()
    make_proof = _proof_factory()
    verdicts = [
        _tick(tmp_path, clock, events, "COMPLETION",
              completion_proof=make_proof, run_battery=run_battery)
        for _ in range(3)
    ]
    assert verdicts == [COMPLETED_STOP, HOLD_ALREADY_PROVEN, HOLD_ALREADY_PROVEN]
    assert len(_proofs(tmp_path)) == 1
    assert [r["kind"] for r in _rows(events)] == [
        "probe_completion", event_probe_hold_already_proven, event_probe_hold_already_proven]
    assert len(battery_calls) == 1


def test_explicit_off_three_passes_reprove_every_pass(tmp_path, switch):
    """SIMULATION E14: switch explicitly OFF, three COMPLETION passes -> today's
    behaviour: one proof, one probe_completion and one battery run per pass."""
    switch("off")
    clock = [_BASE_TS]
    events = _events(tmp_path, clock)
    battery_calls, run_battery = _battery_spy()
    make_proof = _proof_factory()
    verdicts = [
        _tick(tmp_path, clock, events, "COMPLETION",
              completion_proof=make_proof, run_battery=run_battery)
        for _ in range(3)
    ]
    assert verdicts == [COMPLETED_STOP] * 3
    assert len(_proofs(tmp_path)) == 3
    assert [r["kind"] for r in _rows(events)] == ["probe_completion"] * 3
    assert len(battery_calls) == 3
