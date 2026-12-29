"""Hermetic unit tests for the library-answer carry in loom/plan/brief_shape.py.

Covers: config_answers.library_deliverable carried onto the top-level
ProgramBrief.library_deliverable (bool and exact string spellings, idempotent), agreement
no-op, typed refusals (library_answer_disagrees, library_answer_unrecognized), the
neither-place byte-identical no-op, and the run-path refusal/carry wiring in main().

SIMULATION: brief-shape-normalizer plan.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import patch

import pytest

from loom.core.events import event_brief_shape_normalized, event_brief_shape_refused
from loom.plan.brief_shape import (
    BriefShapeRefusal,
    BriefShapeRefusalReason,
    ShapeNormalization,
    normalize_brief,
)
from loom.plan.contracts import ProgramBrief, run_brief_of

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _pin_require_brief_checkout_off(monkeypatch):
    """REQUIRE_BRIEF_CHECKOUT defaults on (2026-11-16 rule); these briefs carry no target
    checkout, so the switch is pinned off per test to keep the checkout-less path."""
    from loom.config import reset_config
    monkeypatch.setenv("REQUIRE_BRIEF_CHECKOUT", "false")
    reset_config()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _load(payload: dict[str, Any]) -> ProgramBrief:
    """Load via model_validate_json so model_fields_set mirrors the brief-file load path."""
    return ProgramBrief.model_validate_json(json.dumps(payload))


def _answer_only(answer: Any) -> ProgramBrief:
    return _load({"goal": "g", "config_answers": {"program": "p", "library_deliverable": answer}})


class _FakeLedger:
    """List-backed ledger stub: captures .append() calls without touching the filesystem."""

    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = []

    def append(self, *, kind: str, run_id: str, plan_slug: str | None = None,
               detail: dict[str, Any] | None = None) -> dict[str, Any]:
        record = {"kind": kind, "run_id": run_id, "plan_slug": plan_slug, "detail": detail or {}}
        self.records.append(record)
        return record


# ---------------------------------------------------------------------------
# normalize_brief: library-answer carry
# ---------------------------------------------------------------------------

def test_answer_only_carried_once():
    """An answer-only brief carries True onto the top level with one normalization,
    leaves config_answers as authored, and a second pass is a no-op.
    SIMULATION brief-shape-normalizer."""
    brief = _answer_only(True)
    answers_before = dict(brief.config_answers)

    out, applied = normalize_brief(brief)

    assert out.library_deliverable is True
    assert run_brief_of(out).library_deliverable is True
    assert applied == [ShapeNormalization(field="library_deliverable", before="false", after="true")]
    assert out.config_answers == answers_before

    again, applied_again = normalize_brief(out)
    assert applied_again == []
    assert again is out


@pytest.mark.parametrize("answer", ["yes", " True "])
def test_string_answer_exact_set(answer):
    """Exact string spellings 'yes' / ' True ' carry True; 'no' with an absent top level
    matches the default, so nothing is applied and the same object is returned.
    SIMULATION brief-shape-normalizer."""
    out, applied = normalize_brief(_answer_only(answer))
    assert out.library_deliverable is True
    assert len(applied) == 1

    brief_no = _answer_only("no")
    out_no, applied_no = normalize_brief(brief_no)
    assert applied_no == []
    assert out_no is brief_no


def test_agree_matches_top_level_only():
    """Top-level True + answer True agree: no raise, nothing applied, input returned, and
    the RunBrief equals the top-level-only brief's. SIMULATION brief-shape-normalizer."""
    brief = _load({"goal": "g", "library_deliverable": True,
                   "config_answers": {"program": "p", "library_deliverable": True}})

    out, applied = normalize_brief(brief)

    assert applied == []
    assert out is brief
    top_only = _load({"goal": "g", "library_deliverable": True, "config_answers": {"program": "p"}})
    assert run_brief_of(out) == run_brief_of(top_only)


def test_disagree_refuses_typed():
    """Explicit top-level False + answer True refuses with LIBRARY_ANSWER_DISAGREES
    (explicit False is never treated as absent). SIMULATION brief-shape-normalizer."""
    brief = _load({"goal": "g", "library_deliverable": False,
                   "config_answers": {"program": "p", "library_deliverable": True}})

    with pytest.raises(BriefShapeRefusal) as excinfo:
        normalize_brief(brief)

    assert excinfo.value.reason is BriefShapeRefusalReason.LIBRARY_ANSWER_DISAGREES


