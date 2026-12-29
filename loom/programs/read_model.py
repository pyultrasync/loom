"""Shared read-only query layer for the web surface and CLI twin.

All functions perform SELECT-only operations — no writes, no mutations.
Plane connection/timeout errors degrade to PlaneSentinel(status='unavailable').
Missing battery directories degrade to BatterySentinel(status='missing').
Missing proof artifacts degrade to ProofSentinel(status='absent').
Runs with program_id IS NULL are collected as GhostRefireSentinel.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from sqlmodel import Session, select

from loom.plan.edges import ProgramHold, ProgramNode, list_program_nodes
from loom.plane.schemas import PlaneAPIError
from loom.storage import Run

# ── sentinel types ─────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class PlaneSentinel:
    status: str  # 'unavailable'


@dataclass(frozen=True)
class BatterySentinel:
    status: str  # 'missing'


@dataclass(frozen=True)
class ProofSentinel:
    status: str  # 'absent'


@dataclass(frozen=True)
class GhostRefireSentinel:
    run_id: str
    user_id: str
    need: str
    status: str


# ── plain result types ─────────────────────────────────────────────────────────

@dataclass
class ProgramRow:
    program_id: str
    user_id: str
    need: str
    status: str
    created_ts: float
    updated_ts: float


@dataclass
class ProgramNodeRow:
    program_id: str
    issue_id: str
    need: str
    status: str
    pr_url: str
    updated_ts: float


@dataclass
class BatteryResultRow:
    program_id: str
    scenario_id: str
    theme: str
    status: str


@dataclass
class ProofArtifact:
    program_id: str
    filename: str
    content: str


# ── query functions ────────────────────────────────────────────────────────────

def list_programs(session: Session) -> list[ProgramRow]:
    """All programs that have at least one associated run."""
    rows = session.exec(
        select(Run).where(Run.program_id.is_not(None))  # type: ignore[union-attr]
    ).all()
    seen: dict[str, ProgramRow] = {}
    for r in rows:
        pid = r.program_id
        if pid and pid not in seen:
            seen[pid] = ProgramRow(
                program_id=pid,
                user_id=r.user_id,
                need=r.need,
                status=r.status.value,
                created_ts=r.created_ts,
                updated_ts=r.updated_ts,
            )
    return list(seen.values())


def get_program_nodes(session: Session, program_id: str) -> list[ProgramNodeRow]:
    """Read-only snapshot of all nodes for a program."""
    nodes: list[ProgramNode] = list_program_nodes(session, program_id)
    return [
        ProgramNodeRow(
            program_id=n.program_id,
            issue_id=n.issue_id,
            need=n.need,
            status=n.status,
            pr_url=n.pr_url,
            updated_ts=n.updated_ts,
        )
        for n in nodes
    ]


def get_plane_issue(
    plane_client: Any,
    project_id: str,
    issue_id: str,
) -> Any | PlaneSentinel:
    """Fetch a Plane issue; degrade to PlaneSentinel on connection/timeout errors."""
    try:
        return plane_client.get_issue(project_id, issue_id)
    except (ConnectionError, TimeoutError, OSError, httpx.TransportError, PlaneAPIError):
        return PlaneSentinel(status="unavailable")


def read_battery_results(
    battery_root: Path,
    program_id: str,
) -> list[BatteryResultRow] | BatterySentinel:
    """Read battery results from the red_status.jsonl ledger.

    Returns BatterySentinel(status='missing') when the directory or ledger is absent.
    """
    ledger = Path(battery_root) / program_id / "red_status.jsonl"
    if not ledger.exists():
        return BatterySentinel(status="missing")
    results: list[BatteryResultRow] = []
    for line in ledger.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        obj = json.loads(line)
        results.append(
            BatteryResultRow(
                program_id=obj.get("program_id", program_id),
                scenario_id=obj.get("scenario_id", ""),
                theme=obj.get("theme", ""),
                status=obj.get("status", ""),
            )
        )
    return results


def read_proof_artifacts(
    proof_dir: Path,
    program_id: str,
) -> list[ProofArtifact] | ProofSentinel:
    """Read proof artifacts (PROOF-<program>-<date>.md) from proof_dir.

    Returns ProofSentinel(status='absent') when the directory is absent or
    no matching proof files exist.
    """
    proof_dir = Path(proof_dir)
    if not proof_dir.exists():
        return ProofSentinel(status="absent")
    prefix = f"PROOF-{program_id}-"
    artifacts = [
        ProofArtifact(
            program_id=program_id,
            filename=p.name,
            content=p.read_text(encoding="utf-8"),
        )
        for p in sorted(proof_dir.iterdir())
        if p.name.startswith(prefix) and p.suffix == ".md"
    ]
    if not artifacts:
        return ProofSentinel(status="absent")
    return artifacts


def collect_ghost_reruns(session: Session) -> list[GhostRefireSentinel]:
    """Return all runs whose program_id IS NULL (orphaned / ghost reruns)."""
    rows = session.exec(
        select(Run).where(Run.program_id.is_(None))  # type: ignore[union-attr]
    ).all()
    return [
        GhostRefireSentinel(
            run_id=r.run_id,
            user_id=r.user_id,
            need=r.need,
            status=r.status.value,
        )
        for r in rows
    ]


@dataclass
class HeldProgramRow:
    program_id: str
    reason: str
    held_at: float
    age_seconds: float


def held_program_staleness(
    session: Session,
    *,
    now: Callable[[], float] = time.time,
) -> list[HeldProgramRow]:
    """One entry per currently-HELD program (ProgramHold.held == True), carrying the
    hold's verbatim reason and its age (now - held_at). A released / never-held
    program (held=False or no row) never appears — the WHERE filters it out. ``now=``
    is the injectable clock seam; no bare real-clock read, so age is
    deterministic under test. Ordered by program_id."""
    ref = now()
    rows = session.exec(
        select(ProgramHold).where(ProgramHold.held == True)
    ).all()
    return [
        HeldProgramRow(
            program_id=r.program_id,
            reason=r.reason,
            held_at=r.held_at,
            age_seconds=ref - r.held_at,
        )
        for r in sorted(rows, key=lambda r: r.program_id)
    ]
