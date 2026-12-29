"""B11 report-only quota-window calibration (SIMULATION E10 — quota/substrate
limit family). Hermetic: no network, no live Plane; a fixture event list + an
injected spend seam. Every case proves the calibrator is READ-ONLY and dark by
construction."""
from __future__ import annotations

from pathlib import Path

import pytest

from loom.core.events import (
    event_run_paused_unclassified_substrate,
    event_run_repaused_substrate_limit,
)
from loom.quota_calibration import (
    CalibrationRecommendation,
    recommend_window,
    refusal_spends,
    replay_report,
)

pytestmark = pytest.mark.unit


def test_recommend_window_min_rule():
    """E10: recommended = min observed spend-at-refusal + datapoint count."""
    rec = recommend_window([9000, 5000, 7000])
    assert rec == CalibrationRecommendation(recommended_window=5000, datapoint_count=3)


def test_recommend_window_zero_datapoints():
    """E10 edge n=0: None recommendation, count 0, never a crash or spurious number."""
    rec = recommend_window([])
    assert rec.recommended_window is None
    assert rec.datapoint_count == 0


def test_refusal_spends_joins_only_refusal_kinds():
    """E10: join uses run_id of the two refusal kinds only; other kinds/rows skipped."""
    events = [
        {"kind": event_run_repaused_substrate_limit, "run_id": "a"},
        {"kind": event_run_paused_unclassified_substrate, "run_id": "b"},
        {"kind": "run_failure", "run_id": "c"},
        {"kind": event_run_repaused_substrate_limit},
    ]
    spend = {"a": 8000, "b": 6000, "c": 999}
    assert refusal_spends(events, lambda rid: spend[rid]) == [8000, 6000]


def test_replay_report_shows_recommended_and_in_force():
    """E10: report line carries BOTH numbers (recommended AND in-force) + count."""
    events = [
        {"kind": event_run_repaused_substrate_limit, "run_id": "a"},
        {"kind": event_run_paused_unclassified_substrate, "run_id": "b"},
    ]
    line = replay_report(events, lambda rid: {"a": 7000, "b": 5000}[rid], in_force_cap=4000)
    assert "recommended_window=5000" in line
    assert "in_force_cap=4000" in line
    assert "datapoints=2" in line


def test_replay_report_no_datapoints_message():
    """E10: no recorded refusals -> explicit 'no recommendation', in-force still
    shown, never a spurious number, never a crash."""
    line = replay_report([], lambda rid: 0, in_force_cap=4000)
    assert "no recommendation" in line
    assert "in_force_cap=4000" in line
    assert "recommended_window=" not in line


def test_calibration_is_report_only_and_dark():
    """E10 regression-lock: replay mutates NOTHING (in-force cap unchanged), and NO
    non-test loom module imports the calibrator (no edge from budget/admission
    into it — dark by construction)."""
    from loom import budget

    before = budget.resolve_cap(4000, None)
    line = replay_report(
        [{"kind": event_run_repaused_substrate_limit, "run_id": "a"}],
        lambda rid: 6000, in_force_cap=before,
    )
    assert budget.resolve_cap(4000, None) == before
    assert "recommended_window=6000" in line

    root = Path(__file__).resolve().parents[1] / "loom"
    importers = [
        p.name for p in root.rglob("*.py")
        if "quota_calibration" in p.read_text(encoding="utf-8")
        and p.name != "quota_calibration.py"
    ]
    assert importers == [], f"calibrator must stay dark; referenced by {importers}"


def test_replay_report_never_raises_run_budget_exceeded():
    """E10: the calibrator never raises enforcing RunBudgetExceeded, even when a
    recorded refusal spend exceeds the in-force cap."""
    from loom.budget import RunBudgetExceeded

    try:
        replay_report(
            [{"kind": event_run_repaused_substrate_limit, "run_id": "a"}],
            lambda rid: 999999, in_force_cap=10,
        )
    except RunBudgetExceeded:  # pragma: no cover
        pytest.fail("calibration must be report-only, never enforce")