@pytest.mark.parametrize("answer", ["maybe", 1])
def test_unrecognized_answer_refuses_typed(answer):
    """An answer outside the exact accepted set ('maybe', int 1) refuses with
    LIBRARY_ANSWER_UNRECOGNIZED, never silently ignored. SIMULATION brief-shape-normalizer."""
    with pytest.raises(BriefShapeRefusal) as excinfo:
        normalize_brief(_answer_only(answer))

    assert excinfo.value.reason is BriefShapeRefusalReason.LIBRARY_ANSWER_UNRECOGNIZED


def test_neither_place_byte_identical():
    """No answer key: the original object is returned untouched and byte-identical.
    SIMULATION brief-shape-normalizer."""
    brief = _load({"goal": "g", "config_answers": {"program": "p"}})
    snapshot = brief.model_dump_json()

    out, applied = normalize_brief(brief)

    assert out is brief
    assert applied == []
    assert out.model_dump_json() == snapshot


# ---------------------------------------------------------------------------
# __main__ wiring: refusal before planning, carry + event emission
# ---------------------------------------------------------------------------

def test_main_refuses_disagreement_before_planning(tmp_path):
    """A disagreeing brief makes main() return 1 before battery authoring, recording exactly
    one brief_shape_refused event (reason library_answer_disagrees) and no
    brief_shape_normalized event. SIMULATION brief-shape-normalizer."""
    brief_path = tmp_path / "brief.json"
    # A use case so the spy WOULD be reached if the refusal did not stop main() first.
    brief_path.write_text(json.dumps({
        "goal": "g", "library_deliverable": False,
        "config_answers": {"program": "p", "library_deliverable": True},
        "use_cases": [{"id": "uc-cli-twin", "actor": "developer", "scenario": "dev runs CLI",
                       "expected_outcome": "success"}],
    }))

    calls: list[ProgramBrief] = []

    def _spy_battery_authoring(brief_arg: ProgramBrief, transport: Any, **kwargs: Any) -> list:
        calls.append(brief_arg)
        return []

    fake_ledger = _FakeLedger()

    from loom.plan import __main__ as plan_main

    with patch.object(plan_main, "run_battery_authoring", _spy_battery_authoring):
        result = plan_main.main(
            ["run", "--brief", str(brief_path)],
            transport=lambda _prompt: "not json",
            ledger=fake_ledger,
        )

    assert result == 1
    assert calls == []
    refused = [r for r in fake_ledger.records if r["kind"] == event_brief_shape_refused]
    assert len(refused) == 1
    assert refused[0]["detail"]["reason"] == "library_answer_disagrees"
    assert [r for r in fake_ledger.records if r["kind"] == event_brief_shape_normalized] == []


@pytest.mark.usefixtures("plane_board")
def test_main_carries_and_emits_one_event(tmp_path):
    """An answer-only brief reaches battery authoring with library_deliverable True and
    main() records exactly one brief_shape_normalized event for that field.
    SIMULATION brief-shape-normalizer."""
    brief_path = tmp_path / "brief.json"
    # A canonical use case so main() reaches battery authoring (gated on brief.use_cases);
    # its 'uc-' id is already canonical, so the only normalization is the library carry.
    brief_path.write_text(json.dumps({
        "goal": "g", "config_answers": {"program": "test-prog", "library_deliverable": True},
        "use_cases": [{"id": "uc-cli-twin", "actor": "developer", "scenario": "dev runs CLI",
                       "expected_outcome": "success"}],
    }))

    captured_briefs: list[ProgramBrief] = []

    def _spy_battery_authoring(brief_arg: ProgramBrief, transport: Any, **kwargs: Any) -> list:
        captured_briefs.append(brief_arg)
        return []

    fake_ledger = _FakeLedger()

    from loom.plan import __main__ as plan_main

    with patch.object(plan_main, "run_battery_authoring", _spy_battery_authoring):
        result = plan_main.main(
            ["run", "--brief", str(brief_path)],
            transport=lambda _prompt: "not json",
            ledger=fake_ledger,
        )

    assert len(captured_briefs) == 1
    assert captured_briefs[0].library_deliverable is True
    shape_events = [r for r in fake_ledger.records if r["kind"] == event_brief_shape_normalized]
    assert len(shape_events) == 1
    assert shape_events[0]["detail"]["field"] == "library_deliverable"
    assert isinstance(result, int)
