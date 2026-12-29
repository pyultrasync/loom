"""P49 integration-evidence artifact writer — the completion proof for B59.

DERISKED DECISION (recorded per the plan's need): the proof lands as a STATE
ARTIFACT written directly to disk (``PROOF-<program>-<date>.md``), NOT through the
PR/gh flow. Rationale: the B59 self-integration loop runs autonomously (watchdog /
idle tick); making completion declaration depend on gh/network would couple the
'done' signal to the very substrate whose absence is a resource pause — a probe PASS
must write its own proof with zero network. The operator (or a later slice) promotes
the artifact to docs/integration/ by hand; that home is out of scope here. ``date``
is a PARAMETER, never a clock read, so the writer stays hermetic.

Inventory (P43): the B59 self-integration loop is the future consumer that will call
``write_proof`` on a probe PASS; no runtime importer exists yet by design.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from loom.battery.scenario import CommandRun, ScenarioStatus
from loom.core.events import event_program_completion_write_held

if TYPE_CHECKING:
    from loom.core.events import EventLedger


class AttemptRecord(BaseModel):
    """One entry of the program's attempt history (B59 step 4 re-run loop)."""

    model_config = ConfigDict(extra="forbid")

    attempt: int
    sha: str
    outcome: str


class NoBatteryEvidence(BaseModel):
    """Why the completion path bound NO battery for a program that declared
    use_cases: the missing config keys and the use_case ids left unbound. Field
    names mirror the battery-binding-from-brief UNBOUND shape (missing_config /
    unbound_use_cases) so neither contract needs a translation layer if both land."""

    model_config = ConfigDict(extra="forbid")

    reason: str
    missing_config: list[str] = Field(default_factory=list)
    unbound_use_cases: list[str] = Field(default_factory=list)


class ProofRefusedNoBattery(BaseModel):
    """Refusal verdict emitted INSTEAD of a green proof when a program declared
    use_cases but the completion path could bind no battery. A SEPARATE typed
    artifact, never a CompletionProof variant — consumers validate it with pydantic,
    never by grepping proof text (hard rule: typed contracts, not markers)."""

    model_config = ConfigDict(extra="forbid")

    verdict: Literal["proof_refused_no_battery"] = "proof_refused_no_battery"
    program_id: str
    evidence: NoBatteryEvidence


class ProofScenarioRow(BaseModel):
    """One per-scenario battery result embedded in a GREEN completion proof: the
    scenario id, its red/green outcome (single-sourced ScenarioStatus), and audit
    detail. A green proof carries one row per bound scenario so an operator audits
    the evidence inline, never re-running the battery."""

    model_config = ConfigDict(extra="forbid")

    scenario_id: str
    status: ScenarioStatus
    detail: str
    commands: list[CommandRun] = Field(default_factory=list)


class BatteryAbsent(BaseModel):
    """Typed marker that a program is ad-hoc (declares no use_cases), so its proof
    carries no battery rows BY DESIGN — absent-by-design, not a missing battery. A
    typed marker, never a magic string in proof text."""

    model_config = ConfigDict(extra="forbid")

    battery_absent: Literal[True] = True
    reason: str = "no use_cases declared"


class CompletionProof(BaseModel):
    """Typed inputs for the P49 artifact — never a prose marker (hard rule). Evidence
    fields: probe id, sha, timestamp, outcome ref.
    ``date`` is supplied (out_of_scope: no clock read inside the writer)."""

    model_config = ConfigDict(extra="forbid")

    program_id: str
    date: str
    probe_id: str
    sha: str
    timestamp: str
    outcome_ref: str
    attempts: list[AttemptRecord] = Field(default_factory=list)
    merged_pull_requests: list[str] = Field(default_factory=list)
    declared_use_cases: list[str] = Field(default_factory=list)
    scenario_rows: list[ProofScenarioRow] = Field(default_factory=list)
    battery_absent: BatteryAbsent | None = None

    @model_validator(mode="after")
    def _declared_use_cases_require_scenario_rows(self) -> CompletionProof:
        """A proof for a program that declared use_cases MUST carry scenario_rows; a
        program that could bind no battery emits ProofRefusedNoBattery INSTEAD of a
        proof (refusal is not a proof variant). battery_absent is the ad-hoc
        (no-use_cases) marker and cannot coexist with declared use_cases. Empty
        declared_use_cases leaves legacy/ad-hoc proofs valid unchanged."""
        if self.declared_use_cases and not self.scenario_rows:
            raise ValueError(
                "completion proof with declared use_cases must carry scenario_rows "
                "(bind-no-battery emits ProofRefusedNoBattery, not a proof)")
        if self.battery_absent is not None and self.declared_use_cases:
            raise ValueError("battery_absent marker contradicts declared use_cases")
        return self


