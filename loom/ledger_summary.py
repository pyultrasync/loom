"""loom.ledger_summary — B6 read-back aggregator over loom's own ledgers.

loom writes run outcomes, failures and token spend to its ledgers but never reads
them back. This PURE core consumes records already read from those ledgers over a
bounded [period_start, period_end) window and returns one typed LedgerSummary:
failure outcomes grouped by stage, a count per §6.1 failure class, and aggregate
token spend. No I/O, no DB, no config reads — the caller injects the records
(EventLedger.read() dicts + quota_ledger spend rows), mirroring loom.budget's pure
core. The downstream failure-signature slice (the B-item this unblocks) is its
future consumer.
"""
from __future__ import annotations

from collections import Counter

from pydantic import BaseModel, ConfigDict

#: The canonical terminal-failure OUTCOME event: loom/core/graph_main.py appends
#: exactly one per failed run, its detail a FailureRecord dump carrying BOTH `stage`
#: and `failure_class`. Aggregating this ONE kind yields stage-grouped outcomes and
#: per-class counts from a single real record shape (no cross-source join here).
RUN_FAILURE_KIND = "run_failure"


class TokenSpend(BaseModel):
    """One quota_ledger spend row narrowed to the fields spend aggregation needs
    (loom.storage.QuotaLedger: input_tokens + output_tokens at wall-clock ts)."""

    model_config = ConfigDict(extra="forbid")

    ts: float
    input_tokens: int = 0
    output_tokens: int = 0


class LedgerSummary(BaseModel):
    """Typed behaviour summary over one bounded period. Counts are plain dicts so a
    downstream reader (render / failure-signature) consumes them without re-parsing."""

    model_config = ConfigDict(extra="forbid")

    period_start: float
    period_end: float
    total_failures: int
    failures_by_stage: dict[str, int]
    failures_by_class: dict[str, int]
    total_input_tokens: int
    total_output_tokens: int
    total_tokens: int


def _in_window(ts: float, start: float, end: float) -> bool:
    """Half-open [start, end): a record exactly at `end` belongs to the next period,
    never double-counted across adjacent windows."""
    return start <= ts < end


def aggregate_ledger(
    events: list[dict],
    spend: list[TokenSpend],
    *,
    period_start: float,
    period_end: float,
) -> LedgerSummary:
    """Aggregate loom's own ledger records over [period_start, period_end).

    `events` is EventLedger.read() output; ONLY RUN_FAILURE_KIND records contribute
    to the failure breakdowns (each carries detail.stage + detail.failure_class from
    its FailureRecord dump). `spend` is the quota_ledger rows. Pure: no I/O."""
    by_stage: Counter[str] = Counter()
    by_class: Counter[str] = Counter()
    total_failures = 0
    for rec in events:
        if rec.get("kind") != RUN_FAILURE_KIND:
            continue
        if not _in_window(float(rec.get("ts", 0.0)), period_start, period_end):
            continue
        detail = rec.get("detail") or {}
        by_stage[str(detail["stage"])] += 1
        by_class[str(detail["failure_class"])] += 1
        total_failures += 1
    total_in = 0
    total_out = 0
    for row in spend:
        if not _in_window(row.ts, period_start, period_end):
            continue
        total_in += row.input_tokens
        total_out += row.output_tokens
    return LedgerSummary(
        period_start=period_start,
        period_end=period_end,
        total_failures=total_failures,
        failures_by_stage=dict(by_stage),
        failures_by_class=dict(by_class),
        total_input_tokens=total_in,
        total_output_tokens=total_out,
        total_tokens=total_in + total_out,
    )
