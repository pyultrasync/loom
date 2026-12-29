"""Hermetic tests for the canonical attention aggregation.

One pure view of runs needing the operator, consumed identically by the dashboard
and any future notifier so the surfaces cannot drift. Domain outcomes: SIMULATION
E11 (awaiting_approval gate), E13 (resource_paused), E10 (quota_paused), and
terminal failure (failed). Pure function under test — no server, no DB, no network.
"""

import pytest

from loom.core.attention import AttentionItem, AttentionReason, aggregate_attention
from loom.storage import RunStatus

pytestmark = pytest.mark.unit


def _row(run_id, status, need="do the thing"):
    return {"run_id": run_id, "status": status, "need": need}


def test_empty_input_yields_empty_list():
    assert aggregate_attention([]) == []


def test_non_attention_statuses_are_dropped():
    rows = [_row("a", RunStatus.running), _row("b", RunStatus.done),
            _row("c", RunStatus.queued), _row("d", RunStatus.cancelled),
            _row("e", RunStatus.resuming)]
    assert aggregate_attention(rows) == []


def test_awaiting_approval_reason():
    [item] = aggregate_attention([_row("gate", RunStatus.awaiting_approval)])
    assert item == AttentionItem("gate", AttentionReason.awaiting_approval, "do the thing")


def test_resource_paused_reason():
    [item] = aggregate_attention([_row("rp", RunStatus.resource_paused)])
    assert item.reason is AttentionReason.resource_paused


def test_quota_paused_reason():
    [item] = aggregate_attention([_row("qp", RunStatus.quota_paused)])
    assert item.reason is AttentionReason.quota_paused


def test_failed_reason():
    [item] = aggregate_attention([_row("fl", RunStatus.failed)])
    assert item.reason is AttentionReason.failed


def test_accepts_string_status_values():
    [item] = aggregate_attention([_row("gate", "awaiting_approval")])
    assert item.reason is AttentionReason.awaiting_approval


def test_ordering_awaiting_approval_first_then_paused_then_failed():
    # scrambled input: failed, quota, resource, approval
    rows = [_row("fl", RunStatus.failed), _row("qp", RunStatus.quota_paused),
            _row("rp", RunStatus.resource_paused),
            _row("gate", RunStatus.awaiting_approval)]
    reasons = [it.reason for it in aggregate_attention(rows)]
    assert reasons[0] is AttentionReason.awaiting_approval
    assert reasons == [
        AttentionReason.awaiting_approval,
        AttentionReason.resource_paused,
        AttentionReason.quota_paused,
        AttentionReason.failed,
    ]


def test_detail_prefers_pending_gate_then_pause_state_then_need():
    rows = [_row("gate", RunStatus.awaiting_approval, need="fallback"),
            _row("rp", RunStatus.resource_paused, need="fallback")]
    items = aggregate_attention(
        rows,
        pending_gates={"gate": {"detail": "approve the ship"}},
        pause_states={"rp": {"reason": "disk full"}},
    )
    by_id = {it.run_id: it.detail for it in items}
    assert by_id["gate"] == "approve the ship"
    assert by_id["rp"] == "disk full"
