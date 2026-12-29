"""loom.ledger_summary_report — owner-facing read of the B6 aggregator.

Reads loom's own ledgers over a bounded [period_start, period_end) window (the
EventLedger JSONL + quota_ledger spend rows), feeds them to the pure
loom.ledger_summary.aggregate_ledger core, and renders a plain-text summary:
failures by stage and failure class plus token spend. Read-only: no ledger append,
no session commit. Production caller is `python -m loom.plan ledger-summary`.
"""
from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from sqlmodel import Session, select

from loom.core.events import EventLedger
from loom.failure_grouping import group_recurring_failures
from loom.ledger_summary import (
    RUN_FAILURE_KIND,
    LedgerSummary,
    TokenSpend,
    _in_window,
    aggregate_ledger,
)
from loom.storage import QuotaLedger

#: Rendered under a breakdown header when that breakdown has no rows — never blank.
NO_ROWS = "  (none in period)"
#: Final line when the period holds neither failures nor token spend.
EMPTY_PERIOD_LINE = "empty period: no failures and no token spend recorded"
#: Opt-in section (ledger-summary --recurring-signatures): header, explicit-empty and
#: explicit-unavailable lines. Recurring = count >= 2, loom.failure_grouping's threshold.
RECURRING_HEADER = "recurring failure signatures (count >= 2):"
NO_RECURRING_LINE = "  no failure signatures recurred in period"
RECURRING_UNAVAILABLE = "  signature data unavailable: "


def read_spend(engine, *, period_start: float, period_end: float) -> list[TokenSpend]:
    """quota_ledger rows in the half-open [period_start, period_end) window, narrowed
    to TokenSpend. Read-only: no commit, no writes."""
    with Session(engine) as s:
        rows = s.exec(
            select(QuotaLedger).where(
                QuotaLedger.ts >= period_start, QuotaLedger.ts < period_end
            )
        ).all()
    return [
        TokenSpend(ts=r.ts, input_tokens=r.input_tokens, output_tokens=r.output_tokens)
        for r in rows
    ]


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).isoformat()


def _breakdown(header: str, counts: dict[str, int]) -> list[str]:
    lines = [header]
    if not counts:
        lines.append(NO_ROWS)
        return lines
    lines.extend(f"  {key}: {n}" for key, n in sorted(counts.items()))
    return lines


def render_ledger_summary(
    summary: LedgerSummary, *, ledger_path: Path, ledger_present: bool
) -> str:
    """Plain-text rendering of one LedgerSummary; rows in sorted() key order, empty
    sections and an empty period rendered explicitly."""
    ledger_line = f"event ledger: {ledger_path}"
    if not ledger_present:
        ledger_line += " (absent: no events read)"
    lines = [
        f"ledger summary [{_iso(summary.period_start)}, {_iso(summary.period_end)})",
        ledger_line,
        f"failures: {summary.total_failures}",
        *_breakdown("failures by stage:", summary.failures_by_stage),
        *_breakdown("failures by class:", summary.failures_by_class),
        (
            f"token spend: input={summary.total_input_tokens} "
            f"output={summary.total_output_tokens} total={summary.total_tokens}"
        ),
    ]
    if summary.total_failures == 0 and summary.total_tokens == 0:
        lines.append(EMPTY_PERIOD_LINE)
    return "\n".join(lines)


def _recurring_section(events: list[dict], *, ledger_present: bool,
                       period_start: float, period_end: float) -> list[str]:
    """Opt-in section: each signature seen >= 2 times in [period_start, period_end),
    once, count desc then signature fields asc (group_recurring_failures' order).
    Absent ledger / record lacking a signature field render as unavailable, never
    as 'none recurred'."""
    lines = [RECURRING_HEADER]
    if not ledger_present:
        lines.append(RECURRING_UNAVAILABLE + "event ledger absent")
        return lines
    in_period = [rec for rec in events
                 if rec.get("kind") == RUN_FAILURE_KIND
                 and _in_window(float(rec.get("ts", 0.0)), period_start, period_end)]
    try:
        groups = group_recurring_failures(in_period)
    except KeyError as exc:
        lines.append(RECURRING_UNAVAILABLE + f"run_failure record missing {exc.args[0]}")
        return lines
    if not groups:
        lines.append(NO_RECURRING_LINE)
        return lines
    lines.extend(f"  {g.count}x class={g.signature.failure_class} stage={g.signature.stage} "
                 f"rule={g.signature.classifying_rule}" for g in groups)
    return lines


def ledger_summary_report(
    engine, ledger_path: Path, *, period_start: float, period_end: float,
    recurring: bool = False,
) -> str:
    """Read both ledgers over [period_start, period_end), aggregate, render.
    recurring=True appends the recurring-signatures section."""
    present = ledger_path.exists()
    events = EventLedger(ledger_path).read()
    summary = aggregate_ledger(
        events,
        read_spend(engine, period_start=period_start, period_end=period_end),
        period_start=period_start,
        period_end=period_end,
    )
    text = render_ledger_summary(summary, ledger_path=ledger_path, ledger_present=present)
    if not recurring:
        return text
    section = _recurring_section(events, ledger_present=present,
                                 period_start=period_start, period_end=period_end)
    return text + "\n" + "\n".join(section)
