"""Hermetic tests for program-detail-battery-status-label: once every node is
terminal (done/failed) the detail page's whole-program label reads the latest
battery result per scenario — any non-green gives 'battery red', all-green gives
'finished' — while a missing or empty battery keeps the existing stalled /
in-progress path.

SIMULATION program-execution matrix: P-EXEC."""
from __future__ import annotations

import pytest

from loom.programs.read_model import (
    BatteryResultRow,
    BatterySentinel,
    ProgramNodeRow,
    ProofArtifact,
    ProofSentinel,
)
from loom.ui.programs_router import (
    STATUS_BATTERY_RED,
    STATUS_FINISHED,
    STATUS_IN_PROGRESS,
    STATUS_STALLED,
    render_program_detail,
)

pytestmark = pytest.mark.unit

_LABEL_OPEN = "<div class='program-status'>Status: "


def _node(issue_id, status):
    return ProgramNodeRow(program_id="p", issue_id=issue_id, need="n",
                          status=status, pr_url="", updated_ts=1.0)


def _row(scenario_id, status):
    return BatteryResultRow(program_id="p", scenario_id=scenario_id, theme="t", status=status)


def _label(html):
    start = html.find(_LABEL_OPEN)
    assert start != -1
    start += len(_LABEL_OPEN)
    end = html.find("</div>", start)
    assert end != -1
    return html[start:end]


def test_terminal_nodes_red_battery_label():
    """P-EXEC: terminal nodes with a red scenario render 'battery red'."""
    nodes = [_node("I1", "done"), _node("I2", "failed")]
    html = render_program_detail("p", nodes, [_row("s1", "green"), _row("s2", "red")],
                                 ProofSentinel(status="absent"))
    assert "Status: battery red" in html
    label = _label(html)
    assert label == STATUS_BATTERY_RED
    assert label not in {STATUS_IN_PROGRESS, STATUS_STALLED, STATUS_FINISHED}


def test_terminal_nodes_all_green_finished_label():
    """P-EXEC: terminal nodes with an all-green battery render 'finished'."""
    nodes = [_node("I1", "done"), _node("I2", "done")]
    html = render_program_detail("p", nodes, [_row("s1", "green"), _row("s2", "green")],
                                 ProofSentinel(status="absent"))
    assert "Status: finished" in html
    label = _label(html)
    assert label == STATUS_FINISHED
    assert label not in {STATUS_IN_PROGRESS, STATUS_STALLED, STATUS_BATTERY_RED}


def test_latest_result_per_scenario_wins():
    """P-EXEC: raw unreduced rows — the last result per scenario decides."""
    nodes = [_node("I1", "done")]
    battery = [_row("s1", "red"), _row("s1", "green"), _row("s2", "green")]
    html = render_program_detail("p", nodes, battery, ProofSentinel(status="absent"))
    assert "Status: finished" in html
    assert "battery red" not in _label(html)


@pytest.mark.parametrize("status", ["red", "error", "", "failed"])
def test_non_green_statuses_count_as_red(status):
    """P-EXEC: green is exact equality; every other status is red."""
    nodes = [_node("I1", "done")]
    html = render_program_detail("p", nodes, [_row("s1", status)],
                                 ProofSentinel(status="absent"))
    assert "Status: battery red" in html


def test_non_terminal_keeps_in_progress():
    """P-EXEC: a running node keeps 'in progress' even with an all-green battery."""
    nodes = [_node("I1", "done"), _node("I2", "running")]
    html = render_program_detail("p", nodes, [_row("s1", "green"), _row("s2", "green")],
                                 ProofSentinel(status="absent"))
    assert "Status: in progress" in html


def test_terminal_no_battery_keeps_existing_labels():
    """P-EXEC: missing or empty battery keeps the stalled / in-progress path."""
    nodes = [_node("I1", "done")]
    proof = [ProofArtifact(program_id="p", filename="PROOF-p.md", content="x")]
    missing = render_program_detail("p", nodes, BatterySentinel(status="missing"),
                                    ProofSentinel(status="absent"))
    assert "Status: stalled" in missing
    empty_with_proof = render_program_detail("p", nodes, [], proof)
    assert "Status: in progress" in empty_with_proof
    empty_no_proof = render_program_detail("p", nodes, [], ProofSentinel(status="absent"))
    assert "Status: stalled" in empty_no_proof


def test_four_labels_distinct():
    """P-EXEC: the four label constants are distinct strings."""
    assert len({STATUS_IN_PROGRESS, STATUS_STALLED, STATUS_BATTERY_RED, STATUS_FINISHED}) == 4
