"""boolean-setting-unrecognized-report — SIMULATION observability lens (B48
no-silent-seams): a true-or-false setting whose value its own reader treats as
neither on nor off is reported in ONE typed boot event, never silently read as
off. The report is pure (explicit mapping, never os.environ) and only informs."""

import dataclasses
from typing import get_type_hints

import pytest

from loom import bool_settings, fleet_drain, integration_run, liveness
from loom.bool_settings import (
    BOOL_READER_RULES,
    UnrecognizedBoolSetting,
    unrecognized_bool_settings,
)
from loom.config import Config, reset_config
from loom.core.events import EventLedger, event_bool_settings_unrecognized_report

pytestmark = pytest.mark.unit

SWEEP = ("true", "TRUE", "false", "", "on", "yes", "1", "0", "no", "off", " true", "enabled")


def test_webhook_probe_on_is_reported():
    """B48 no-silent-seams: a strict reader's 'on' reads as off and is reported."""
    assert unrecognized_bool_settings({"PLANE_WEBHOOK_HEALTH_PROBE": "on"}) == [
        UnrecognizedBoolSetting("PLANE_WEBHOOK_HEALTH_PROBE", "on", False)]


def test_self_deploy_on_is_not_reported():
    """B48 no-silent-seams: a lenient reader recognizes 'on' — no entry."""
    assert unrecognized_bool_settings({"LOOM_SELF_DEPLOY": "on"}) == []


def test_true_false_unset_are_not_reported():
    """B48 no-silent-seams: true, false, empty and unset are all recognized."""
    assert unrecognized_bool_settings({
        "PLANE_WEBHOOK_HEALTH_PROBE": "true",
        "PROGRAM_DURABLE_HALT": "false",
        "SHIP_RETRY_REUSE_PR": "",
    }) == []
    assert unrecognized_bool_settings({}) == []


def test_report_is_pure_and_ignores_non_bool(monkeypatch):
    """B48 no-silent-seams: the report reads only the mapping it is given and
    ignores settings that are not true-or-false."""
    monkeypatch.setenv("PLANE_WEBHOOK_HEALTH_PROBE", "on")
    assert unrecognized_bool_settings({}) == []
    assert unrecognized_bool_settings({"MERGE_POLICY": "on", "SERVER_PORT": "on"}) == []


def test_rules_match_real_readers(monkeypatch):
    """B48 no-silent-seams: every mirrored rule agrees with its REAL reader on
    every swept token, so the token sets cannot drift silently."""
    hints = get_type_hints(Config)
    for f in dataclasses.fields(Config):
        if hints[f.name] is not bool:
            continue
        key = f.name.upper()
        assert key in BOOL_READER_RULES
        for token in SWEEP:
            monkeypatch.setenv(key, token)
            assert f.default_factory() is BOOL_READER_RULES[key].reads_on(token), (key, token)
    for key, reader in (
        ("LOOM_SELF_DEPLOY", liveness._self_deploy_enabled),
        ("LOOM_INTEGRATION_PROBES", integration_run._integration_probes_enabled),
        ("DRAIN_RESTART_EXECUTOR", fleet_drain._drain_restart_enabled),
    ):
        for token in SWEEP:
            monkeypatch.setenv(key, token)
            assert reader() is BOOL_READER_RULES[key].reads_on(token), (key, token)


def _boot(monkeypatch, tmp_path) -> list[dict]:
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/c.db")
    monkeypatch.setenv("LOOM_SECRET_KEY", "0" * 64)
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "ck.sqlite"))
    monkeypatch.setenv("GITHUB_CLIENT_ID", "test-client-id")
    monkeypatch.setenv("GITHUB_CLIENT_SECRET", "test-client-secret")
    monkeypatch.setattr("loom.config.load_dotenv", lambda: None)
    monkeypatch.setattr(liveness, "record_startup_sha", lambda **_: None)
    reset_config()
    try:
        from loom.server.app import app_from_config
        app_from_config()
        return [r for r in EventLedger(tmp_path / "events.jsonl").read()
                if r["kind"] == event_bool_settings_unrecognized_report]
    finally:
        reset_config()


def test_startup_emits_report_with_entry(monkeypatch, tmp_path):
    """B48 no-silent-seams: the production boot path emits exactly one typed
    report naming the unrecognized setting."""
    for key in BOOL_READER_RULES:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("PLANE_WEBHOOK_HEALTH_PROBE", "on")
    evs = _boot(monkeypatch, tmp_path)
    assert len(evs) == 1
    assert evs[0]["run_id"] == bool_settings.BOOL_SETTINGS_REPORT_RUN_ID
    assert evs[0]["detail"] == {
        "outcome": "unrecognized",
        "count": 1,
        "entries": [{"setting": "PLANE_WEBHOOK_HEALTH_PROBE", "value": "on", "reads_as": False}],
    }


def test_startup_emits_clean_report_when_empty(monkeypatch, tmp_path):
    """B48 no-silent-seams: an empty report is still emitted, as outcome=clean."""
    for key in BOOL_READER_RULES:
        monkeypatch.delenv(key, raising=False)
    evs = _boot(monkeypatch, tmp_path)
    assert len(evs) == 1
    assert evs[0]["detail"] == {"outcome": "clean", "count": 0, "entries": []}
