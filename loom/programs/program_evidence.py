"""Shared battery/proof evidence reader for the CLI status + idle-advance surfaces.

The battery is resolved by ProgramBrief.config_answers['program'] (the key
run_battery_authoring writes battery/<program>/ under) and read from the runner
root (loom.battery.__main__ ``_REPO_ROOT / 'battery'``). The proof is read from
the watchdog proof_dir (rerun_bindings.build_bindings:
``Path(graph_checkpoint_path).parent / 'integration'``). The web program pages (loom.ui.programs_router) read through the same roots and
battery_ledger_key / current_scenario_rows.

Read-only: every no-result path yields a typed reason token; no exception
escapes read_program_evidence for missing or unreadable files.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from sqlmodel import Session

from loom.config import config
from loom.plan.edges import get_program_source
from loom.programs.read_model import (
    BatteryResultRow,
    read_battery_results,
    read_proof_artifacts,
)

NO_PROGRAM_SOURCE = "no-program-source"
NO_DECLARED_BATTERY = "no-declared-battery"
NO_BATTERY_RESULT = "no-battery-result"
BATTERY_UNREADABLE = "battery-unreadable"
PROOF_UNREADABLE = "proof-unreadable"


def default_battery_root() -> Path:
    return Path(__file__).resolve().parents[2] / "battery"


def default_proof_dir() -> Path:
    return Path(config().graph_checkpoint_path).parent / "integration"


@dataclass(frozen=True)
class ProgramEvidence:
    program_id: str
    battery_name: str | None
    battery_green: int | None
    battery_total: int | None
    battery_reason: str  # "" iff a result exists
    proof_filename: str | None
    proof_reason: str  # "" iff proof present or plainly absent; PROOF_UNREADABLE on read error

    @property
    def battery_summary(self) -> str:
        if self.battery_total is not None:
            return f"{self.battery_green}/{self.battery_total}"
        return f"missing({self.battery_reason})"

    @property
    def proof_summary(self) -> str:
        if self.proof_filename is not None:
            return self.proof_filename
        return "unreadable" if self.proof_reason == PROOF_UNREADABLE else "absent"

    @property
    def has_battery_result(self) -> bool:
        return self.battery_total is not None

    @property
    def has_proof(self) -> bool:
        return self.proof_filename is not None


def declared_battery_name(engine, program_id: str) -> tuple[str | None, str]:
    """The brief-declared battery name, or (None, reason). No program_id fallback."""
    with Session(engine) as session:
        source = get_program_source(session, program_id)
        if source is None:
            return None, NO_PROGRAM_SOURCE
        # Lazy: loom.plan.persist imports back into the plan package (cycle).
        from loom.plan.persist import source_brief

        brief = source_brief(source)
    name = brief.config_answers.get("program")
    if isinstance(name, str) and name.strip() != "":
        return name.strip(), ""
    return None, NO_DECLARED_BATTERY


def battery_ledger_key(engine, program_id: str) -> tuple[str, str]:
    """The battery/<key>/ directory the web program pages read: the brief-declared
    name (reason "") when one is declared, else program_id carrying the typed
    declared_battery_name miss reason (NO_PROGRAM_SOURCE / NO_DECLARED_BATTERY),
    which the pages render as data-battery-key-reason. read_program_evidence (the CLI
    status reader) keeps its no-program_id-fallback rule."""
    name, reason = declared_battery_name(engine, program_id)
    if name is not None:
        return name, ""
    return program_id, reason


def current_scenario_rows(rows: list[BatteryResultRow]) -> list[BatteryResultRow]:
    """Append-only ledger: the last row per scenario is current (first-seen order)."""
    latest: dict[str, BatteryResultRow] = {}
    for r in rows:
        latest[r.scenario_id] = r
    return list(latest.values())


def read_program_evidence(
    engine,
    program_id: str,
    *,
    battery_root: Path | None = None,
    proof_dir: Path | None = None,
) -> ProgramEvidence:
    root = Path(battery_root) if battery_root is not None else default_battery_root()
    pdir = Path(proof_dir) if proof_dir is not None else default_proof_dir()

    name, reason = declared_battery_name(engine, program_id)
    green: int | None = None
    total: int | None = None
    if name:
        rows = None
        try:
            rows = read_battery_results(root, name)
        except (json.JSONDecodeError, UnicodeDecodeError, OSError):
            reason = BATTERY_UNREADABLE
        if isinstance(rows, list) and rows:
            current = current_scenario_rows(rows)
            green = sum(1 for r in current if r.status == "green")
            total = len(current)
            reason = ""
        elif reason != BATTERY_UNREADABLE:
            reason = NO_BATTERY_RESULT

    proof_filename: str | None = None
    proof_reason = ""
    try:
        proofs = read_proof_artifacts(pdir, program_id)
    except (UnicodeDecodeError, OSError):
        proof_reason = PROOF_UNREADABLE
    else:
        if isinstance(proofs, list) and proofs:
            proof_filename = proofs[-1].filename  # sorted by name => newest dated PROOF

    return ProgramEvidence(
        program_id=program_id,
        battery_name=name,
        battery_green=green,
        battery_total=total,
        battery_reason=reason,
        proof_filename=proof_filename,
        proof_reason=proof_reason,
    )
