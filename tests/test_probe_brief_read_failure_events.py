"""Probe-brief read-failure event (PROBE_BRIEF_READ_FAILURE_EVENTS, default-on; explicit false/0/no/off = off).

The rerun watchdog's probe-brief read emits ONE typed probe_brief_unreadable when
the brief EXISTS but cannot be read or parsed; a missing brief stays silent and the
declared use cases stay [] on every failure path.
"""

from __future__ import annotations

import pytest

from loom import switch_registry
from loom.config import config, reset_config
from loom.core.events import EventLedger, event_probe_brief_unreadable
from loom.rerun_bindings import _brief_use_case_ids, build_bindings
from loom.storage import init_db, make_engine

pytestmark = pytest.mark.unit

_KNOB = "PROBE_BRIEF_READ_FAILURE_EVENTS"


@pytest.fixture
def env(monkeypatch):
    monkeypatch.delenv(_KNOB, raising=False)
    reset_config()
    yield monkeypatch
    reset_config()


def _switch(monkeypatch, on: bool) -> None:
    if on:
        monkeypatch.setenv(_KNOB, "true")
    else:
        monkeypatch.setenv(_KNOB, "false")
    reset_config()


def _rows(ledger: EventLedger) -> list[dict]:
    return [r for r in ledger.read() if r["kind"] == event_probe_brief_unreadable]


def _corrupt_brief(tmp_path):
    p = tmp_path / "brief.json"
    p.write_text("{not json", encoding="utf-8")
    return p


def test_unparseable_brief_emits_one_event_when_on(env, tmp_path):
    """SIMULATION observability lens (B48): an existing but unparseable brief
    emits exactly one typed probe_brief_unreadable keyed on the explicit program id."""
    p = _corrupt_brief(tmp_path)
    _switch(env, True)
    ledger = EventLedger(tmp_path / "events.jsonl")
    assert _brief_use_case_ids(str(p), events=ledger, program_id="prog-1") == []
    rows = _rows(ledger)
    assert len(rows) == 1
    assert rows[0]["plan_slug"] == "prog-1"
    assert rows[0]["detail"]["program_id"] == "prog-1"
    assert rows[0]["detail"]["exception_class"] == "JSONDecodeError"


def test_unreadable_brief_emits_one_event_when_on(env, tmp_path):
    """SIMULATION observability lens (B48): an existing but unreadable brief
    (a directory) emits one event carrying the exact exception class name."""
    d = tmp_path / "brief_dir"
    d.mkdir()
    _switch(env, True)
    ledger = EventLedger(tmp_path / "events.jsonl")
    assert _brief_use_case_ids(str(d), events=ledger, program_id="prog-1") == []
    rows = _rows(ledger)
    assert len(rows) == 1
    assert rows[0]["detail"]["exception_class"] == "IsADirectoryError"


def test_unparseable_brief_silent_when_off(env, tmp_path):
    """SIMULATION observability lens (B48): with the switch off the corrupt-brief
    path is byte-identical to today — [] and no event."""
    p = _corrupt_brief(tmp_path)
    _switch(env, False)
    ledger = EventLedger(tmp_path / "events.jsonl")
    assert _brief_use_case_ids(str(p), events=ledger, program_id="prog-1") == []
    assert _rows(ledger) == []


def test_missing_brief_silent_when_on(env, tmp_path):
    """SIMULATION observability lens (B48): a MISSING brief stays silent even
    with the switch on (ad-hoc semantics, not a read failure)."""
    _switch(env, True)
    ledger_path = tmp_path / "events.jsonl"
    ledger = EventLedger(ledger_path)
    missing = tmp_path / "missing.json"
    assert _brief_use_case_ids(str(missing), events=ledger, program_id="prog-1") == []
    assert ledger.read() == []
    assert not ledger_path.exists()


def test_default_is_on_and_emits(env, tmp_path):
    """SIMULATION observability lens (B48): with the knob UNSET the reader is on, the switch
    stays registered with probe_brief_unreadable as its fire event, and a corrupt brief
    emits exactly one event at the call site."""
    assert config().probe_brief_read_failure_events is True
    record = switch_registry.switch_record(_KNOB)
    assert record.fire_event == event_probe_brief_unreadable
    p = _corrupt_brief(tmp_path)
    ledger = EventLedger(tmp_path / "events.jsonl")
    assert _brief_use_case_ids(str(p), events=ledger, program_id="prog-1") == []
    rows = _rows(ledger)
    assert len(rows) == 1
    assert rows[0]["detail"]["exception_class"] == "JSONDecodeError"


@pytest.mark.parametrize("raw", ["", "   "])
def test_blank_reads_on(env, raw):
    """SIMULATION observability lens (B48): blank/whitespace reads on."""
    env.setenv(_KNOB, raw)
    reset_config()
    assert config().probe_brief_read_failure_events is True


@pytest.mark.parametrize("raw", ["0", "false", "no", "off", "FALSE", " off "])
def test_explicit_off_reads_off(env, raw):
    """SIMULATION observability lens (B48): an explicit off spelling is honoured."""
    env.setenv(_KNOB, raw)
    reset_config()
    assert config().probe_brief_read_failure_events is False


def test_build_bindings_wires_program_id(env, tmp_path):
    """SIMULATION observability lens (B48): build_bindings passes its events
    ledger and cfg.probe_program_id into the brief read."""
    p = _corrupt_brief(tmp_path)
    _switch(env, True)
    env.setenv("PROBE_PROGRAM_ID", "prog-w")
    env.setenv("PROBE_BRIEF_PATH", str(p))
    env.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "checkpoints.sqlite"))
    env.delenv("BATTERY_PROGRAM_ID", raising=False)
    env.delenv("BATTERY_REPO_PATH", raising=False)
    reset_config()
    engine = make_engine(f"sqlite:///{tmp_path}/t.db")
    init_db(engine)
    events = EventLedger(tmp_path / "events.jsonl")
    b = build_bindings(
        engine=engine, events=events,
        plan_main=lambda _argv: 0, head_sha=lambda: "sha",
    )
    assert b.declared_use_cases() == []
    rows = _rows(events)
    assert len(rows) == 1
    assert rows[0]["plan_slug"] == "prog-w"
    assert rows[0]["detail"]["program_id"] == "prog-w"
