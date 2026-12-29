"""DORMANT_SWITCH_DECISIONS (default-off) — SIMULATION observability lens (B48
no-silent-seams): each start with the knob on surfaces every dormant switch, plus every
switch that is on but never fired, ONCE as a typed keep/fold_into_mode/remove decision;
every degenerate path emits a typed event. Hermetic: tmp_path state dir, monkeypatched env,
classify patched or given an explicit clock."""

import json
from types import SimpleNamespace

import pytest

from loom import bool_settings, liveness, switch_registry
from loom.config import Config, reset_config
from loom.core.events import (
    EventLedger,
    event_switch_decision_state_write_failed,
    event_switch_decision_surfaced,
    event_switch_decisions_inapplicable,
    event_switch_decisions_not_surfaced,
    event_switch_decisions_skipped,
)
from loom.server import app as app_mod
from loom.switch_decisions import STATE_FILE, surface_switch_decisions
from loom.switch_registry import (
    CLASS_DORMANT,
    CLASS_FIRED,
    CLASS_NO_RECORDING_POINT,
    CLASS_WITHIN_SOAK,
    LEDGER_READ,
    LEDGER_UNREADABLE,
    OUTCOME_REPORT,
    SwitchFireReport,
    SwitchFireRow,
)

pytestmark = pytest.mark.unit

SURFACED = event_switch_decision_surfaced
NOT_SURFACED = event_switch_decisions_not_surfaced
SKIPPED = event_switch_decisions_skipped
INAPPLICABLE = event_switch_decisions_inapplicable
WRITE_FAILED = event_switch_decision_state_write_failed

ROWS = (
    SwitchFireRow("SHIP_RETRY_REUSE_PR", CLASS_DORMANT, 0, "2026-01-01", None),
    SwitchFireRow("REFUSE_UNCHANGED_RELAUNCH", CLASS_WITHIN_SOAK, 0, "2026-11-01", None),
    SwitchFireRow("PROGRAM_DURABLE_HALT", CLASS_FIRED, 3, "2026-01-01", None),
    SwitchFireRow("FROZEN_FILES_GUARD", CLASS_WITHIN_SOAK, 0, "2026-11-01", None),
)
EXPECTED = {"SHIP_RETRY_REUSE_PR": "dormant", "REFUSE_UNCHANGED_RELAUNCH": "on_never_fired"}


@pytest.fixture(autouse=True)
def env(monkeypatch):
    for key in bool_settings.BOOL_READER_RULES:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.delenv("DORMANT_SWITCH_DECISIONS", raising=False)
    # FROZEN_FILES_GUARD defaults on; ROWS models it as an OFF within-soak switch.
    monkeypatch.setenv("FROZEN_FILES_GUARD", "false")
    return monkeypatch


def _cfg(tmp_path, on):
    return SimpleNamespace(dormant_switch_decisions=on, graph_checkpoint_path=tmp_path / "ck.sqlite")


def _report(rows, outcome=OUTCOME_REPORT, status=LEDGER_READ):
    return SwitchFireReport(outcome=outcome, rows=tuple(rows), ledger_status=status)


def _patch_classify(monkeypatch, report):
    calls = []

    def fake(*args, **kwargs):
        calls.append((args, kwargs))
        return report

    monkeypatch.setattr(app_mod.switch_registry, "classify_switch_fires", fake)
    return calls


def _events(tmp_path, kind=None):
    path = tmp_path / "events.jsonl"
    if not path.exists():
        return []
    recs = EventLedger(path).read()
    return [r for r in recs if kind is None or r["kind"] == kind]


def _start(tmp_path, on=True):
    app_mod._surface_switch_decisions(_cfg(tmp_path, on), EventLedger(tmp_path / "events.jsonl"))


def test_default_off():
    """SIMULATION observability lens (B48 no-silent-seams): the knob defaults off."""
    assert Config().dormant_switch_decisions is False


