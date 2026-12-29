"""B7 recurring-failure grouper (loom.failure_grouping). Hermetic: committed fixture
ledger, injected records, no DB.

SIMULATION E13/E14 (failure disposition — stage + §6.1 class) grouped by recurrence:
group_recurring_failures over recorded run_failure records returns each signature seen
>= 2 times with its exact count and leaves one-offs ungrouped, deterministically.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from loom.core.events import EventLedger
from loom.failure_grouping import (
    FailureGroup,
    FailureSignature,
    group_recurring_failures,
)

pytestmark = pytest.mark.unit

_FIX = Path(__file__).parent / "fixtures"


def _events() -> list[dict]:
    return EventLedger(_FIX / "failure_grouping_events.jsonl").read()


def test_recurring_signatures_grouped_with_counts() -> None:
    groups = group_recurring_failures(_events())
    assert all(isinstance(g, FailureGroup) for g in groups)
    # Two recurring signatures; a defect seen 3x sorts before one seen 2x.
    assert [(g.signature, g.count) for g in groups] == [
        (FailureSignature(failure_class="work", stage="vp",
                          classifying_rule="default:unrecognized"), 3),
        (FailureSignature(failure_class="environment", stage="wave_ship",
                          classifying_rule="provisioning-stage:environment"), 2),
    ]


def test_one_offs_are_not_reported_as_recurring() -> None:
    groups = group_recurring_failures(_events())
    sigs = {g.signature for g in groups}
    # The lone resource/substrate-limit failure (count 1) is left ungrouped.
    assert FailureSignature(failure_class="resource", stage="vp",
                            classifying_rule="substrate-limit-marker") not in sigs
    assert all(g.count >= 2 for g in groups)


def test_grouping_by_signature_not_message() -> None:
    # The three work/vp failures carry distinct error_tail text but one signature.
    groups = group_recurring_failures(_events())
    work_vp = [g for g in groups if g.signature.stage == "vp"
               and g.signature.failure_class == "work"]
    assert len(work_vp) == 1
    assert work_vp[0].count == 3


def test_deterministic_ordering_and_thresholds() -> None:
    events = _events()
    assert group_recurring_failures(events) == group_recurring_failures(events)
    assert group_recurring_failures([]) == []
    # A threshold above every observed count leaves nothing recurring.
    assert group_recurring_failures(events, min_count=99) == []
