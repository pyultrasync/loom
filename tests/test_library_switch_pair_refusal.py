"""Hermetic unit tests for the library-switch-pair half-on check at the `loom.plan run` entry.

Covers: the LIBRARY_SWITCH_PAIR_REFUSAL knob default and env override; knob ON refuses a
declared library brief with exactly one of WIRING_LIBRARY_TEST_CREDIT /
BATTERY_LIBRARY_TEST_BINDING on before any model call; knob OFF observes the half-on state once
and planning proceeds; matched pairs and undeclared briefs are byte-identical across every
switch combination.

SIMULATION: library-switch-pair-mismatch-refusal (B48 no-silent-seams)
"""

from __future__ import annotations

import itertools
import json
from typing import Any
from unittest.mock import patch

import pytest

from loom.config import config, reset_config
from loom.core.events import (
    event_library_switch_pair_half_on_observed,
    event_library_switch_pair_refused,
)
from loom.plan import __main__ as plan_main
from loom.plan.__main__ import LIBRARY_SWITCH_PAIR_HALF_ON, main
from loom.plan.pipeline import PlanEscalation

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

class _FakeLedger:
    """List-backed ledger stub: captures .append() calls without touching the filesystem."""

    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = []

    def append(self, *, kind: str, run_id: str, plan_slug: str | None = None,
               detail: dict[str, Any] | None = None) -> dict[str, Any]:
        record = {"kind": kind, "run_id": run_id, "plan_slug": plan_slug, "detail": detail or {}}
        self.records.append(record)
        return record


def _flag(value: bool) -> str:
    return "true" if value else "false"


def _switches(monkeypatch, *, gate: bool, author: bool, refuse: bool) -> None:
    monkeypatch.setenv("WIRING_LIBRARY_TEST_CREDIT", _flag(gate))
    monkeypatch.setenv("BATTERY_LIBRARY_TEST_BINDING", _flag(author))
    monkeypatch.setenv("LIBRARY_SWITCH_PAIR_REFUSAL", _flag(refuse))
    reset_config()


def _drive(tmp_path, *, declared: bool) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "goal": "g",
        "config_answers": {"program": "lib-pair"},
        "use_cases": [{"id": "uc-lib", "actor": "developer", "scenario": "s",
                       "expected_outcome": "o"}],
    }
    if declared:
        payload["library_deliverable"] = True
    brief_path = tmp_path / "brief.json"
    brief_path.write_text(json.dumps(payload))

    transport_calls: list[str] = []
    battery: list[str] = []
    planning: list[str] = []

    def _spy_battery(brief_arg: Any, _transport: Any, **_kwargs: Any) -> list:
        battery.append(brief_arg.model_dump_json())
        return []

    def _spy_planning(brief_arg: Any, _transport: Any, **_kwargs: Any) -> PlanEscalation:
        planning.append(brief_arg.model_dump_json())
        return PlanEscalation(reason="planner_unparseable")

    fake = _FakeLedger()
    with patch.object(plan_main, "run_battery_authoring", _spy_battery), \
            patch.object(plan_main, "run_planning", _spy_planning), \
            patch.object(plan_main, "resume_skip_battery", lambda _s, **_k: False), \
            patch.object(plan_main, "record_battery_checkpoint", lambda _s, **_k: None), \
            patch.object(plan_main, "resume_load_planning", lambda _s, **_k: None), \
            patch.object(plan_main, "write_planning_escalation", lambda *a, **k: None):
        result = main(
            ["run", "--brief", str(brief_path)],
            transport=lambda prompt: transport_calls.append(prompt) or "not json",
            ledger=fake,
        )
    return {
        "result": result,
        "transport_calls": transport_calls,
        "battery": battery,
        "planning": planning,
        "records": [(r["kind"], r["detail"]) for r in fake.records],
    }


def _kinds(snapshot: dict[str, Any], kind: str) -> list[tuple[str, Any]]:
    return [r for r in snapshot["records"] if r[0] == kind]


def _no_pair_records(snapshot: dict[str, Any]) -> bool:
    return not any(k.startswith("library_switch_pair") for k, _ in snapshot["records"])


