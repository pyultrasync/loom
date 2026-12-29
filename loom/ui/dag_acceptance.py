"""Use-case acceptance lights for /ui/dag (program-dag-use-case-acceptance-lights).

Behind DAG_ACCEPTANCE_LIGHTS (default on): when on, read_dag asks this module for
one light per brief use case of each program — pass (latest recorded battery row is
green), fail (latest row carries any other status) or not-yet-run (no row). Read-only:
the battery ledger is read through the same key and latest-wins rules the program pages
and status CLI use (program_evidence.battery_ledger_key / current_scenario_rows). Every
render emits a typed dag_acceptance_lights_shown; every no-result path emits a typed
dag_acceptance_lights_skipped carrying its reason.
"""
from __future__ import annotations

import json
from pathlib import Path

from sqlmodel import Session as DBSession

from loom.config import config
from loom.core.events import (
    EventLedger,
    event_dag_acceptance_lights_shown,
    event_dag_acceptance_lights_skipped,
)
from loom.plan.edges import get_program_source
from loom.programs import program_evidence
from loom.programs.read_model import read_battery_results

LIGHT_PASS = "pass"
LIGHT_FAIL = "fail"
LIGHT_NOT_RUN = "not-yet-run"
_GREEN = "green"
NO_USE_CASES = "no-use-cases"
_LIGHT_HUE = {
    LIGHT_PASS: "var(--pus-status-succeeded)",
    LIGHT_FAIL: "var(--pus-status-failed)",
    LIGHT_NOT_RUN: "var(--pus-text-dim)",
}


def default_ledger() -> EventLedger:
    """The events ledger beside the graph checkpoint (same location as the run ledger)."""
    return EventLedger(Path(config().graph_checkpoint_path).parent / "events.jsonl")


def light_for(status: str | None) -> str:
    """No row -> not-yet-run; exactly 'green' -> pass; any other recorded status -> fail."""
    if status is None:
        return LIGHT_NOT_RUN
    if status == _GREEN:
        return LIGHT_PASS
    return LIGHT_FAIL


def use_case_lights(engine, program_id: str, *, ledger: EventLedger) -> list[dict]:
    """One light per brief use case of program_id, in brief order (read-only)."""
    with DBSession(engine) as db:
        source = get_program_source(db, program_id)
    if source is None:
        ledger.append(
            kind=event_dag_acceptance_lights_skipped, run_id=program_id,
            detail={"program_id": program_id, "reason": program_evidence.NO_PROGRAM_SOURCE})
        return []

    from loom.plan.persist import source_brief  # lazy: import cycle via loom.plan

    use_cases = source_brief(source).use_cases
    if not use_cases:
        ledger.append(
            kind=event_dag_acceptance_lights_skipped, run_id=program_id,
            detail={"program_id": program_id, "reason": NO_USE_CASES})
        return []

    key, _reason = program_evidence.battery_ledger_key(engine, program_id)
    latest: dict[str, str] = {}
    try:
        rows = read_battery_results(program_evidence.default_battery_root(), key)
    except (json.JSONDecodeError, UnicodeDecodeError, OSError, AttributeError) as exc:
        ledger.append(
            kind=event_dag_acceptance_lights_skipped, run_id=program_id,
            detail={"program_id": program_id, "reason": program_evidence.BATTERY_UNREADABLE,
                    "battery_key": key, "error": repr(exc)})
        rows = None

    if isinstance(rows, list) and rows:
        latest = {r.scenario_id: r.status for r in program_evidence.current_scenario_rows(rows)}
    elif rows is not None:
        ledger.append(
            kind=event_dag_acceptance_lights_skipped, run_id=program_id,
            detail={"program_id": program_id, "reason": program_evidence.NO_BATTERY_RESULT,
                    "battery_key": key})

    lights = [
        {"use_case_id": uc.id, "state": s, "hue": _LIGHT_HUE[s]}
        for uc in use_cases
        for s in (light_for(latest.get(uc.id)),)
    ]
    counts = {state: sum(1 for light in lights if light["state"] == state)
              for state in (LIGHT_PASS, LIGHT_FAIL, LIGHT_NOT_RUN)}
    ledger.append(
        kind=event_dag_acceptance_lights_shown, run_id=program_id,
        detail={"program_id": program_id, "battery_key": key,
                "pass": counts[LIGHT_PASS], "fail": counts[LIGHT_FAIL],
                "not_yet_run": counts[LIGHT_NOT_RUN]})
    return lights
