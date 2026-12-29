"""Shared hot-repair path for typed model responses (typed-response-hot-repair-helper).

One definition of 'correct shape' for BOTH load-time briefs and mid-run typed model
responses: validate a raw response against its expected pydantic shape, run the existing
brief-shape normalizer (loom/plan/brief_shape.py) — never a re-implemented shape rule —
emit exactly one brief_shape_normalized event per APPLIED repair, re-validate, and fail
LOUD with a typed reason when the response cannot be deterministically repaired.

Reusable substrate: the sibling plan wire-typed-response-hot-repair-seams invokes this at
the planner / reviewer / battery-author response seams. PURE except for the injected
ledger= emit seam (no filesystem, no config).
"""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ValidationError

from loom.core.events import event_brief_shape_normalized
from loom.plan.brief_shape import BriefShapeRefusal, normalize_brief
from loom.plan.contracts import ProgramBrief


class ResponseRepairError(ValueError):
    """Fail-loud typed reason: a raw typed model response could not be validated or
    deterministically repaired to its expected shape (never silently accepted)."""

    def __init__(self, *, expected: str, reason: str) -> None:
        self.expected = expected
        self.reason = reason
        super().__init__(f"{expected}: {reason}")


def repair_typed_response[M: BaseModel](
    raw: Any,
    expected: type[M],
    *,
    ledger: Any,
    run_id: str,
    plan_slug: str | None = None,
) -> M:
    """Validate `raw` against `expected`, run the brief-shape normalizer on any
    ProgramBrief-shaped response, emit one event_brief_shape_normalized per applied
    repair through `ledger`, re-validate, and return the normalized instance. Raise
    ResponseRepairError (typed, loud) when `raw` cannot validate or the normalized
    object cannot re-validate — never a silent accept."""
    try:
        obj: M = (
            expected.model_validate_json(raw)
            if isinstance(raw, str)
            else expected.model_validate(raw)
        )
    except ValidationError as exc:
        raise ResponseRepairError(expected=expected.__name__, reason=str(exc)) from exc

    # brief_shape defines shape rules for ProgramBrief only; any other typed response
    # has no registered normalizer and passes through validated (no event, no error).
    if not isinstance(obj, ProgramBrief):
        return obj

    try:
        normalized, applied = normalize_brief(obj)
    except BriefShapeRefusal as exc:
        raise ResponseRepairError(expected=expected.__name__, reason=str(exc)) from exc
    if not applied:
        return obj
    for norm in applied:
        ledger.append(
            kind=event_brief_shape_normalized,
            run_id=run_id,
            plan_slug=plan_slug,
            detail={"field": norm.field, "before": norm.before, "after": norm.after},
        )
    try:
        return expected.model_validate(normalized.model_dump())
    except ValidationError as exc:
        raise ResponseRepairError(
            expected=expected.__name__,
            reason=f"normalized response failed re-validation: {exc}",
        ) from exc
