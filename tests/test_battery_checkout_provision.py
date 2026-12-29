"""self-provision-battery-checkout: a configured-but-absent battery checkout is
provisioned exactly once (emitting event_battery_checkout_provisioned) before any
escalation; a provision failure or still-missing checkout escalates with captured
evidence and is never retried. SIMULATION scenario 5 (battery-authoring env remedy)."""

from __future__ import annotations

from pathlib import Path

import pytest

from loom.core.events import event_battery_checkout_provisioned
from loom.plan.battery_author import BatteryEnvironmentError, _ensure_checkout

pytestmark = pytest.mark.unit


def _spy():
    events: list = []
    return events, (lambda kind, detail: events.append((kind, detail)))


def test_present_checkout_returns_without_provisioning(tmp_path):
    co = tmp_path / "co"
    co.mkdir()
    calls: list = []
    events, emit = _spy()
    result = _ensure_checkout(
        str(co), repo_url="https://x/r.git", program_id="prog",
        provision=lambda p, u: calls.append((p, u)), emit=emit,
    )
    assert result == co
    assert calls == []
    assert events == []


def test_absent_checkout_provisioned_once_before_escalation(tmp_path):
    co = tmp_path / "co"
    calls: list = []

    def _provision(path, url):
        calls.append((path, url))
        Path(path).mkdir()

    events, emit = _spy()
    result = _ensure_checkout(
        str(co), repo_url="https://x/r.git", program_id="prog",
        provision=_provision, emit=emit,
    )
    assert result == co and co.is_dir()
    assert len(calls) == 1  # applied exactly once
    assert [k for k, _ in events] == [event_battery_checkout_provisioned]
    detail = events[0][1]
    assert detail["failure"] is None
    assert detail["checkout"] == str(co)
    assert detail["repo"] == "https://x/r.git"
    assert detail["program_id"] == "prog"


def test_provision_failure_escalates_with_evidence_not_retried(tmp_path):
    co = tmp_path / "co"
    calls: list = []

    def _provision(path, url):
        calls.append((path, url))
        raise RuntimeError("clone boom")

    events, emit = _spy()
    with pytest.raises(BatteryEnvironmentError) as exc:
        _ensure_checkout(
            str(co), repo_url="https://x/r.git", program_id="prog",
            provision=_provision, emit=emit,
        )
    assert len(calls) == 1  # applied once, never retried
    assert "clone boom" in str(exc.value)
    assert [k for k, _ in events] == [event_battery_checkout_provisioned]
    assert events[0][1]["failure"] == "RuntimeError: clone boom"


def test_provision_leaves_missing_checkout_escalates(tmp_path):
    co = tmp_path / "co"
    calls: list = []
    events, emit = _spy()
    with pytest.raises(BatteryEnvironmentError):
        _ensure_checkout(
            str(co), repo_url="https://x/r.git", program_id="prog",
            provision=lambda p, u: calls.append((p, u)), emit=emit,
        )
    assert len(calls) == 1
    assert not co.is_dir()
    assert [k for k, _ in events] == [event_battery_checkout_provisioned]


def test_no_repo_to_provision_blocks_without_provisioning(tmp_path):
    co = tmp_path / "co"
    calls: list = []
    events, emit = _spy()
    with pytest.raises(BatteryEnvironmentError):
        _ensure_checkout(
            str(co), repo_url=None, program_id="prog",
            provision=lambda p, u: calls.append((p, u)), emit=emit,
        )
    assert calls == []  # nothing to provision, no attempt
    assert events == []
