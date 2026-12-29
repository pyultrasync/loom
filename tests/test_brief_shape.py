"""Hermetic unit tests for loom/plan/brief_shape.py and its __main__ wiring.

Covers: normalize_scenario_id (idempotent uc-, sc-→uc- replace, bare-id / other-id
passthrough regression lock vs PR #371), normalize_brief (field/before/after, noop
identity, multi-use-case partial correction), and the run-path event emission in main().

SIMULATION: brief-shape-normalizer plan.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest

from loom.core.events import event_brief_shape_normalized
from loom.plan.brief_shape import ShapeNormalization, normalize_brief, normalize_scenario_id
from loom.plan.contracts import ProgramBrief, UseCase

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

def _uc(id_: str) -> UseCase:
    return UseCase(id=id_, actor="developer", scenario="dev runs CLI", expected_outcome="success")


def _brief(*ids: str) -> ProgramBrief:
    return ProgramBrief(goal="Ship the widget", use_cases=[_uc(id_) for id_ in ids])


# ---------------------------------------------------------------------------
# normalize_scenario_id
# ---------------------------------------------------------------------------

def test_normalize_scenario_id_canonical_passthrough():
    """Idempotent: a 'uc-' prefix is returned unchanged. SIMULATION brief-shape-normalizer."""
    assert normalize_scenario_id("uc-cli-twin") == "uc-cli-twin"


def test_normalize_scenario_id_wrong_sc_prefix_replaced():
    """'sc-' prefix is REPLACED by 'uc-'. SIMULATION brief-shape-normalizer."""
    assert normalize_scenario_id("sc-cli-twin") == "uc-cli-twin"


def test_normalize_scenario_id_bare_id_passthrough_regression_lock():
    """Bare id (no known-wrong prefix) is returned UNCHANGED — regression lock vs PR #371
    which incorrectly prepended 'uc-' and produced 'uc-uc1'. SIMULATION brief-shape-normalizer."""
    assert normalize_scenario_id("uc1") == "uc1"


def test_normalize_scenario_id_unknown_prefix_passthrough():
    """Id with no known-wrong prefix is returned unchanged. SIMULATION brief-shape-normalizer."""
    assert normalize_scenario_id("my-usecase") == "my-usecase"


# ---------------------------------------------------------------------------
# normalize_brief
# ---------------------------------------------------------------------------

def test_normalize_brief_noop_returns_original_object_and_empty_list():
    """Idempotent: all canonical ids → returns the ORIGINAL brief object (identity) and
    empty normalizations list. SIMULATION brief-shape-normalizer."""
    original = _brief("uc-cli-twin", "uc-completion-proof")
    result_brief, norms = normalize_brief(original)
    assert result_brief is original
    assert norms == []


def test_normalize_brief_one_wrong_prefix_produces_normalization():
    """One 'sc-' id produces one ShapeNormalization with correct field/before/after, and
    the returned brief's use_case id is corrected. SIMULATION brief-shape-normalizer."""
    original = _brief("sc-cli-twin")
    result_brief, norms = normalize_brief(original)
    assert len(norms) == 1
    norm = norms[0]
    assert isinstance(norm, ShapeNormalization)
    assert norm.field == "use_cases[0].id"
    assert norm.before == "sc-cli-twin"
    assert norm.after == "uc-cli-twin"
    assert result_brief.use_cases[0].id == "uc-cli-twin"


def test_normalize_brief_multiple_use_cases_only_wrong_corrected():
    """Multi-use-case brief: only the 'sc-' use case is corrected; canonical and bare ids
    are untouched. SIMULATION brief-shape-normalizer."""
    original = _brief("uc-completion-proof", "sc-cli-twin", "uc1")
    result_brief, norms = normalize_brief(original)
    assert len(norms) == 1
    assert norms[0].field == "use_cases[1].id"
    assert norms[0].before == "sc-cli-twin"
    assert norms[0].after == "uc-cli-twin"
    assert result_brief.use_cases[0].id == "uc-completion-proof"
    assert result_brief.use_cases[1].id == "uc-cli-twin"
    assert result_brief.use_cases[2].id == "uc1"


# ---------------------------------------------------------------------------
# __main__ wiring: normalization before battery-authoring + event emission
# ---------------------------------------------------------------------------

class _FakeLedger:
    """List-backed ledger stub: captures .append() calls without touching the filesystem."""

    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = []

    def append(self, *, kind: str, run_id: str, plan_slug: str | None = None,
               detail: dict[str, Any] | None = None) -> dict[str, Any]:
        record = {"kind": kind, "run_id": run_id, "plan_slug": plan_slug, "detail": detail or {}}
        self.records.append(record)
        return record


@pytest.mark.usefixtures("plane_board")
def test_main_normalizes_before_authoring_and_emits_event(tmp_path, monkeypatch):
    """brief LOAD normalizes 'sc-cli-twin' → 'uc-cli-twin' BEFORE run_battery_authoring,
    emits exactly one brief_shape_normalized event with field/before/after, and main()
    returns an int. SIMULATION brief-shape-normalizer."""
    brief = ProgramBrief(
        goal="Ship the widget",
        config_answers={"program": "test-prog"},
        use_cases=[_uc("sc-cli-twin")],
    )
    brief_path = tmp_path / "brief.json"
    brief_path.write_text(brief.model_dump_json())

    captured_briefs: list[ProgramBrief] = []

    def _spy_battery_authoring(brief_arg: ProgramBrief, transport: Any, **kwargs: Any) -> list:
        captured_briefs.append(brief_arg)
        return []

    fake_ledger = _FakeLedger()

    # Transport returns unparseable text → run_planning returns PlanEscalation → main()
    # returns 1 (an int), without needing DB/Plane.
    fake_transport = lambda prompt: "not json"

    from loom.plan import __main__ as plan_main

    with patch.object(plan_main, "run_battery_authoring", _spy_battery_authoring):
        result = plan_main.main(
            ["run", "--brief", str(brief_path)],
            transport=fake_transport,
            ledger=fake_ledger,
        )

    # (a) spy received a brief with the corrected use_case id
    assert len(captured_briefs) == 1
    assert captured_briefs[0].use_cases[0].id == "uc-cli-twin"

    # (b) exactly one brief_shape_normalized event with field/before/after
    shape_events = [r for r in fake_ledger.records if r["kind"] == event_brief_shape_normalized]
    assert len(shape_events) == 1
    detail = shape_events[0]["detail"]
    assert detail["field"] == "use_cases[0].id"
    assert detail["before"] == "sc-cli-twin"
    assert detail["after"] == "uc-cli-twin"

    # (c) main() returns an int without raising
    assert isinstance(result, int)
