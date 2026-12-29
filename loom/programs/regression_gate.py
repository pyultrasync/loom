"""B60 part three — per-issue acceptance-scenario regression gate."""
from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from loom import switch_registry
from loom.battery.__main__ import run_program
from loom.battery.scenario import ScenarioResult
from loom.core.events import (
    event_program_scenario_regression_cleared,
    event_program_scenario_regression_skipped,
)
from loom.programs.read_model import BatterySentinel, read_battery_results

#: (program_id, checkout_path, *, battery_root) -> rows, each recorded to red_status.jsonl.
#: Real shape is loom.battery.__main__.run_program; tests inject a fake of THIS shape.
ScenarioBatchRunner = Callable[..., list[ScenarioResult]]
#: (battery_root, program_id) -> scenario_ids GREEN at the latest checkpoint.
BaselineReader = Callable[[Path, str], set[str]]


def _default_battery_root() -> Path:
    """loom's committed battery/ dir (mirrors loom.battery.__main__._REPO_ROOT)."""
    return Path(__file__).resolve().parents[2] / "battery"


def latest_green(battery_root: Path, program_id: str) -> set[str]:
    """scenario_ids whose LATEST red_status.jsonl row is green — the previously-passed
    baseline. Missing ledger (BatterySentinel) -> empty set (no prior pass)."""
    results = read_battery_results(Path(battery_root), program_id)
    if isinstance(results, BatterySentinel):
        return set()
    latest: dict[str, str] = {}
    for row in results:
        latest[row.scenario_id] = row.status
    return {sid for sid, status in latest.items() if status == "green"}


def detect_regression(previously_green: set[str], fresh: list[ScenarioResult]) -> list[str]:
    """Pure: sorted scenario_ids green at baseline and now red. Exact set membership +
    exact status equality; a scenario absent from `fresh` is not observed and never
    counted a regression."""
    now_status = {r.scenario_id: r.status for r in fresh}
    return sorted(sid for sid in previously_green if now_status.get(sid) == "red")


def regressed_after_success(
    program_id: str,
    issue_id: str,
    *,
    checkout_path: str | None,
    battery_root: Path | None = None,
    ledger: Any = None,
    run_all: ScenarioBatchRunner = run_program,
    read_baseline: BaselineReader = latest_green,
    now: Callable[[], float] = time.time,
) -> bool:
    """Re-run the program's scenarios after one successful issue; report whether a
    previously-green scenario regressed. checkout_path absent -> emit _skipped and return
    False (feature on, nothing to run — never silent). Else read baseline BEFORE running
    (run_all appends fresh rows), run every scenario, emit exactly one of _halt / _cleared."""
    root = _default_battery_root() if battery_root is None else Path(battery_root)
    if not checkout_path:
        if ledger is not None:
            ledger.append(kind=event_program_scenario_regression_skipped,
                          run_id=issue_id or program_id, plan_slug=program_id,
                          detail={"program_id": program_id, "issue_id": issue_id,
                                  "reason": "no checkout_path threaded into the program driver",
                                  "ts": now()})
        return False
    previously_green = read_baseline(root, program_id)
    fresh = run_all(program_id, Path(checkout_path), battery_root=root)
    regressed = detect_regression(previously_green, fresh)
    if ledger is not None:
        detail = {"program_id": program_id, "issue_id": issue_id,
                  "regressed": regressed,
                  "previously_green": sorted(previously_green), "ts": now()}
        if regressed:
            # program-scenario-regression-halt FIRES: record through the dark-switch
            # registry so the halt carries switch_knob and the silence-detector sees a
            # live record_fire call site (wire-switch-fire-recording).
            switch_registry.record_fire(
                ledger, "PROGRAM_SCENARIO_REGRESSION_HALT",
                run_id=issue_id or program_id, plan_slug=program_id, detail=detail)
        else:
            ledger.append(
                kind=event_program_scenario_regression_cleared,
                run_id=issue_id or program_id, plan_slug=program_id, detail=detail)
    return bool(regressed)
