"""Webhook-registration health probe (plane-webhook-registration-health-probe).

SIMULATION row 11 (issue -> Approved -> webhook -> resume): guards that the registration
feeding that resume path is live, active and correctly pointed, so a dead or mis-pointed
registration is caught rather than silently stranding held ships.
"""
from __future__ import annotations

import pytest

from loom import config as config_mod
from loom.core.events import EventLedger, event_webhook_health_probe_failed
from loom.plane.schemas import WebhookRegistration
from loom.plane.webhook_probe import (
    WEBHOOK_DELIVERY_FAILING,
    WEBHOOK_HEALTHY,
    WEBHOOK_INACTIVE,
    WEBHOOK_NO_REGISTRATION,
    WEBHOOK_URL_MISMATCH,
    decide_webhook_health,
    probe_webhook_health,
    run_webhook_health_probe,
)
from tests.fakes.plane import FakePlane

pytestmark = pytest.mark.unit

EXPECTED = "http://host.docker.internal:5757/webhooks/plane"


def _reg(**kw):
    base = {"id": "wh1", "url": EXPECTED, "is_active": True}
    base.update(kw)
    return WebhookRegistration(**base)


def test_healthy_registration_is_silent(tmp_path):
    ledger = EventLedger(tmp_path / "events.jsonl")
    assert probe_webhook_health([_reg()], EXPECTED, ledger=ledger) == WEBHOOK_HEALTHY
    assert ledger.read() == []


@pytest.mark.parametrize("reg,verdict", [
    (_reg(is_active=False), WEBHOOK_INACTIVE),
    (_reg(url="http://stale-host:5757/webhooks/plane"), WEBHOOK_URL_MISMATCH),
    (_reg(is_delivering=False), WEBHOOK_DELIVERY_FAILING),
])
def test_bad_registration_reports_typed_failure(tmp_path, reg, verdict):
    ledger = EventLedger(tmp_path / "events.jsonl")
    assert probe_webhook_health([reg], EXPECTED, ledger=ledger) == verdict
    rows = ledger.read()
    assert len(rows) == 1
    assert rows[0]["kind"] == event_webhook_health_probe_failed
    assert rows[0]["detail"]["reason"] == verdict


def test_absent_registration_reports_failure(tmp_path):
    ledger = EventLedger(tmp_path / "events.jsonl")
    assert probe_webhook_health([], EXPECTED, ledger=ledger) == WEBHOOK_NO_REGISTRATION
    assert ledger.read()[0]["detail"]["reason"] == WEBHOOK_NO_REGISTRATION


def test_blank_expected_url_skips_host_check():
    verdict = decide_webhook_health([_reg(url="http://any-host:1/webhooks/plane")], "")
    assert verdict == WEBHOOK_HEALTHY


class _BoomClient:
    def list_webhooks(self):
        raise AssertionError("probe must not read Plane when the knob is off")


def test_probe_is_inert_when_knob_off(tmp_path, monkeypatch):
    monkeypatch.delenv("PLANE_WEBHOOK_HEALTH_PROBE", raising=False)
    config_mod.reset_config()
    ledger = EventLedger(tmp_path / "events.jsonl")
    assert run_webhook_health_probe(_BoomClient(), ledger=ledger) is None
    assert ledger.read() == []
    config_mod.reset_config()


def test_enabled_probe_reads_fake_and_is_healthy(tmp_path, monkeypatch):
    monkeypatch.setenv("PLANE_WEBHOOK_HEALTH_PROBE", "true")
    monkeypatch.setenv("PLANE_WEBHOOK_URL", EXPECTED)
    config_mod.reset_config()
    fp = FakePlane()
    fp.webhooks = [_reg()]
    ledger = EventLedger(tmp_path / "events.jsonl")
    assert run_webhook_health_probe(fp, ledger=ledger) == WEBHOOK_HEALTHY
    assert ledger.read() == []
    config_mod.reset_config()
