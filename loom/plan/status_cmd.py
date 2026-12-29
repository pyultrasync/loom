"""loom.plan status — read-only CLI view of a program's node/run/verdict/battery/proof.

Imports from loom.programs.read_model are constrained to READ_MODEL_ALLOWLIST
(asserted in tests/test_plan_status.py::test_read_model_imports_are_allowlisted).
Sentinel detection uses duck-typing (list vs dataclass) — no sentinel type imports needed.
This module is strictly read-only: no ORM mutations are present.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlmodel import Session, col, select

from loom.config import config
from loom.plan.edges import list_halts, list_program_sources
from loom.programs.program_evidence import declared_battery_name, read_program_evidence
from loom.programs.read_model import (
    get_plane_issue,
    get_program_nodes,
)
from loom.storage import BATTERY_AUTHOR_ROLE, PROGRAM_PLANNER_ROLE, QuotaLedger, Run

_NOT_AVAILABLE = "not-available"
_PLANNING_ROLES = (PROGRAM_PLANNER_ROLE, BATTERY_AUTHOR_ROLE)


@dataclass(frozen=True)
class ProgramTokensPerPR:
    """Program output tokens per shipped PR (node runs + planning) for one program (read-only)."""

    output_tokens: int
    shipped_prs: int
    per_pr: int | None  # None == zero shipped deliveries -> not available
    planning_output_tokens: int = 0  # program_planner + program_battery_author rows; 0 == today's line
    planning_shared_by: int = 0  # >1 == brief program name shared by N sources; planning excluded


def _planning_spend(engine: Any, program_id: str) -> tuple[int, int]:
    """(planning output tokens, sources sharing the brief program name) for a persisted
    program. Rows: quota_ledger.run_id == the stored brief's config_answers['program']
    AND role in _PLANNING_ROLES. No stored brief / no name -> (0, 0). A name carried by
    more than one ProgramSource cannot be attributed (rows are keyed by name only), so
    planning is excluded and the share count is returned for the labeled line."""
    name, _reason = declared_battery_name(engine, program_id)
    if not name:
        return 0, 0
    with Session(engine) as session:
        source_ids = [s.program_id for s in list_program_sources(session)]
    shared = sum(1 for pid in source_ids if declared_battery_name(engine, pid)[0] == name)
    if shared > 1:
        return 0, shared
    with Session(engine) as session:
        rows = session.exec(
            select(QuotaLedger).where(QuotaLedger.run_id == name,
                                      col(QuotaLedger.role).in_(_PLANNING_ROLES))).all()
    return sum(r.output_tokens for r in rows), 0


def tokens_per_shipped_pr(
    session: Session, program_id: str, *, planning_output_tokens: int = 0,
    planning_shared_by: int = 0,
) -> ProgramTokensPerPR:
    """Sum quota_ledger.output_tokens over the program's node runs (Run.program_id ==
    program_id) and floor-divide by the count of DISTINCT non-empty Run.delivery_ref.
    delivery_ref is written only after merge_pr succeeds (graph._wave_ship), so a
    non-empty value means a merged PR. planning_output_tokens (resolved by _planning_spend) is added to the numerator; 0 == node runs only. Zero shipped -> per_pr None. Shipped with no ledger rows -> per_pr 0
    (the recorded spend really is 0). Read-only: no add, commit, or delete."""
    runs = session.exec(select(Run).where(Run.program_id == program_id)).all()
    run_ids = [r.run_id for r in runs]
    shipped = len({r.delivery_ref for r in runs if r.delivery_ref != ""})
    output = 0
    if run_ids:
        rows = session.exec(
            select(QuotaLedger).where(col(QuotaLedger.run_id).in_(run_ids))).all()
        output = sum(r.output_tokens for r in rows)
    per_pr = (output + planning_output_tokens) // shipped if shipped > 0 else None
    return ProgramTokensPerPR(
        output_tokens=output, shipped_prs=shipped, per_pr=per_pr,
        planning_output_tokens=planning_output_tokens,
        planning_shared_by=planning_shared_by,
    )


def _tokens_line(t: ProgramTokensPerPR) -> str:
    per = _NOT_AVAILABLE if t.per_pr is None else str(t.per_pr)
    head = f"tokens_per_shipped_pr={per} node_run_output_tokens={t.output_tokens}"
    if t.planning_shared_by > 1:
        return (f"{head} shipped_prs={t.shipped_prs} (planning spend not included:"
                f" program name shared by {t.planning_shared_by} programs)")
    if t.planning_output_tokens == 0:
        return f"{head} shipped_prs={t.shipped_prs} (planning spend not included)"
    return (f"{head} planning_output_tokens={t.planning_output_tokens}"
            f" shipped_prs={t.shipped_prs}")


def render_status(
    program_id: str,
    *,
    engine: Any,
    plane_client: Any | None = None,
    battery_root: Path | None = None,
    proof_dir: Path | None = None,
) -> str:
    """Return the plain-text status picture for a program.

    One line per node: node / run / verdict / battery / proof.
    Missing sources are replaced with labeled sentinels:
      'unavailable' — Plane unreachable
      'missing(<reason>)' — no battery result for the brief-declared battery
                            under battery_root (default: the runner's battery/ root)
      'absent'      — no PROOF-<program_id>-*.md under proof_dir
                      (default: the watchdog's <state>/integration)
    Zero nodes prints a labeled empty notice. All degenerate states return
    normally with sentinel text; callers always exit 0.
    """
    _durable_halt = config().program_durable_halt
    planning, shared = _planning_spend(engine, program_id)
    with Session(engine) as session:
        nodes = get_program_nodes(session, program_id)
        halts = ([h for h in list_halts(session, program_id) if h.halted]
                 if _durable_halt else [])
        tokens_line = _tokens_line(tokens_per_shipped_pr(
            session, program_id, planning_output_tokens=planning, planning_shared_by=shared))

    # program-durable-halt: a halted program is visibly halted on the status
    # surface (the operator's un-halt is `python -m loom.plan resume`). Gated on the
    # knob: with the knob off no halt is ENFORCED, so reporting one (from rows an
    # earlier knob-on window wrote) would make the surface contradict the behavior.
    halt_lines = [
        f"HALTED issue={h.halt_issue} reason={h.reason} since={h.halted_at:.0f}"
        for h in halts
    ]
    if not nodes:
        return "\n".join([*halt_lines, f"program {program_id}: no nodes", tokens_line])

    evidence = read_program_evidence(
        engine, program_id, battery_root=battery_root, proof_dir=proof_dir)
    battery_summary = evidence.battery_summary  # 'G/T' or 'missing(<reason>)'
    proof_summary = evidence.proof_summary  # filename, 'absent' or 'unreadable'

    lines: list[str] = list(halt_lines)
    for node in nodes:
        if plane_client is not None:
            plane_verdict = get_plane_issue(plane_client, program_id, node.issue_id)
            # PlaneSentinel has only .status; real issue objects have additional fields.
            if type(plane_verdict).__name__ == "PlaneSentinel":
                verdict_str = plane_verdict.status  # 'unavailable'
            else:
                verdict_str = getattr(plane_verdict, "state", str(plane_verdict))
        else:
            verdict_str = "unavailable"

        lines.append(
            f"node={node.issue_id} run={node.status} verdict={verdict_str}"
            f" battery={battery_summary} proof={proof_summary}"
        )

    lines.append(tokens_line)
    return "\n".join(lines)


def run_status(
    program_id: str,
    *,
    engine: Any,
    plane_client: Any | None = None,
    battery_root: Path | None = None,
    proof_dir: Path | None = None,
) -> int:
    """Print the status picture and return exit code (always 0)."""
    output = render_status(
        program_id,
        engine=engine,
        plane_client=plane_client,
        battery_root=battery_root,
        proof_dir=proof_dir,
    )
    print(output)
    return 0