def test_off_is_inert(env, tmp_path):
    """SIMULATION observability lens (B48 no-silent-seams): off = no report read, no state,
    no event (regression lock)."""

    def boom(*_args, **_kwargs):
        raise AssertionError("classify must not run when the knob is off")

    env.setattr(app_mod.switch_registry, "classify_switch_fires", boom)
    _start(tmp_path, on=False)
    assert not (tmp_path / STATE_FILE).exists()
    assert not (tmp_path / "events.jsonl").exists()


def test_on_surfaces_dormant_and_on_never_fired(env, tmp_path):
    """SIMULATION observability lens (B48 no-silent-seams): dormant and on-never-fired
    switches surface once each with the three options; fired and off switches do not."""
    env.setenv("REFUSE_UNCHANGED_RELAUNCH", "true")
    _patch_classify(env, _report(ROWS))
    _start(tmp_path)
    evs = _events(tmp_path, SURFACED)
    assert {e["detail"]["switch"]: e["detail"]["reason"] for e in evs} == EXPECTED
    assert len(evs) == 2
    for e in evs:
        assert e["detail"]["options"] == ["keep", "fold_into_mode", "remove"]
        assert e["run_id"] == bool_settings.BOOL_SETTINGS_REPORT_RUN_ID
    assert [e["detail"]["switch"] for e in evs] == sorted(EXPECTED)
    assert json.loads((tmp_path / STATE_FILE).read_text()) == EXPECTED


def test_second_start_emits_no_new_decisions(env, tmp_path):
    """SIMULATION observability lens (B48 no-silent-seams): surface-once — a second start
    adds no decisions and names both under already_surfaced."""
    env.setenv("REFUSE_UNCHANGED_RELAUNCH", "true")
    _patch_classify(env, _report(ROWS))
    _start(tmp_path)
    seen = len(_events(tmp_path))
    _start(tmp_path)
    new = _events(tmp_path)[seen:]
    assert [e for e in new if e["kind"] == SURFACED] == []
    assert [e["kind"] for e in new] == [NOT_SURFACED]
    assert new[0]["detail"] == {"not_surfaced": {"already_surfaced": sorted(EXPECTED)}}


def test_no_recording_point_not_surfaced_with_typed_reason(env, tmp_path):
    """SIMULATION observability lens (B48 no-silent-seams): an ON switch with no recording
    point is never surfaced; it is named under a typed no_recording_point reason."""
    env.setenv("FROZEN_FILES_GUARD", "true")
    rows = [SwitchFireRow("FROZEN_FILES_GUARD", CLASS_NO_RECORDING_POINT, 0, "2026-11-01", None)]
    _patch_classify(env, _report(rows))
    _start(tmp_path)
    assert _events(tmp_path, SURFACED) == []
    ns = _events(tmp_path, NOT_SURFACED)
    assert [e["detail"] for e in ns] == [{"not_surfaced": {"no_recording_point": ["FROZEN_FILES_GUARD"]}}]
    assert not (tmp_path / STATE_FILE).exists()


def test_empty_registry_inapplicable(tmp_path):
    """SIMULATION observability lens (B48 no-silent-seams): an empty registry yields ONE
    typed inapplicable event, no decisions, no state file."""
    report = switch_registry.classify_switch_fires({}, tmp_path / "events.jsonl", now=lambda: 0.0)
    ledger = EventLedger(tmp_path / "events.jsonl")
    assert surface_switch_decisions(
        ledger, tmp_path / STATE_FILE, report=report, switch_on={}) == []
    evs = _events(tmp_path)
    assert [e["kind"] for e in evs] == [INAPPLICABLE]
    assert evs[0]["detail"]["outcome"] == "inapplicable"
    assert not (tmp_path / STATE_FILE).exists()


