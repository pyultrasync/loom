"""validate_plan cross-issue file-dependency gate (SIMULATION scenario 5 — program/wave
composition). Hermetic: pure validate_plan over typed ProgramPlan objects, no network."""
from __future__ import annotations

import pytest
from pydantic import ValidationError

from loom.plan.contracts import (
	DeclaredConstraints,
	FileCensusEntry,
	IssueSpec,
	ProgramBrief,
	ProgramPlan,
)
from loom.plan.pipeline import validate_plan

pytestmark = pytest.mark.unit


def _issue(title: str, *, census=()) -> IssueSpec:
	return IssueSpec(
		title=title,
		need="do the thing",
		complexity="standard",
		model_hint="opus",
		priority="high",
		acceptance=["ruff"],
		estimate_pts=3,
		scope_tag="core",
		declared_constraints=DeclaredConstraints(file_census=list(census)),
	)


def _plan(issues, edges):
	return ProgramPlan(brief=ProgramBrief(goal="g"), issues=list(issues), edges=list(edges))


def test_parallel_shared_census_file_yields_high_finding():
	"""Two non-blocked issues sharing a census file -> one HIGH finding naming the file
	and both issue indices; plan is not ok."""
	p = _plan(
		[_issue("A", census=["loom/x.py"]), _issue("B", census=["loom/x.py"])],
		[],
	)
	v = validate_plan(p)
	assert len(v.cross_issue_file_findings) == 1
	f = v.cross_issue_file_findings[0]
	assert f.severity == "HIGH"
	assert "loom/x.py" in f.text
	assert "0 ('A')" in f.text and "1 ('B')" in f.text
	assert not v.ok


def test_blocks_edge_clears_finding():
	"""Same plan WITH A blocks B (edge (0,1)) -> no cross-issue file finding; ok."""
	p = _plan(
		[_issue("A", census=["loom/x.py"]), _issue("B", census=["loom/x.py"])],
		[(0, 1)],
	)
	v = validate_plan(p)
	assert v.cross_issue_file_findings == []
	assert v.ok


def test_reverse_blocks_edge_also_clears_finding():
	"""Any ordering edge clears it — a flat census cannot tell producer from reader, so
	edge (1,0) also orders the pair."""
	p = _plan(
		[_issue("A", census=["loom/x.py"]), _issue("B", census=["loom/x.py"])],
		[(1, 0)],
	)
	assert validate_plan(p).cross_issue_file_findings == []


def test_disjoint_censuses_pass_through():
	"""Parallel issues whose censuses share no file -> no finding (no prose grepping)."""
	p = _plan(
		[_issue("A", census=["loom/x.py"]), _issue("B", census=["loom/y.py"])],
		[],
	)
	v = validate_plan(p)
	assert v.cross_issue_file_findings == []
	assert v.ok


def test_censusless_plan_validates_unchanged():
	"""Pre-B53 plans (no declared file_census) never trigger the gate."""
	p = _plan([_issue("A"), _issue("B")], [])
	v = validate_plan(p)
	assert v.cross_issue_file_findings == []
	assert v.ok


def test_shared_read_or_exists_file_yields_no_finding():
	"""Two parallel issues sharing a read-or-exists file -> no HIGH finding; ok.
	SIMULATION scenario 5 — mode gate: pure-reader pairs do not collide."""
	p = _plan(
		[
			_issue("A", census=[FileCensusEntry(path="loom/x.py", mode="read-or-exists")]),
			_issue("B", census=[FileCensusEntry(path="loom/x.py", mode="read-or-exists")]),
		],
		[],
	)
	v = validate_plan(p)
	assert v.cross_issue_file_findings == []
	assert v.ok


def test_shared_file_one_writer_still_yields_high_finding():
	"""One modify + one read-or-exists on the same file -> 1 HIGH finding; not ok.
	SIMULATION scenario 5 — at least one writer triggers the collision."""
	p = _plan(
		[
			_issue("A", census=[FileCensusEntry(path="loom/x.py", mode="modify")]),
			_issue("B", census=[FileCensusEntry(path="loom/x.py", mode="read-or-exists")]),
		],
		[],
	)
	v = validate_plan(p)
	assert len(v.cross_issue_file_findings) == 1
	assert v.cross_issue_file_findings[0].severity == "HIGH"
	assert not v.ok


def test_bare_string_census_defaults_to_write_and_collides():
	"""Bare strings coerce to mode='modify' (WRITE-conservative) -> 1 HIGH finding.
	SIMULATION scenario 5 — legacy coercion preserves collision-conservative semantics."""
	p = _plan(
		[_issue("A", census=["loom/x.py"]), _issue("B", census=["loom/x.py"])],
		[],
	)
	v = validate_plan(p)
	assert len(v.cross_issue_file_findings) == 1
	assert v.cross_issue_file_findings[0].severity == "HIGH"
	assert not v.ok


def test_file_census_mode_literal_rejects_unknown():
	"""FileCensusEntry with an unknown mode raises ValidationError (closed Literal).
	SIMULATION scenario 5 — determinism: unknown modes fail loud, never silently coerced."""
	import pytest
	with pytest.raises(ValidationError):
		FileCensusEntry(path="loom/x.py", mode="delete")

def test_transitive_chain_orders_shared_file_pair():
	"""SIMULATION scenario 5 — blocks chain 0->1->2 with the same census file in issues 0
	and 2: the pair is transitively ordered, so no cross-issue file finding; ok."""
	p = _plan(
		[_issue("A", census=["loom/x.py"]), _issue("B"), _issue("C", census=["loom/x.py"])],
		[(0, 1), (1, 2)],
	)
	v = validate_plan(p)
	assert v.cross_issue_file_findings == []
	assert v.ok


def test_transitive_chain_direction_agnostic():
	"""SIMULATION scenario 5 — reverse chain 2->1->0 also orders the (0,2) pair;
	reachability is checked in BOTH directions."""
	p = _plan(
		[_issue("A", census=["loom/x.py"]), _issue("B"), _issue("C", census=["loom/x.py"])],
		[(2, 1), (1, 0)],
	)
	assert validate_plan(p).cross_issue_file_findings == []


def test_no_blocks_path_between_pair_still_flags():
	"""SIMULATION scenario 5 — a shared-file pair (1,2) with NO blocks path in either
	direction (only 0->1 exists) is still flagged HIGH; not ok."""
	p = _plan(
		[_issue("A"), _issue("B", census=["loom/x.py"]), _issue("C", census=["loom/x.py"])],
		[(0, 1)],
	)
	v = validate_plan(p)
	assert len(v.cross_issue_file_findings) == 1
	assert v.cross_issue_file_findings[0].severity == "HIGH"
	assert not v.ok
