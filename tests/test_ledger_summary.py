"""B6 read-back ledger aggregator (loom.ledger_summary). Hermetic: committed fixture
ledgers, injected period bounds, no DB.

SIMULATION E13/E14 (failure disposition — stage + §6.1 class) read BACK, plus E10
(quota_ledger token spend) totalled: aggregate_ledger over a bounded window returns
the exact stage counts, failure-class counts and spend totals the fixtures imply.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from loom.core.events import EventLedger
from loom.ledger_summary import LedgerSummary, TokenSpend, aggregate_ledger

pytestmark = pytest.mark.unit

_FIX = Path(__file__).parent / "fixtures"


def _load_spend(path: Path) -> list[TokenSpend]:
    return [
        TokenSpend(ts=r["ts"], input_tokens=r["input_tokens"],
                   output_tokens=r["output_tokens"])
        for r in (
            json.loads(line)
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        )
    ]


def _events() -> list[dict]:
    return EventLedger(_FIX / "ledger_summary_events.jsonl").read()


def test_aggregate_over_committed_fixture_ledgers() -> None:
    summary = aggregate_ledger(
        _events(), _load_spend(_FIX / "ledger_summary_spend.jsonl"),
        period_start=1000.0, period_end=2000.0)
    assert isinstance(summary, LedgerSummary)
    # 3 in-window run_failure records (run_gate_failed noise ignored): 2 vp, 1 wave_ship
    assert summary.total_failures == 3
    assert summary.failures_by_stage == {"vp": 2, "wave_ship": 1}
    assert summary.failures_by_class == {"work": 2, "environment": 1}
    # in-window spend rows: (100+900) + (200+1800) = 3000
    assert summary.total_input_tokens == 300
    assert summary.total_output_tokens == 2700
    assert summary.total_tokens == 3000


def test_window_excludes_out_of_period_records() -> None:
    # Narrow [1000,1200): drops the ts=1500 wave_ship failure and the ts=1500 spend row.
    summary = aggregate_ledger(
        _events(), _load_spend(_FIX / "ledger_summary_spend.jsonl"),
        period_start=1000.0, period_end=1200.0)
    assert summary.total_failures == 2
    assert summary.failures_by_stage == {"vp": 2}
    assert summary.failures_by_class == {"work": 2}
    assert summary.total_input_tokens == 100
    assert summary.total_output_tokens == 900
    assert summary.total_tokens == 1000


def test_empty_ledgers_return_zeroed_summary() -> None:
    summary = aggregate_ledger([], [], period_start=0.0, period_end=1.0)
    assert summary.total_failures == 0
    assert summary.failures_by_stage == {}
    assert summary.failures_by_class == {}
    assert summary.total_tokens == 0
