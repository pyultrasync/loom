"""Completion-proof render tests (hermetic, pure).

SIMULATION: program-observability completion proof (uc-completion-proof).
"""
from __future__ import annotations

import pytest

from loom.programs.completion_proof import render_program_completion_proof
from loom.programs.read_model import (
    BatteryResultRow,
    BatterySentinel,
    ProgramNodeRow,
    ProgramRow,
)

pytestmark = pytest.mark.unit


def _program() -> ProgramRow:
    return ProgramRow(
        program_id="loom",
        user_id="u1",
        need="Give operators a live view of every program",
        status="done",
        created_ts=1.0,
        updated_ts=2.0,
    )


def _done_node(issue_id: str, need: str, pr_url: str) -> ProgramNodeRow:
    return ProgramNodeRow(
        program_id="loom", issue_id=issue_id, need=need,
        status="done", pr_url=pr_url, updated_ts=2.0,
    )


def test_completed_program_renders_intent_produced_checked():
    proof = render_program_completion_proof(
        _program(),
        [_done_node("i1", "Add program glance page",
                    "https://github.com/x/loom/pull/1")],
        [BatteryResultRow(program_id="loom", scenario_id="uc-glance",
                          theme="t", status="green")],
    )
    assert proof is not None
    assert "What this program set out to do" in proof
    assert "Give operators a live view of every program" in proof
    assert "What it produced" in proof
    assert "https://github.com/x/loom/pull/1" in proof
    assert "What checked these claims" in proof
    assert "Every step reached the done state" in proof
    assert "Acceptance battery scenarios passed: 1 of 1 green" in proof
    assert (proof.index("set out to do")
            < proof.index("What it produced")
            < proof.index("What checked"))


@pytest.mark.parametrize(
    "bad_status", ["running", "queued", "failed", "cancelled", "quota_paused"]
)
def test_incomplete_program_yields_no_proof(bad_status):
    proof = render_program_completion_proof(
        _program(),
        [
            _done_node("i1", "shipped", "https://github.com/x/loom/pull/1"),
            ProgramNodeRow(program_id="loom", issue_id="i2", need="wip",
                           status=bad_status, pr_url="", updated_ts=2.0),
        ],
        BatterySentinel(status="missing"),
    )
    assert proof is None


def test_program_with_no_nodes_yields_no_proof():
    assert render_program_completion_proof(
        _program(), [], BatterySentinel(status="missing")) is None


def test_battery_sentinel_renders_no_results_line():
    proof = render_program_completion_proof(
        _program(),
        [_done_node("i1", "shipped", "https://github.com/x/loom/pull/1")],
        BatterySentinel(status="missing"),
    )
    assert proof is not None
    assert "Acceptance battery: no results recorded" in proof
