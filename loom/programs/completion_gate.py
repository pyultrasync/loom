"""Program-completion expected-fail gate.

The per-run battery gate (loom/battery/__main__.py, #322) excludes a marked
red-by-design scenario (Scenario.expected_fail_reason) so an INDIVIDUAL run may
ship while its acceptance scenario is still red. Correct per-run, but a PROGRAM
must not be declared complete while a marked scenario stays red forever.

This gate enumerates every marker-carrying scenario across a program (marker
source: the committed scenario_*.py files, via discover_scenarios) and reads each
scenario's latest persisted red/green status from the durable red_status.jsonl
ledger (via loom.programs.read_model.read_battery_results). Completion is HELD
while any marked scenario's latest status is not green; ALLOWED once every marked
scenario has turned green. A marker still present but whose test now passes counts
as SATISFIED, not outstanding. Each evaluation emits exactly one typed event
(no silent seams).

Inventory (P43): the completion-proof / self-integration path
(loom/plan/proof.py write_proof) is the future consumer that will call
evaluate_completion_gate before declaring a program complete — wired in a
follow-up slice, the same shape as proof.py's own not-yet-wired importer.
"""

from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel, ConfigDict, model_validator

from loom.battery.__main__ import discover_scenarios
from loom.core.events import (
    EventLedger,
    event_program_completion_gate_cleared,
    event_program_completion_held,
    event_program_scenario_pass_gate_cleared,
    event_program_scenario_pass_gate_held,
)
from loom.programs.read_model import BatterySentinel, read_battery_results


class ProgramCompletionVerdict(BaseModel):
    """Typed verdict for the expected-fail completion gate (hard rule: typed
    contracts, not markers). completion_permitted is False while any marked
    scenario is still outstanding; extra fields fail loud."""

    model_config = ConfigDict(extra="forbid")

    program_id: str
    completion_permitted: bool
    outstanding: list[str]
    satisfied: list[str]


def _latest_status(battery_root: Path, program_id: str) -> dict[str, str]:
    """Latest persisted red/green status per scenario_id from red_status.jsonl.
    The ledger is append-only, so the LAST row for a scenario_id is its current
    status. A missing ledger (BatterySentinel) yields an empty map — every marked
    scenario then reads as still-outstanding (no green evidence yet)."""
    results = read_battery_results(Path(battery_root), program_id)
    if isinstance(results, BatterySentinel):
        return {}
    latest: dict[str, str] = {}
    for row in results:
        latest[row.scenario_id] = row.status
    return latest


def evaluate_completion_gate(
    battery_root: Path,
    program_id: str,
    *,
    events_ledger: EventLedger,
) -> ProgramCompletionVerdict:
    """Evaluate the program-completion expected-fail gate for `program_id`.

    Enumerates every marker-carrying scenario (Scenario.expected_fail_reason set)
    under battery_root/program_id and checks each against its latest persisted
    status. Completion is HELD (completion_permitted=False) while any marked
    scenario's latest status is not green; a marked scenario now green counts as
    satisfied. Emits exactly one typed event: event_program_completion_held with
    the outstanding scenarios (+ their reasons) when held, else
    event_program_completion_gate_cleared with the satisfied scenarios."""
    battery_dir = Path(battery_root) / program_id
    marked = {
        s.scenario_id: s.expected_fail_reason
        for s in discover_scenarios(battery_dir)
        if s.expected_fail_reason
    }
    latest = _latest_status(battery_root, program_id)
    outstanding = sorted(sid for sid in marked if latest.get(sid) != "green")
    satisfied = sorted(sid for sid in marked if latest.get(sid) == "green")
    permitted = not outstanding
    if permitted:
        events_ledger.append(
            kind=event_program_completion_gate_cleared,
            run_id=program_id,
            plan_slug=program_id,
            detail={"program_id": program_id, "satisfied": satisfied},
        )
    else:
        events_ledger.append(
            kind=event_program_completion_held,
            run_id=program_id,
            plan_slug=program_id,
            detail={
                "program_id": program_id,
                "outstanding": outstanding,
                "reasons": {sid: marked[sid] for sid in outstanding},
            },
        )
    return ProgramCompletionVerdict(
        program_id=program_id,
        completion_permitted=permitted,
        outstanding=outstanding,
        satisfied=satisfied,
    )


class ScenarioPassRecord(BaseModel):
    """One promised-scenario entry in a completion record: the scenario id and its
    latest persisted status. Typed, never a prose marker."""

    model_config = ConfigDict(extra="forbid")

    scenario_id: str
    status: str


class ProgramScenarioPassVerdict(BaseModel):
    """Typed verdict for the promised-scenario completion gate. completion_permitted
    is True iff EVERY promised scenario's latest persisted status is green; `failing`
    lists every promised scenario not green (red OR never-passed); `passing_run` is
    the attached record of the passing run (one green row per promised scenario) and
    attaches ONLY when completion is permitted; `ledger` is the durable run reference
    (the red_status.jsonl path). extra fields fail loud."""

    model_config = ConfigDict(extra="forbid")

    program_id: str
    completion_permitted: bool
    failing: list[str]
    passing_run: list[ScenarioPassRecord]
    ledger: str

    @model_validator(mode="after")
    def _record_iff_permitted(self) -> ProgramScenarioPassVerdict:
        if self.completion_permitted != (not self.failing):
            raise ValueError(
                "completion_permitted must be True iff no promised scenario is failing")
        if self.passing_run and not self.completion_permitted:
            raise ValueError(
                "passing-run record cannot attach to an un-permitted completion")
        return self


def evaluate_scenario_pass_gate(
    battery_root: Path,
    program_id: str,
    *,
    events_ledger: EventLedger,
) -> ProgramScenarioPassVerdict:
    """Completion gate over EVERY promised scenario (not only marked ones): the
    program is complete only when all its committed scenario_*.py scenarios have a
    latest persisted status of green. Reads the SAME durable red_status.jsonl source
    of truth as the PR #422 mid-run regression halt (via read_battery_results / the
    _latest_status helper), never re-running the battery. A promised scenario with NO
    result row is treated as NOT passing (never-passed). Pure read: writes no program
    state, so it cannot clobber a halt verdict. Emits exactly one typed event —
    _held (with the failing scenarios) when any promised scenario is not green, else
    _cleared (with the attached passing-run record)."""
    battery_dir = Path(battery_root) / program_id
    promised = sorted(s.scenario_id for s in discover_scenarios(battery_dir))
    latest = _latest_status(battery_root, program_id)
    failing = [sid for sid in promised if latest.get(sid) != "green"]
    permitted = not failing
    passing_run = (
        [ScenarioPassRecord(scenario_id=sid, status="green") for sid in promised]
        if permitted
        else []
    )
    ledger_path = str(battery_dir / "red_status.jsonl")
    if permitted:
        events_ledger.append(
            kind=event_program_scenario_pass_gate_cleared,
            run_id=program_id,
            plan_slug=program_id,
            detail={
                "program_id": program_id,
                "passing_run": [r.model_dump() for r in passing_run],
                "ledger": ledger_path,
            },
        )
    else:
        events_ledger.append(
            kind=event_program_scenario_pass_gate_held,
            run_id=program_id,
            plan_slug=program_id,
            detail={"program_id": program_id, "failing": failing},
        )
    return ProgramScenarioPassVerdict(
        program_id=program_id,
        completion_permitted=permitted,
        failing=failing,
        passing_run=passing_run,
        ledger=ledger_path,
    )
