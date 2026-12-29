"""B58 node-status derivation - lock the pinned vocabulary against a diamond DAG.

SIMULATION: B58 program-DAG status derivation (scheduler->UI read model).
"""
from __future__ import annotations

import pytest

from loom.plan.edges import Edge
from loom.plan.executor import (
    BLOCKED,
    FAILED,
    NODE_STATUSES,
    PAUSED,
    READY,
    RUNNING,
    SUCCEEDED,
    program_node_statuses,
)

pytestmark = pytest.mark.unit

_PROGRAM = "prog-diamond"


def _diamond() -> list[Edge]:
    pairs = [("A", "B"), ("A", "C"), ("B", "D"), ("C", "D")]
    return [Edge(program_id=_PROGRAM, from_issue_id=f, to_issue_id=t) for f, t in pairs]


def test_vocabulary_is_exactly_six_distinct_values() -> None:
    assert NODE_STATUSES == (READY, RUNNING, SUCCEEDED, FAILED, BLOCKED, PAUSED)
    assert len(set(NODE_STATUSES)) == 6


def test_pre_execution_roots_ready_dependents_not_blocked() -> None:
    statuses = program_node_statuses(_diamond(), {})
    assert statuses["A"] == READY
    assert statuses["B"] != BLOCKED
    assert statuses["C"] != BLOCKED
    assert statuses["D"] != BLOCKED
    assert statuses == {"A": READY, "B": READY, "C": READY, "D": READY}


def test_mid_execution_mixed_running_succeeded_ready() -> None:
    statuses = program_node_statuses(_diamond(), {"A": SUCCEEDED, "B": RUNNING})
    assert statuses == {"A": SUCCEEDED, "B": RUNNING, "C": READY, "D": READY}


def test_post_failure_all_transitive_dependents_blocked() -> None:
    statuses = program_node_statuses(_diamond(), {"A": FAILED})
    assert statuses["A"] == FAILED
    assert statuses["B"] == BLOCKED
    assert statuses["C"] == BLOCKED
    assert statuses["D"] == BLOCKED


def test_observed_status_wins_over_derived_blocked() -> None:
    # A failed, but B has an observed SUCCEEDED outcome -> B keeps SUCCEEDED;
    # C (un-run, failed ancestor) is BLOCKED; D stays blocked via C.
    statuses = program_node_statuses(_diamond(), {"A": FAILED, "B": SUCCEEDED})
    assert statuses["B"] == SUCCEEDED
    assert statuses["C"] == BLOCKED
    assert statuses["D"] == BLOCKED


def test_every_returned_value_is_in_the_pinned_vocabulary() -> None:
    statuses = program_node_statuses(_diamond(), {"A": FAILED, "B": RUNNING})
    assert set(statuses.values()) <= set(NODE_STATUSES)


def test_budget_paused_node_is_first_class_and_holds_no_dependents() -> None:
    # SIMULATION E13/E14: a budget (quota) pause is a hold, not a failure — the
    # paused node reports PAUSED (distinct from FAILED/RUNNING) and does NOT block
    # its transitive dependents (they stay READY, held only by the scheduler).
    statuses = program_node_statuses(_diamond(), {"A": PAUSED})
    assert statuses["A"] == PAUSED
    assert PAUSED not in (FAILED, RUNNING, BLOCKED)
    assert statuses == {"A": PAUSED, "B": READY, "C": READY, "D": READY}