def proof_filename(proof: CompletionProof) -> str:
    """Deterministic artifact name: ``PROOF-<program>-<date>.md``."""
    return f"PROOF-{proof.program_id}-{proof.date}.md"


def render_proof(proof: CompletionProof) -> str:
    """Pure render of the P49 integration-evidence markdown: the evidence header, a
    ``## merged pull requests`` section (one line per ref, or a sentence saying none is
    recorded), the attempt history, and a ``## battery`` section listing declared_use_cases
    and one ``scenario_id | status | detail`` line per scenario row, each followed by one
    line per command it ran with its exit status ("not recorded" when there is none), or
    the battery_absent reason when set, so an operator (or grep) audits the proof without
    re-deriving it."""
    lines = [
        f"# P49 integration-evidence — program {proof.program_id}",
        "",
        f"- date: {proof.date}",
        f"- probe: {proof.probe_id}",
        f"- sha: {proof.sha}",
        f"- timestamp: {proof.timestamp}",
        f"- outcome: {proof.outcome_ref}",
        "",
    ]
    lines.append("## merged pull requests")
    if proof.merged_pull_requests:
        for ref in proof.merged_pull_requests:
            lines.append(f"- {ref}")
    else:
        lines.append("- No merged pull request is recorded for this program.")
    lines.append("")
    lines.append("## attempt history")
    if proof.attempts:
        for a in proof.attempts:
            lines.append(f"- attempt {a.attempt}: {a.sha} — {a.outcome}")
    else:
        lines.append("- (none recorded)")
    lines.append("")
    lines.append("## battery")
    if proof.battery_absent is not None:
        lines.append(f"- battery absent: {proof.battery_absent.reason}")
    else:
        lines.append(f"- declared use_cases: {', '.join(proof.declared_use_cases) or '(none)'}")
        if proof.scenario_rows:
            for row in proof.scenario_rows:
                lines.append(f"- {row.scenario_id} | {row.status} | {row.detail}")
                for run in row.commands:
                    command = run.command.replace("\n", "\\n")
                    status = "not recorded" if run.exit_code is None else run.exit_code
                    lines.append(f"  - command: {command} | exit status: {status}")
                if not row.commands:
                    lines.append("  - command: not recorded | exit status: not recorded")
        else:
            lines.append("- (no scenario rows)")
    lines.append("")
    return "\n".join(lines)


def write_proof(
    proof: CompletionProof,
    out_dir: Path,
    *,
    battery_root: Path | None = None,
    events_ledger: EventLedger | None = None,
) -> Path | None:
    """Render and write the artifact under ``out_dir``, returning its path. Creates
    ``out_dir`` if absent. Pure state artifact — no PR, no branch, no gh.

    DARK completion gate (gate-completion-on-marked-scenario-check): when
    ``config().gate_completion_on_marked_scenarios`` is True AND both ``battery_root``
    and ``events_ledger`` are supplied, the built marked-scenario completion gate
    (loom.programs.completion_gate.evaluate_completion_gate) runs FIRST over
    ``proof.program_id``; a not-permitted verdict (a marked expected-to-fail scenario
    still red) emits event_program_completion_write_held and returns None WITHOUT
    writing the record. Switch OFF (default) or either seam absent == byte-identical
    prior behavior: no gate, no event, the artifact is always written."""
    from loom.config import config

    if (
        config().gate_completion_on_marked_scenarios
        and battery_root is not None
        and events_ledger is not None
    ):
        from loom.programs.completion_gate import evaluate_completion_gate

        verdict = evaluate_completion_gate(
            Path(battery_root), proof.program_id, events_ledger=events_ledger
        )
        if not verdict.completion_permitted:
            events_ledger.append(
                kind=event_program_completion_write_held,
                run_id=proof.program_id,
                plan_slug=proof.program_id,
                detail={
                    "program_id": proof.program_id,
                    "outstanding": verdict.outstanding,
                },
            )
            return None
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / proof_filename(proof)
    path.write_text(render_proof(proof), encoding="utf-8")
    return path
