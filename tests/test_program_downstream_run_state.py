"""Program downstream run-state: direct-successor resolution and ad-hoc brief invariant.

Hermetic: in-memory SQLite, no network, no Plane, no real sleep. Edge rows inserted
via loom.plan.persist (the allowed surface) rather than loom.plan.edges directly.
SIMULATION matrix: E-PDRS-1, E-PDRS-2, E-PDRS-3.
"""
from __future__ import annotations

import uuid

import pytest
from sqlmodel import Session, SQLModel, create_engine

import loom.plan.persist as _persist
from loom.plan.contracts import DownstreamNode, RunBrief
from loom.plan.execute_bindings import _node_downstream, runner_launch

pytestmark = pytest.mark.unit


def _engine():
    """In-memory SQLite engine; SQLModel.metadata includes IssueEdge because
    importing loom.plan.persist transitively registers all table models."""
    engine = create_engine(
        "sqlite:///:memory:", connect_args={"check_same_thread": False}
    )
    SQLModel.metadata.create_all(engine)
    return engine


def _seed_abc(engine):
    """Persist a program with issues A, B, C and blocks-edges A→B and A→C.
    Returns (program_id, issue_a, issue_b, issue_c) as hex UUIDs."""
    program_id = uuid.uuid4().hex
    issue_a = uuid.uuid4().hex
    issue_b = uuid.uuid4().hex
    issue_c = uuid.uuid4().hex
    with Session(engine) as session:
        _persist.add_edge(
            session,
            _persist.Edge(program_id=program_id, from_issue_id=issue_a, to_issue_id=issue_b),
        )
        _persist.add_edge(
            session,
            _persist.Edge(program_id=program_id, from_issue_id=issue_a, to_issue_id=issue_c),
        )
    return program_id, issue_a, issue_b, issue_c


@pytest.mark.unit
def test_node_downstream_returns_direct_successors():
    """E-PDRS-1: _node_downstream returns exactly the two direct DAG successors
    (B and C) for the root node A in a program with edges A→B and A→C. The result
    list is sorted by issue_id and each DownstreamNode carries matching node_id and
    issue_id (node_id == issue_id in loom today)."""
    engine = _engine()
    program_id, issue_a, issue_b, issue_c = _seed_abc(engine)

    result = _node_downstream(engine, program_id, issue_a)

    assert len(result) == 2
    result_ids = [n.issue_id for n in result]
    assert result_ids == sorted(result_ids), "result must be sorted by issue_id"
    assert set(result_ids) == {issue_b, issue_c}
    for node in result:
        assert node.node_id == node.issue_id
        assert isinstance(node, DownstreamNode)


@pytest.mark.unit
def test_node_downstream_empty_for_leaf():
    """E-PDRS-2: _node_downstream returns an empty list for a leaf node (B has
    no outgoing blocks-edges in the A→B, A→C program). A leaf node is one with
    no from_issue_id == issue_id blocks-edges — pure DB read, no side-effects."""
    engine = _engine()
    program_id, _issue_a, issue_b, _issue_c = _seed_abc(engine)

    result = _node_downstream(engine, program_id, issue_b)

    assert result == []


@pytest.mark.unit
def test_ad_hoc_run_leaves_downstream_absent():
    """E-PDRS-3: runner_launch with program_id=None does not populate
    program_downstream on the RunBrief — the brief is forwarded byte-identical to
    the injected create_run. Ad-hoc runs (no program context) must never have their
    brief silently mutated by the downstream-resolution path."""
    run_brief = RunBrief(program="slug", use_cases=[], program_downstream=[])
    captured: dict = {}

    def _fake_create_run(
        engine, runner, *, user_id, repo_url, need, now,
        program_id=None, plane_issue_id=None, brief=None,
    ):
        captured["brief"] = brief
        return "fixed-run-id"

    launch = runner_launch(
        None, None,
        user_id="u",
        repo_url="r",
        now=lambda: 0.0,
        program_id=None,
        poll_status=lambda _rid: "done",
        sleep=lambda _s: None,
        run_brief=run_brief,
        create_run=_fake_create_run,
    )
    out = launch("i1", "name", "<p>html</p>")

    assert out.success is True
    assert captured["brief"] is run_brief, (
        "ad-hoc launch (program_id=None) must forward the original RunBrief unchanged"
    )
