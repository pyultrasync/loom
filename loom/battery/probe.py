"""B60 satisfied-verdict scenario probe: map an issue to a
battery scenario, run it against a target checkout, and return a typed
GREEN/RED/UNMAPPED verdict with captured evidence. Standalone so it is hermetically
testable without the executor/graph; the verdict gate (sibling plan) consumes it.

Mapping is deterministic:
- issue.advances present (B60 use-case linkage, IssueSpec.advances -> UseCase.id, and
  authored scenario_ids ARE the use-case ids, e.g. 'uc-cli-twin'): the first scenario
  in discovery order whose scenario_id is exactly one of advances maps;
- absent advances: the first scenario whose scenario_id CONTAINS issue.id
  (case-sensitive substring) maps;
- no match -> UNMAPPED (no evidence).
Execution goes through the injectable `run=` seam (default
loom.battery.scenario.run_scenario) so hermetic tests never execute a real scenario.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from loom.battery.__main__ import discover_scenarios
from loom.battery.scenario import Scenario, ScenarioResult, run_scenario

ProbeVerdict = Literal["green", "red", "unmapped", "refusal"]

#: (scenario, checkout_path=) -> typed red/green row. Real shape is
#: loom.battery.scenario.run_scenario; tests inject a fake of THIS shape.
ScenarioRunner = Callable[..., ScenarioResult]


class IssueRef(BaseModel):
    """Minimal typed issue view the probe maps from: `id` (the containment key) and
    `advances` (the B60 use-case linkage, IssueSpec.advances). extra fields fail loud."""

    model_config = ConfigDict(extra="forbid")

    id: str
    advances: list[str] = Field(default_factory=list)


class ScenarioEvidence(BaseModel):
    """Captured evidence for a scenario that ran (both GREEN and RED carry it)."""

    model_config = ConfigDict(extra="forbid")

    scenario_id: str
    entry: str
    output_excerpt: str


class ProbeResult(BaseModel):
    """Typed tri-state outcome. `evidence` is present iff a scenario ran (green/red);
    UNMAPPED carries none."""

    model_config = ConfigDict(extra="forbid")

    verdict: ProbeVerdict
    evidence: ScenarioEvidence | None = None
    battery_dir_resolved: bool = False
    has_use_cases: bool = False


def resolve_scenario(issue: IssueRef, scenarios: list[Scenario]) -> Scenario | None:
    """Deterministically map `issue` to at most one scenario: advances-linkage first
    (exact scenario_id membership in issue.advances), else scenario_id containment of
    issue.id. Discovery order breaks ties. None when nothing matches."""
    if issue.advances:
        for scenario in scenarios:
            if scenario.scenario_id in issue.advances:
                return scenario
        return None
    for scenario in scenarios:
        if issue.id and issue.id in scenario.scenario_id:
            return scenario
    return None


def probe_issue(
    issue: IssueRef,
    scenarios: list[Scenario],
    *,
    checkout_path: Path,
    run: ScenarioRunner = run_scenario,
) -> ProbeResult:
    """Resolve `issue` to a battery scenario and run it against `checkout_path` through
    the injectable `run` seam. Returns GREEN/RED with captured evidence, or UNMAPPED
    (no evidence) when no scenario maps."""
    scenario = resolve_scenario(issue, scenarios)
    if scenario is None:
        return ProbeResult(verdict="unmapped")
    result: ScenarioResult = run(scenario, checkout_path=Path(checkout_path))
    evidence = ScenarioEvidence(
        scenario_id=result.scenario_id,
        entry=f"{result.program_id}/{result.scenario_id}.check",
        output_excerpt=f"status={result.status}",
    )
    return ProbeResult(verdict=result.status, evidence=evidence)


def resolve_battery_dir(
    battery_root: Path, *, program_uuid: str, program_slug: str
) -> Path | None:
    """Locate a program's committed battery directory: try the program UUID first, then
    the brief's config_answers 'program' slug. (PR #247 threads the RunBrief onto the run
    object, so the satisfied-verdict probe reads program_uuid + program_slug from the
    run's brief.) Returns the first EXISTING directory, or None when neither resolves —
    deterministic exact directory existence, never a glob on the dir name."""
    root = Path(battery_root)
    for key in (program_uuid, program_slug):
        if key and (candidate := root / key).is_dir():
            return candidate
    return None


def probe_satisfied_issue(
    issue: IssueRef,
    *,
    battery_root: Path,
    program_uuid: str,
    program_slug: str,
    has_use_cases: bool,
    checkout_path: Path,
    run: ScenarioRunner = run_scenario,
    discover: Callable[[Path], list[Scenario]] = discover_scenarios,
) -> ProbeResult:
    """Satisfied-verdict probe with dual battery resolution + refusal semantics. Resolve
    the battery dir (UUID then slug), discover its scenario_*.py, and map the issue via
    resolve_scenario (advances exact-match; authored scenario_ids equal the
    scenario_NN_<use_case_id>.py filename token). A mapped scenario runs (green/red with
    evidence). When nothing maps: REFUSAL iff the brief declares use_cases AND a battery
    dir resolved (mapping broken, not absent); otherwise UNMAPPED — satisfied_unverified
    survives only for programs with NO declared use cases. Closes run 2f60356f (issue
    resolved 'done' in 32s with no PR and no refusal)."""
    battery_dir = resolve_battery_dir(
        battery_root, program_uuid=program_uuid, program_slug=program_slug
    )
    scenarios = discover(battery_dir) if battery_dir is not None else []
    scenario = resolve_scenario(issue, scenarios)
    if scenario is None:
        if has_use_cases and battery_dir is not None:
            return ProbeResult(verdict="refusal",
                               battery_dir_resolved=battery_dir is not None,
                               has_use_cases=has_use_cases)
        return ProbeResult(verdict="unmapped",
                           battery_dir_resolved=battery_dir is not None,
                           has_use_cases=has_use_cases)
    result: ScenarioResult = run(scenario, checkout_path=Path(checkout_path))
    evidence = ScenarioEvidence(
        scenario_id=result.scenario_id,
        entry=f"{result.program_id}/{result.scenario_id}.check",
        output_excerpt=f"status={result.status}",
    )
    return ProbeResult(verdict=result.status, evidence=evidence,
                       battery_dir_resolved=battery_dir is not None,
                       has_use_cases=has_use_cases)
