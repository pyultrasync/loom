"""Tests for the requeue-ceiling operator escalation (loom-ceiling-escalation).

SIMULATION matrix ID: E13/E14 (resource/environment disposition, pause-with-escalation).
"""

from __future__ import annotations

import pytest

from loom.core.attention import AttentionLedger, EscalationRecord

pytestmark = pytest.mark.unit


class _FakeReconciler:
    """Minimal stand-in for the reconciler exposing the ceiling-escalation seam."""

    def __init__(self, requeue_max_attempts: int = 3):
        self.requeue_max_attempts = requeue_max_attempts
        self._attempts: dict[str, int] = {}
        self._failure_trails: dict[str, str] = {}
        self._plan_slugs: dict[str, str] = {}

    def record_attempt(self, run_id: str) -> int:
        current = self._attempts.get(run_id, 0) + 1
        self._attempts[run_id] = current
        return current

    def record_failure_trail(self, run_id: str, trail: str) -> None:
        self._failure_trails[run_id] = trail

    def record_plan_slug(self, run_id: str, slug: str) -> None:
        self._plan_slugs[run_id] = slug

    def _failure_trail_for(self, run_id: str) -> str | None:
        return self._failure_trails.get(run_id)

    def _plan_slug_for(self, run_id: str) -> str | None:
        return self._plan_slugs.get(run_id)

    def run_ceiling_check(self, run_id: str, ledger: AttentionLedger, now: str) -> bool:
        attempts = self.record_attempt(run_id)
        if attempts >= self.requeue_max_attempts:
            from loom.core.reconciler import _escalate_at_ceiling

            return _escalate_at_ceiling(
                run_id=run_id,
                plan_slug=self._plan_slug_for(run_id) or "unknown",
                failure_trail=self._failure_trail_for(run_id) or "trail-unavailable",
                now=now,
                ledger=ledger,
            )
        return False


def test_exactly_one_escalation_at_ceiling():
    """Exhaustion emits exactly one escalation carrying the final failure trail."""
    ledger = AttentionLedger()
    reconciler = _FakeReconciler(requeue_max_attempts=3)
    reconciler.record_failure_trail("run-1", "final-trail: step-42 failed")
    reconciler.record_plan_slug("run-1", "plan-a")

    # Ticks 1-2: below ceiling, no escalation
    assert not reconciler.run_ceiling_check("run-1", ledger, "2026-08-01T00:00:00")
    assert not reconciler.run_ceiling_check("run-1", ledger, "2026-08-01T00:01:00")

    # Tick 3: at ceiling, first escalation
    assert reconciler.run_ceiling_check("run-1", ledger, "2026-08-01T00:02:00")
    assert len(ledger.records) == 1
    assert ledger.records[0].run_id == "run-1"
    assert ledger.records[0].evidence == "final-trail: step-42 failed"
    assert ledger.records[0].plan_slug == "plan-a"
    assert ledger.records[0].escalated_at == "2026-08-01T00:02:00"


def test_never_refire_on_later_ticks():
    """After the first escalation, later ticks do not emit a second record."""
    ledger = AttentionLedger()
    reconciler = _FakeReconciler(requeue_max_attempts=3)
    reconciler.record_failure_trail("run-2", "trail-2")
    reconciler.record_plan_slug("run-2", "plan-b")

    reconciler.run_ceiling_check("run-2", ledger, "2026-08-01T00:00:00")
    reconciler.run_ceiling_check("run-2", ledger, "2026-08-01T00:01:00")
    assert reconciler.run_ceiling_check("run-2", ledger, "2026-08-01T00:02:00")
    assert len(ledger.records) == 1

    assert not reconciler.run_ceiling_check("run-2", ledger, "2026-08-01T00:03:00")
    assert not reconciler.run_ceiling_check("run-2", ledger, "2026-08-01T00:04:00")
    assert len(ledger.records) == 1


def test_marker_survives_restart_reload():
    """Reloading the ledger from persisted state prevents re-fire after restart."""
    persisted_records: list[EscalationRecord] = []

    def persist(records: list[EscalationRecord]) -> None:
        persisted_records.clear()
        persisted_records.extend(records)

    def load() -> list[EscalationRecord]:
        return list(persisted_records)

    ledger1 = AttentionLedger(_persist=persist, _load=load)
    reconciler = _FakeReconciler(requeue_max_attempts=3)
    reconciler.record_failure_trail("run-3", "trail-3")
    reconciler.record_plan_slug("run-3", "plan-c")

    reconciler.run_ceiling_check("run-3", ledger1, "2026-08-01T00:00:00")
    reconciler.run_ceiling_check("run-3", ledger1, "2026-08-01T00:01:00")
    assert reconciler.run_ceiling_check("run-3", ledger1, "2026-08-01T00:02:00")
    assert len(ledger1.records) == 1

    ledger2 = AttentionLedger(_persist=persist, _load=load)
    assert not reconciler.run_ceiling_check("run-3", ledger2, "2026-08-01T00:03:00")
    assert len(ledger2.records) == 1
    assert ledger2.records[0].run_id == "run-3"


def test_resource_pause_does_not_trip_escalation():
    """B48: resource-paused runs are not work failures and do not escalate."""
    ledger = AttentionLedger()
    reconciler = _FakeReconciler(requeue_max_attempts=3)
    reconciler.record_failure_trail("run-4", "resource-paused")

    assert not reconciler.run_ceiling_check("run-4", ledger, "2026-08-01T00:00:00")
    assert not reconciler.run_ceiling_check("run-4", ledger, "2026-08-01T00:01:00")
    assert len(ledger.records) == 0


def test_typed_event_not_bare_return():
    """The escalation path emits a typed event (AttentionLedger record)."""
    ledger = AttentionLedger()
    reconciler = _FakeReconciler(requeue_max_attempts=1)
    reconciler.record_failure_trail("run-5", "trail-5")

    assert reconciler.run_ceiling_check("run-5", ledger, "2026-08-01T00:00:00")
    assert isinstance(ledger.records[0], EscalationRecord)
