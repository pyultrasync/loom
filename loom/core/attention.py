"""loom attention aggregation — the ONE canonical view of runs needing operator
attention. Pure and IO-free: it takes plain run rows plus
optional pause_state / pending_gate lookups and returns a typed, deterministically
ordered list of AttentionItem. Both the dashboard (loom/ui/render.py
render_needs_me) and any future notifier read THIS function, so the two surfaces
cannot drift.

No file / network / subprocess / DB access — operates only on its inputs.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass
from typing import Any

from loom.storage import RunStatus


class AttentionReason(str, enum.Enum):
    """Why a run needs the operator. Values match the RunStatus enum strings for
    the three paused/gated states plus the terminal ``failed`` state."""

    awaiting_approval = "awaiting_approval"
    resource_paused = "resource_paused"
    quota_paused = "quota_paused"
    failed = "failed"


# Which run statuses map to an attention reason, and the surface order (lower =
# higher actionability). awaiting_approval leads (the approval gate is the
# highest-value action); paused runs next (resource before quota — a pinned
# deterministic sub-order since B36 specifies none); failed is terminal and
# surfaces last. Statuses absent here are never operator-attention items.
_REASON_FOR_STATUS: dict[RunStatus, AttentionReason] = {
    RunStatus.awaiting_approval: AttentionReason.awaiting_approval,
    RunStatus.resource_paused: AttentionReason.resource_paused,
    RunStatus.quota_paused: AttentionReason.quota_paused,
    RunStatus.failed: AttentionReason.failed,
}

_REASON_ORDER: dict[AttentionReason, int] = {
    AttentionReason.awaiting_approval: 0,
    AttentionReason.resource_paused: 1,
    AttentionReason.quota_paused: 2,
    AttentionReason.failed: 3,
}


@dataclass(frozen=True)
class AttentionItem:
    """One run needing operator attention: its id, the typed reason, and a
    human-readable detail string (never None)."""

    run_id: str
    reason: AttentionReason
    detail: str


HELD_PROGRAM_NOTICE_KEY = "held_program_notice"  # pending_gate key the reconciler stamps


def _detail_for(row: dict[str, Any], reason: AttentionReason,
                pause_states: dict[str, dict], pending_gates: dict[str, dict]) -> str:
    """Best available detail for a row: the pending-gate detail for an approval,
    the pause reason for a paused/failed run, else the row's own ``need`` text.
    A paused run whose pending_gate carries the reconciler's held-program notice is
    prefixed with the hold (program id + reason). Always a string (empty when
    nothing is known)."""
    run_id = row["run_id"]
    if reason is AttentionReason.awaiting_approval:
        gate = pending_gates.get(run_id) or {}
        detail = gate.get("detail") or gate.get("reason")
    else:
        state = pause_states.get(run_id) or {}
        detail = state.get("reason") or state.get("detail")
    base = str(detail or row.get("need") or "")
    if reason in (AttentionReason.resource_paused, AttentionReason.quota_paused):
        notice = (pending_gates.get(run_id) or {}).get(HELD_PROGRAM_NOTICE_KEY)
        if isinstance(notice, dict):
            held = (f"program {notice.get('program_id')} on hold: "
                    f"{notice.get('hold_reason')}")
            return f"{held} — {base}" if base else held
    return base


def aggregate_attention(runs, *, pause_states=None, pending_gates=None) -> list[AttentionItem]:
    """The canonical attention view: given run rows (each a mapping with
    ``run_id`` and ``status``; ``status`` may be a RunStatus or its string value)
    plus optional ``pause_states`` / ``pending_gates`` lookups keyed by run_id,
    return the operator-attention items ordered by actionability with
    awaiting_approval first. Non-attention statuses are dropped. Pure / IO-free."""
    pause_states = pause_states or {}
    pending_gates = pending_gates or {}
    items: list[AttentionItem] = []
    for row in runs:
        reason = _REASON_FOR_STATUS.get(RunStatus(row["status"]))
        if reason is None:
            continue
        items.append(AttentionItem(
            run_id=row["run_id"],
            reason=reason,
            detail=_detail_for(row, reason, pause_states, pending_gates),
        ))
    items.sort(key=lambda it: _REASON_ORDER[it.reason])
    return items


from collections.abc import Callable
from dataclasses import field


@dataclass(frozen=True)
class EscalationRecord:
    """Typed record of a single operator escalation."""

    run_id: str
    plan_slug: str
    evidence: str
    escalated_at: str  # ISO-8601 timestamp


@dataclass
class AttentionLedger:
    """Durable ledger of escalations; persists across restarts via injected store."""

    _records: list[EscalationRecord] = field(default_factory=list)
    _emitted_run_ids: set[str] = field(default_factory=set)
    _persist: Callable[[list[EscalationRecord]], None] | None = None
    _load: Callable[[], list[EscalationRecord]] | None = None

    def __post_init__(self) -> None:
        if self._load is not None:
            loaded = self._load()
            if loaded:
                self._records = list(loaded)
                self._emitted_run_ids = {r.run_id for r in loaded}

    def escalate(self, run_id: str, plan_slug: str, evidence: str, now: str) -> bool:
        """Emit an escalation for run_id unless already emitted. Returns True if emitted."""
        if run_id in self._emitted_run_ids:
            return False
        record = EscalationRecord(
            run_id=run_id,
            plan_slug=plan_slug,
            evidence=evidence,
            escalated_at=now,
        )
        self._records.append(record)
        self._emitted_run_ids.add(run_id)
        if self._persist is not None:
            self._persist(self._records)
        return True

    def has_escalated(self, run_id: str) -> bool:
        return run_id in self._emitted_run_ids

    @property
    def records(self) -> list[EscalationRecord]:
        return list(self._records)
