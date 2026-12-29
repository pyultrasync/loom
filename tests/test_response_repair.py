"""Hermetic unit tests for loom/plan/response_repair.py (typed-response-hot-repair-helper).

Covers: successful repair + re-validation of a malformed ProgramBrief response with one
event emitted per applied normalization; canonical/non-brief passthrough (no event); JSON
string input; typed fail-loud on an unrepairable raw response.

SIMULATION: typed-response-hot-repair-helper plan.
"""
from __future__ import annotations

from typing import Any

import pytest

from loom.core.events import event_brief_shape_normalized
from loom.plan.contracts import PlanReviewVerdict, ProgramBrief, UseCase
from loom.plan.response_repair import ResponseRepairError, repair_typed_response

pytestmark = pytest.mark.unit


class _FakeLedger:
    """List-backed ledger stub mirroring EventLedger.append (test_brief_shape idiom)."""

    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = []

    def append(self, *, kind: str, run_id: str, plan_slug: str | None = None,
               detail: dict[str, Any] | None = None) -> dict[str, Any]:
        record = {"kind": kind, "run_id": run_id, "plan_slug": plan_slug, "detail": detail or {}}
        self.records.append(record)
        return record


def _uc(id_: str) -> dict[str, Any]:
    return {"id": id_, "actor": "dev", "scenario": "runs CLI", "expected_outcome": "ok"}


def test_repairs_malformed_brief_and_emits_event():
    """A 'sc-' id is repaired to 'uc-', the result re-validates, and exactly one
    brief_shape_normalized event fires. SIMULATION typed-response-hot-repair-helper."""
    ledger = _FakeLedger()
    raw = {"goal": "Ship", "use_cases": [_uc("sc-cli-twin")]}
    result = repair_typed_response(raw, ProgramBrief, ledger=ledger, run_id="r1", plan_slug="p1")
    assert isinstance(result, ProgramBrief)
    assert result.use_cases[0].id == "uc-cli-twin"
    events = [r for r in ledger.records if r["kind"] == event_brief_shape_normalized]
    assert len(events) == 1
    assert events[0]["detail"] == {
        "field": "use_cases[0].id", "before": "sc-cli-twin", "after": "uc-cli-twin"}


def test_canonical_brief_passthrough_no_event():
    """An already-canonical brief emits no event. SIMULATION typed-response-hot-repair-helper."""
    ledger = _FakeLedger()
    raw = {"goal": "Ship", "use_cases": [_uc("uc-cli-twin")]}
    result = repair_typed_response(raw, ProgramBrief, ledger=ledger, run_id="r1")
    assert result.use_cases[0].id == "uc-cli-twin"
    assert ledger.records == []


def test_json_string_input_supported():
    """A JSON string response is validated + repaired. SIMULATION typed-response-hot-repair-helper."""
    ledger = _FakeLedger()
    raw = ProgramBrief(goal="Ship", use_cases=[UseCase(**_uc("sc-x"))]).model_dump_json()
    result = repair_typed_response(raw, ProgramBrief, ledger=ledger, run_id="r1")
    assert result.use_cases[0].id == "uc-x"
    assert len(ledger.records) == 1


def test_non_brief_response_passthrough_no_event():
    """A valid non-ProgramBrief typed response passes through with no event and no error.
    SIMULATION typed-response-hot-repair-helper."""
    ledger = _FakeLedger()
    raw = {"approved": True, "findings": []}
    result = repair_typed_response(raw, PlanReviewVerdict, ledger=ledger, run_id="r1")
    assert isinstance(result, PlanReviewVerdict)
    assert result.approved is True
    assert ledger.records == []


def test_unrepairable_raises_typed_reason():
    """A raw response missing a required field cannot be repaired → typed ResponseRepairError,
    no silent accept, no event. SIMULATION typed-response-hot-repair-helper."""
    ledger = _FakeLedger()
    raw = {"use_cases": [_uc("sc-x")]}  # missing required 'goal'
    with pytest.raises(ResponseRepairError) as ei:
        repair_typed_response(raw, ProgramBrief, ledger=ledger, run_id="r1")
    assert ei.value.expected == "ProgramBrief"
    assert ledger.records == []