@pytest.mark.parametrize(("content", "reason"), [
    (b"{not json", "state_unreadable"),
    (b"\xff\xfe", "state_unreadable"),
    (b'["x"]', "state_malformed"),
    (b'{"A": 1}', "state_malformed"),
])
def test_corrupt_state_skips_untouched(tmp_path, content, reason):
    """SIMULATION observability lens (B48 no-silent-seams): a corrupt record skips the
    start with a typed reason and is never overwritten (no duplicate decisions)."""
    state = tmp_path / STATE_FILE
    state.write_bytes(content)
    ledger = EventLedger(tmp_path / "events.jsonl")
    assert surface_switch_decisions(
        ledger, state, report=_report(ROWS),
        switch_on={"REFUSE_UNCHANGED_RELAUNCH": True}) == []
    evs = _events(tmp_path)
    assert [e["kind"] for e in evs] == [SKIPPED]
    assert evs[0]["detail"] == {"reason": reason, "detail": "", "path": str(state)}
    assert state.read_bytes() == content


def test_unreadable_ledger_skips(tmp_path):
    """SIMULATION observability lens (B48 no-silent-seams): an unreadable event ledger
    skips (never classifies zero fires as dormant) with reason ledger_unreadable."""
    ledger = EventLedger(tmp_path / "events.jsonl")
    assert surface_switch_decisions(
        ledger, tmp_path / STATE_FILE, report=_report(ROWS, status=LEDGER_UNREADABLE),
        switch_on={"REFUSE_UNCHANGED_RELAUNCH": True}) == []
    evs = _events(tmp_path)
    assert [e["kind"] for e in evs] == [SKIPPED]
    assert evs[0]["detail"]["reason"] == "ledger_unreadable"
    assert not (tmp_path / STATE_FILE).exists()


def test_write_failure_emits_typed_and_no_decisions(tmp_path):
    """SIMULATION observability lens (B48 no-silent-seams): a failed record write emits
    ONE typed write_failed event naming the pending switches and no decisions."""
    # A directory squatting on the atomic-write temp path: the record reads as absent
    # (a regular-file parent would instead fail the READ as state_unreadable).
    state = tmp_path / STATE_FILE
    (tmp_path / (STATE_FILE + ".tmp")).mkdir()
    ledger = EventLedger(tmp_path / "events.jsonl")
    assert surface_switch_decisions(
        ledger, state, report=_report(ROWS),
        switch_on={"REFUSE_UNCHANGED_RELAUNCH": True}) == []
    assert _events(tmp_path, SURFACED) == []
    failed = _events(tmp_path, WRITE_FAILED)
    assert len(failed) == 1
    assert failed[0]["detail"]["pending"] == sorted(EXPECTED)
    assert failed[0]["detail"]["path"] == str(state)
    assert not state.exists()


def _boot(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/c.db")
    monkeypatch.setenv("LOOM_SECRET_KEY", "0" * 64)
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "ck.sqlite"))
    monkeypatch.setenv("GITHUB_CLIENT_ID", "test-client-id")
    monkeypatch.setenv("GITHUB_CLIENT_SECRET", "test-client-secret")
    monkeypatch.setattr("loom.config.load_dotenv", lambda: None)
    monkeypatch.setattr(liveness, "record_startup_sha", lambda **_: None)
    reset_config()
    try:
        app_mod.app_from_config()
    finally:
        reset_config()


def test_app_from_config_wiring_end_to_end(env, tmp_path):
    """SIMULATION observability lens (B48 no-silent-seams): the production boot path
    (app_from_config) surfaces decisions when on; knob unset never reads the report."""
    calls = _patch_classify(env, _report(ROWS))
    _boot(env, tmp_path)
    assert calls == []
    assert not (tmp_path / STATE_FILE).exists()
    assert _events(tmp_path, SURFACED) == []

    env.setenv("DORMANT_SWITCH_DECISIONS", "true")
    env.setenv("REFUSE_UNCHANGED_RELAUNCH", "true")
    _boot(env, tmp_path)
    assert len(calls) == 1
    evs = _events(tmp_path, SURFACED)
    assert {e["detail"]["switch"]: e["detail"]["reason"] for e in evs} == EXPECTED
    assert json.loads((tmp_path / STATE_FILE).read_text()) == EXPECTED
