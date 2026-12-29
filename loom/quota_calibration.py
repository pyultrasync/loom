"""B11 quota-window calibration — REPORT-ONLY, dark by construction.

Learn the real per-run token window from RECORDED substrate refusals and print
the value it WOULD recommend beside the value currently in force. Nothing here
enforces: no cap is set, no config/env is written, RunBudgetExceeded is never
raised. There is deliberately NO import edge from budget resolution
(loom/budget.py) or the run-admission path (loom/runner/) INTO this module —
grep-checkable and regression-locked. A person still sets the number.
"""
from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from loom.budget import resolve_cap
from loom.config import config, load_env
from loom.core.events import (
    EventLedger,
    event_run_paused_unclassified_substrate,
    event_run_repaused_substrate_limit,
)

# The two typed substrate-refusal events whose run_id joins to a spend datapoint.
# Read-only consumer of what loom already records (loom/core/events.py); this
# plan never changes how refusals are detected or recorded.
REFUSAL_EVENT_KINDS = frozenset({
    event_run_repaused_substrate_limit,
    event_run_paused_unclassified_substrate,
})


@dataclass(frozen=True)
class CalibrationRecommendation:
    """Typed calibration result: the recommended window (None when no datapoints)
    and the count of recorded refusals it learned from. Advisory only."""

    recommended_window: int | None
    datapoint_count: int


def recommend_window(spends: Sequence[int]) -> CalibrationRecommendation:
    """Pure documented rule: recommended window = the MINIMUM observed
    spend-at-refusal (set the cap below the lowest point the substrate refused
    at), paired with the datapoint count. Zero datapoints -> None recommendation,
    count 0. Side-effect-free, never raises."""
    if not spends:
        return CalibrationRecommendation(recommended_window=None, datapoint_count=0)
    return CalibrationRecommendation(
        recommended_window=min(spends), datapoint_count=len(spends))


def refusal_spends(events: Sequence[dict], spend_of: Callable[[str], int]) -> list[int]:
    """Join each recorded substrate-refusal event to its run's durable spend.
    Read-only: `events` is EventLedger.read() output; `spend_of` is the
    loom.storage.run_spend seam. Non-refusal kinds and run_id-less rows are
    skipped."""
    spends: list[int] = []
    for rec in events:
        if rec.get("kind") in REFUSAL_EVENT_KINDS:
            run_id = rec.get("run_id")
            if run_id:
                spends.append(spend_of(run_id))
    return spends


def format_report(rec: CalibrationRecommendation, in_force_cap: int | None) -> str:
    """One report line pairing the recommendation with the value in force.
    Advisory only — never sets, never enforces. Zero datapoints prints an
    explicit 'no recommendation', never a spurious number."""
    if rec.datapoint_count == 0:
        return ("quota-calibration (report-only): no recorded substrate refusals "
                f"— no recommendation; in_force_cap={in_force_cap}")
    return ("quota-calibration (report-only): recommended_window="
            f"{rec.recommended_window} in_force_cap={in_force_cap} "
            f"datapoints={rec.datapoint_count}")


def replay_report(
    events: Sequence[dict],
    spend_of: Callable[[str], int],
    in_force_cap: int | None,
) -> str:
    """Report-only replay: recommend from recorded refusals and pair with the
    in-force cap. Injected read seams only — sets/enforces/writes NOTHING."""
    rec = recommend_window(refusal_spends(events, spend_of))
    return format_report(rec, in_force_cap)


def main(argv: list[str] | None = None) -> int:
    """Operator CLI (`python -m loom.quota_calibration`): read the events ledger
    through the sanctioned EventLedger.read() seam, join refusals to durable
    per-run spend (loom.storage.run_spend), resolve the in-force cap via
    loom.budget.resolve_cap, and PRINT the report. Report-only — exit code is
    always 0 and no cap is ever set."""
    from pathlib import Path

    from sqlmodel import Session

    from loom.storage import make_engine, run_spend

    load_env()  # entrypoint-only .env load (config() itself is env-pure)
    ledger = EventLedger(Path(config().graph_checkpoint_path).parent / "events.jsonl")
    in_force_cap = resolve_cap(config().run_budget_tokens, None)
    engine = make_engine(config().database_url)
    events = ledger.read()
    with Session(engine) as session:
        line = replay_report(events, lambda rid: run_spend(session, rid), in_force_cap)
    print(line)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