_HALF_PAIRS = [
    (True, False, "BATTERY_LIBRARY_TEST_BINDING", "WIRING_LIBRARY_TEST_CREDIT"),
    (False, True, "WIRING_LIBRARY_TEST_CREDIT", "BATTERY_LIBRARY_TEST_BINDING"),
]


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_knob_default_on_and_env_overridable(monkeypatch):
    """LIBRARY_SWITCH_PAIR_REFUSAL defaults on and is .env-overridable.
    SIMULATION library-switch-pair-mismatch-refusal."""
    monkeypatch.delenv("LIBRARY_SWITCH_PAIR_REFUSAL", raising=False)
    reset_config()
    assert config().library_switch_pair_refusal is True

    monkeypatch.setenv("LIBRARY_SWITCH_PAIR_REFUSAL", "false")
    reset_config()
    assert config().library_switch_pair_refusal is False


@pytest.mark.parametrize(("gate", "author", "off_name", "on_name"), _HALF_PAIRS)
def test_knob_on_refuses_half_pair_before_any_model_call(
        monkeypatch, tmp_path, gate, author, off_name, on_name):
    """Knob ON + declared brief + one switch on: exit 1 before any model call, exactly one
    typed refusal naming both switches, no observation.
    SIMULATION library-switch-pair-mismatch-refusal."""
    _switches(monkeypatch, gate=gate, author=author, refuse=True)

    snap = _drive(tmp_path, declared=True)

    assert snap["result"] == 1
    assert snap["transport_calls"] == []
    assert snap["battery"] == []
    assert snap["planning"] == []
    refused = _kinds(snap, event_library_switch_pair_refused)
    assert refused == [(event_library_switch_pair_refused, {
        "reason": LIBRARY_SWITCH_PAIR_HALF_ON, "switch_on": on_name, "switch_off": off_name,
    })]
    assert _kinds(snap, event_library_switch_pair_half_on_observed) == []


@pytest.mark.usefixtures("plane_board")
@pytest.mark.parametrize(("gate", "author", "off_name", "on_name"), _HALF_PAIRS)
def test_knob_off_observes_once_and_proceeds(
        monkeypatch, tmp_path, gate, author, off_name, on_name):
    """Knob OFF + declared brief + one switch on: one typed observation, no refusal, and
    battery authoring plus planning each run once.
    SIMULATION library-switch-pair-mismatch-refusal."""
    _switches(monkeypatch, gate=gate, author=author, refuse=False)

    snap = _drive(tmp_path, declared=True)

    observed = _kinds(snap, event_library_switch_pair_half_on_observed)
    assert observed == [(event_library_switch_pair_half_on_observed, {
        "reason": LIBRARY_SWITCH_PAIR_HALF_ON, "switch_on": on_name, "switch_off": off_name,
    })]
    assert _kinds(snap, event_library_switch_pair_refused) == []
    assert len(snap["battery"]) == 1
    assert len(snap["planning"]) == 1


@pytest.mark.usefixtures("plane_board")
@pytest.mark.parametrize("pair", [(True, True), (False, False)])
def test_matched_pair_unchanged_any_knob(monkeypatch, tmp_path, pair):
    """A matched pair (both on / both off) on a declared brief is identical with the knob on
    or off and emits no pair event. SIMULATION library-switch-pair-mismatch-refusal."""
    gate, author = pair
    _switches(monkeypatch, gate=gate, author=author, refuse=True)
    snap_on = _drive(tmp_path, declared=True)
    _switches(monkeypatch, gate=gate, author=author, refuse=False)
    snap_off = _drive(tmp_path, declared=True)

    assert snap_on == snap_off
    assert _no_pair_records(snap_on)
    assert len(snap_on["planning"]) == 1


@pytest.mark.usefixtures("plane_board")
def test_undeclared_brief_byte_identical_all_combinations(monkeypatch, tmp_path):
    """An undeclared brief is byte-identical across all 8 switch combinations and never emits
    a pair event. SIMULATION library-switch-pair-mismatch-refusal."""
    _switches(monkeypatch, gate=False, author=False, refuse=False)
    baseline = _drive(tmp_path, declared=False)
    assert _no_pair_records(baseline)

    for gate, author, refuse in itertools.product([False, True], repeat=3):
        _switches(monkeypatch, gate=gate, author=author, refuse=refuse)
        snap = _drive(tmp_path, declared=False)
        assert (snap["battery"], snap["planning"], snap["records"], snap["result"]) == (
            baseline["battery"], baseline["planning"], baseline["records"], baseline["result"])
        assert _no_pair_records(snap)
