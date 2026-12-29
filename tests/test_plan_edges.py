"""B49b slice 1 — loom-owned DAG edges (PROGRAM-PLANNER-SPEC.md §6.1).

SIMULATION nearest matrix row: scenario 5 (wave/DAG composition) — this is the
program-planner substrate the deterministic scheduler will read. Hermetic:
in-tmpdir SQLite, no network, no Plane.
"""

from __future__ import annotations

import pytest
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session

from loom.plan.edges import (
	CycleError,
	Edge,
	add_edge,
	cycle_check,
	delete_edge,
	list_edges,
	program_layers,
	topological_order,
)
from loom.storage import init_db, make_engine

pytestmark = pytest.mark.unit


@pytest.fixture
def engine(tmp_path):
	e = make_engine(f"sqlite:///{tmp_path}/plan.db")
	init_db(e)
	return e


def _edge(frm, to, program="p1", kind="blocks"):
	return Edge(program_id=program, from_issue_id=frm, to_issue_id=to, kind=kind)


def test_chain_layers_and_acyclic():
	edges = [_edge("a", "b"), _edge("b", "c")]
	assert topological_order(edges) == [["a"], ["b"], ["c"]]
	assert cycle_check(edges) == []


def test_diamond_parallel_safe_layers():
	edges = [_edge("a", "b"), _edge("a", "c"), _edge("b", "d"), _edge("c", "d")]
	assert topological_order(edges) == [["a"], ["b", "c"], ["d"]]
	assert cycle_check(edges) == []


def test_topological_order_raises_on_cycle():
	edges = [_edge("a", "b"), _edge("b", "a")]
	assert cycle_check(edges)  # non-empty list of cycles
	with pytest.raises(CycleError):
		topological_order(edges)


def test_insert_rejects_cycle(engine):
	with Session(engine) as s:
		add_edge(s, _edge("a", "b"))
		with pytest.raises(CycleError):
			add_edge(s, _edge("b", "a"))


def test_unique_constraint_on_duplicate(engine):
	with Session(engine) as s:
		add_edge(s, _edge("a", "b"))
		with pytest.raises(IntegrityError):
			add_edge(s, _edge("a", "b"))


def test_crud_roundtrip_and_program_layers(engine):
	with Session(engine) as s:
		add_edge(s, _edge("a", "b"))
		add_edge(s, _edge("b", "c"))
		assert program_layers(s, "p1") == [["a"], ["b"], ["c"]]
		assert {(e.from_issue_id, e.to_issue_id) for e in list_edges(s, "p1")} == {
			("a", "b"),
			("b", "c"),
		}
		assert delete_edge(s, "p1", "a", "b") == 1
		assert {(e.from_issue_id, e.to_issue_id) for e in list_edges(s, "p1")} == {
			("b", "c")
		}
