"""loom-owned DAG edges (PROGRAM-PLANNER-SPEC.md §6.1, Decision #4).

The ``issue_edges`` table is the source of truth for the program DAG — Plane
stays the human board. ``from_issue_id`` *blocks* ``to_issue_id`` (so ``from``
is a prerequisite of ``to``). The algorithms ``topological_order`` (Kahn's
layers) and ``cycle_check`` are PURE: they operate over plain ``Edge`` data with
NO I/O; DB access lives only in the CRUD helpers (add/list/delete). A
cycle-creating insert raises the typed ``CycleError``.
"""

from __future__ import annotations

import time
from collections import defaultdict
from collections.abc import Callable, Iterable

from pydantic import BaseModel, ConfigDict
from sqlalchemy import JSON, Column, UniqueConstraint
from sqlmodel import Field, Session, SQLModel, select

from loom.plan.contracts import DeclaredConstraints


class CycleError(ValueError):
	"""Inserting/ordering these edges would create a DAG cycle (§6.1: raises)."""


class IssueEdge(SQLModel, table=True):
	"""Loom-owned DAG edge beside ``runs`` (§6.1). Both ids are Plane issue UUIDs."""

	__tablename__ = "issue_edges"
	__table_args__ = (
		UniqueConstraint(
			"from_issue_id", "to_issue_id", "kind", name="uq_issue_edge_from_to_kind"
		),
	)

	id: int | None = Field(default=None, primary_key=True)
	program_id: str = Field(index=True)
	from_issue_id: str = Field(index=True)
	to_issue_id: str = Field(index=True)
	kind: str = Field(default="blocks")
	created_ts: float = 0.0


class Edge(BaseModel):
	"""Typed edge payload — the plain-data unit the pure algorithms consume."""

	model_config = ConfigDict(extra="forbid")

	program_id: str
	from_issue_id: str
	to_issue_id: str
	kind: str = "blocks"


def _all_nodes(edges: Iterable[Edge], nodes: Iterable[str] | None) -> set[str]:
	seen: set[str] = set(nodes or ())
	for e in edges:
		seen.add(e.from_issue_id)
		seen.add(e.to_issue_id)
	return seen


def cycle_check(edges: Iterable[Edge]) -> list[list[str]]:
	"""Pure — return every cycle found (each as a node-id path back to its start);
	``[]`` if the graph is acyclic. No I/O."""
	adj: dict[str, list[str]] = defaultdict(list)
	for e in edges:
		adj[e.from_issue_id].append(e.to_issue_id)

	white, gray, black = 0, 1, 2
	color: dict[str, int] = {}
	cycles: list[list[str]] = []

	def visit(node: str, stack: list[str]) -> None:
		color[node] = gray
		stack.append(node)
		for nxt in adj.get(node, ()):
			state = color.get(nxt, white)
			if state == gray:
				cycles.append(stack[stack.index(nxt):] + [nxt])
			elif state == white:
				visit(nxt, stack)
		stack.pop()
		color[node] = black

	for n in sorted(adj):
		if color.get(n, white) == white:
			visit(n, [])
	return cycles


def topological_order(
	edges: Iterable[Edge], nodes: Iterable[str] | None = None
) -> list[list[str]]:
	"""Pure — Kahn's algorithm returning parallel-safe layers (list[list[id]]).
	``from`` blocks ``to``, so ``to`` gains in-degree; layer 0 = zero-in-degree
	nodes. Nodes within a layer are sorted for deterministic output. Raises
	``CycleError`` if the graph is not fully orderable (a cycle remains). No I/O.
	"""
	edges = list(edges)
	universe = _all_nodes(edges, nodes)
	indeg: dict[str, int] = {n: 0 for n in universe}
	adj: dict[str, list[str]] = defaultdict(list)
	for e in edges:
		adj[e.from_issue_id].append(e.to_issue_id)
		indeg[e.to_issue_id] += 1

	layers: list[list[str]] = []
	frontier = sorted(n for n in universe if indeg[n] == 0)
	placed = 0
	while frontier:
		layers.append(frontier)
		placed += len(frontier)
		nxt: list[str] = []
		for n in frontier:
			for m in adj.get(n, ()):
				indeg[m] -= 1
				if indeg[m] == 0:
					nxt.append(m)
		frontier = sorted(nxt)
	if placed != len(universe):
		raise CycleError(
			f"graph has a cycle; {len(universe) - placed} node(s) unorderable"
		)
	return layers


def list_edges(session: Session, program_id: str) -> list[Edge]:
	"""CRUD read — all edges of a program as plain ``Edge`` data."""
	rows = session.exec(
		select(IssueEdge).where(IssueEdge.program_id == program_id)
	).all()
	return [
		Edge(
			program_id=r.program_id,
			from_issue_id=r.from_issue_id,
			to_issue_id=r.to_issue_id,
			kind=r.kind,
		)
		for r in rows
	]


def add_edge(
	session: Session, edge: Edge, *, now: Callable[[], float] = time.time
) -> IssueEdge:
	"""Cycle-safe insert (§6.1). Rejects an edge that would close a cycle with the
	program's existing edges by raising ``CycleError`` BEFORE the write; the DB
	``UniqueConstraint`` rejects a duplicate (from, to, kind) at commit. ``now=``
	is the injectable clock seam."""
	existing = list_edges(session, edge.program_id)
	if cycle_check([*existing, edge]):
		raise CycleError(
			f"edge {edge.from_issue_id}->{edge.to_issue_id} would create a cycle"
		)
	row = IssueEdge(
		program_id=edge.program_id,
		from_issue_id=edge.from_issue_id,
		to_issue_id=edge.to_issue_id,
		kind=edge.kind,
		created_ts=now(),
	)
	session.add(row)
	session.commit()
	session.refresh(row)
	return row


def delete_edge(
	session: Session,
	program_id: str,
	from_issue_id: str,
	to_issue_id: str,
	kind: str = "blocks",
) -> int:
	"""CRUD delete — remove the matching edge(s); return the count removed."""
	rows = session.exec(
		select(IssueEdge).where(
			IssueEdge.program_id == program_id,
			IssueEdge.from_issue_id == from_issue_id,
			IssueEdge.to_issue_id == to_issue_id,
			IssueEdge.kind == kind,
		)
	).all()
	for r in rows:
		session.delete(r)
	session.commit()
	return len(rows)


def program_layers(session: Session, program_id: str) -> list[list[str]]:
	"""CRUD convenience — the spec's ``topological_order(program_id)``: fetch the
	program's edges and feed the pure ``topological_order``. Kept thin so the
	algorithm stays I/O-free."""
	return topological_order(list_edges(session, program_id))


class ProgramNode(SQLModel, table=True):
	"""Read-side bridge snapshot: one row per program-DAG node (need/status/pr_url)
	populated OFF-loop from associated runs — the loom-owned read source for the
	/ui/dag page (Plane stays the human board). Additive beside ``issue_edges``;
	auto-registered in SQLModel.metadata via the existing ``import loom.plan.edges``
	in init_db, so create_all builds it (new table, no migration)."""

	__tablename__ = "program_nodes"

	program_id: str = Field(primary_key=True, index=True)
	issue_id: str = Field(primary_key=True, index=True)
	need: str = ""
	status: str = ""
	pr_url: str = ""
	updated_ts: float = 0.0


# The terminal program_nodes statuses — ONE definition (persist and executor both
# read it). NOTE: idle_advance's stall detector deliberately uses a NARROWER set
# (done/failed only), so it keeps its own, differently-named constant.
TERMINAL_NODE_STATUSES = frozenset({"done", "failed", "cancelled"})


def list_program_nodes(session: Session, program_id: str) -> list[ProgramNode]:
	"""CRUD read — all snapshot nodes of a program."""
	return list(
		session.exec(
			select(ProgramNode).where(ProgramNode.program_id == program_id)
		).all()
	)


def upsert_program_node(
	session: Session,
	*,
	program_id: str,
	issue_id: str,
	need: str,
	status: str,
	pr_url: str,
	now: Callable[[], float] = time.time,
) -> ProgramNode:
	"""Idempotent snapshot write keyed by the composite (program_id, issue_id) PK:
	update the existing row's need/status/pr_url or insert a new one. ``now=`` is
	the injectable clock seam."""
	row = session.get(ProgramNode, (program_id, issue_id))
	if row is None:
		row = ProgramNode(
			program_id=program_id,
			issue_id=issue_id,
			need=need,
			status=status,
			pr_url=pr_url,
			updated_ts=now(),
		)
	else:
		row.need = need
		row.status = status
		row.pr_url = pr_url
		row.updated_ts = now()
	session.add(row)
	session.commit()
	session.refresh(row)
	return row


# Node-done write-back outcomes (exact strings, never free text). WRITTEN: loom wrote
# Done to the board. ALREADY_DONE: the board read as completed, nothing written.
# FAILED: the attempt raised and is retried; the only outcome that is not settled.
DONE_WRITEBACK_WRITTEN = "written"
DONE_WRITEBACK_ALREADY_DONE = "already_done"
DONE_WRITEBACK_FAILED = "write_failed"


class NodeDoneWriteback(SQLModel, table=True):
	"""Durable per-run fact: was this finished run's Done confirmed on the board?
	Keyed by run_id, so a settled run is never read or written again: an issue
	reopened after it stays reopened, and a relaunch has its own run_id. Additive;
	create_all builds it via init_db (new table, no migration)."""

	__tablename__ = "node_done_writebacks"

	run_id: str = Field(primary_key=True)
	program_id: str = Field(default="", index=True)
	issue_id: str = ""
	outcome: str = ""
	reason: str = ""
	recorded_ts: float = 0.0


def record_done_writeback(
	session: Session,
	*,
	run_id: str,
	program_id: str,
	issue_id: str,
	outcome: str,
	reason: str = "",
	now: Callable[[], float] = time.time,
) -> bool:
	"""Idempotent upsert keyed by run_id. A settled row is final: a later call never
	changes it. Returns True iff the row was created or changed, so a caller can report
	a repeating failure once instead of once per tick."""
	row = session.get(NodeDoneWriteback, run_id)
	if row is not None and (
		row.outcome != DONE_WRITEBACK_FAILED or (row.outcome, row.reason) == (outcome, reason)
	):
		return False
	if row is None:
		row = NodeDoneWriteback(run_id=run_id, program_id=program_id, issue_id=issue_id)
	row.outcome = outcome
	row.reason = reason
	row.recorded_ts = now()
	session.add(row)
	session.commit()
	return True


def confirmed_board_done_run_ids(session: Session) -> set[str]:
	"""Every run_id whose Done is settled on the board (written or already_done)."""
	return set(session.exec(
		select(NodeDoneWriteback.run_id).where(
			NodeDoneWriteback.outcome != DONE_WRITEBACK_FAILED)
	).all())


class IssueAdvances(SQLModel, table=True):
	"""Typed (program_id, issue_id) -> advances binding, written by persist_plan at
	issue-creation time so the plan<->issue linkage rides a merged DB row instead of
	being re-derived from slug text (loom-issue-advances-typed-mapping). Additive beside
	``issue_edges``; auto-registered in SQLModel.metadata via the existing
	``import loom.plan.edges`` in init_db, so create_all builds it (new table, no
	migration). Consumer: loom-issue-advances-carry-thread reads it to map satisfied
	plans to scenarios via the issue they serve, replacing the slug-containment path in
	loom.battery.probe.resolve_scenario. THIS plan writes but does NOT yet consume it."""

	__tablename__ = "issue_advances"

	program_id: str = Field(primary_key=True, index=True)
	issue_id: str = Field(primary_key=True, index=True)
	advances: list[str] = Field(default_factory=list, sa_column=Column(JSON))
	created_ts: float = 0.0


def set_issue_advances(
	session: Session,
	*,
	program_id: str,
	issue_id: str,
	advances: list[str],
	now: Callable[[], float] = time.time,
) -> IssueAdvances:
	"""Idempotent (program_id, issue_id) -> advances upsert keyed by the composite PK:
	replace the stored list or insert a new row. ``now=`` is the injectable clock seam."""
	row = session.get(IssueAdvances, (program_id, issue_id))
	if row is None:
		row = IssueAdvances(
			program_id=program_id, issue_id=issue_id,
			advances=list(advances), created_ts=now(),
		)
	else:
		row.advances = list(advances)
		row.created_ts = now()
	session.add(row)
	session.commit()
	session.refresh(row)
	return row


def get_issue_advances(session: Session, program_id: str, issue_id: str) -> list[str]:
	"""CRUD read — the stored advances list for one issue, or [] when no row exists
	(absence is a true unknown; the loud unmapped/refusal branch is preserved)."""
	row = session.get(IssueAdvances, (program_id, issue_id))
	return list(row.advances) if row is not None else []


class IssueDeclaredConstraints(SQLModel, table=True):
	"""Typed (program_id, issue_id) -> DeclaredConstraints.model_dump() row, written by
	persist_plan beside issue_advances for nodes whose constraints are non-default.
	Additive new table (create_all builds it, no migration). Consumer:
	execute_bindings.runner_launch copies it onto the run's RunBrief."""

	__tablename__ = "issue_declared_constraints"

	program_id: str = Field(primary_key=True, index=True)
	issue_id: str = Field(primary_key=True, index=True)
	constraints: dict = Field(default_factory=dict, sa_column=Column(JSON))
	created_ts: float = 0.0


def set_issue_declared_constraints(
	session: Session,
	*,
	program_id: str,
	issue_id: str,
	constraints: DeclaredConstraints,
	now: Callable[[], float] = time.time,
) -> IssueDeclaredConstraints:
	"""Idempotent (program_id, issue_id) -> constraints upsert keyed by the composite PK,
	modeled on set_issue_advances: replace the stored dump or insert a new row. ``now=``
	is the injectable clock seam."""
	row = session.get(IssueDeclaredConstraints, (program_id, issue_id))
	if row is None:
		row = IssueDeclaredConstraints(
			program_id=program_id, issue_id=issue_id,
			constraints=constraints.model_dump(), created_ts=now(),
		)
	else:
		row.constraints = constraints.model_dump()
		row.created_ts = now()
	session.add(row)
	session.commit()
	session.refresh(row)
	return row


def get_issue_declared_constraints(
	session: Session, program_id: str, issue_id: str
) -> DeclaredConstraints | None:
	"""CRUD read — the node's typed DeclaredConstraints, or None when no row exists (the
	node declared none). No try/except: a malformed row raises ValidationError."""
	row = session.get(IssueDeclaredConstraints, (program_id, issue_id))
	return None if row is None else DeclaredConstraints.model_validate(row.constraints)


class IssuePlanHead(SQLModel, table=True):
	"""(program_id, issue_id) -> the repo head the approved plan was made against (node-plan-head-staleness-report). Written by persist_plan for EVERY persisted node. plan_head None == the plan recorded no head (explicit none). No row == the node predates this change (absent). Additive new table; create_all builds it, no migration."""

	__tablename__ = "issue_plan_head"

	program_id: str = Field(primary_key=True, index=True)
	issue_id: str = Field(primary_key=True, index=True)
	plan_head: str | None = None
	created_ts: float = 0.0


def set_issue_plan_head(
	session: Session,
	*,
	program_id: str,
	issue_id: str,
	plan_head: str | None,
	now: Callable[[], float] = time.time,
) -> IssuePlanHead:
	"""Idempotent (program_id, issue_id) -> plan_head upsert keyed by the composite PK."""
	row = session.get(IssuePlanHead, (program_id, issue_id))
	if row is None:
		row = IssuePlanHead(
			program_id=program_id, issue_id=issue_id,
			plan_head=plan_head, created_ts=now(),
		)
	else:
		row.plan_head = plan_head
		row.created_ts = now()
	session.add(row)
	session.commit()
	session.refresh(row)
	return row


def get_issue_plan_head(
	session: Session, program_id: str, issue_id: str
) -> IssuePlanHead | None:
	return session.get(IssuePlanHead, (program_id, issue_id))  # None == absent row; row.plan_head None == explicit none


def list_program_issue_ids(session: Session, program_id: str) -> list[str]:
	"""CRUD read — every issue id persisted for a program (its ``issue_advances`` rows,
	written per issue by persist_plan at issue-creation time), sorted for deterministic
	output. The scheduler's issue-universe source: an edgeless issue has an
	``issue_advances`` row but no ``issue_edges`` row, so it appears here even when it is
	in no edge."""
	rows = session.exec(
		select(IssueAdvances.issue_id).where(IssueAdvances.program_id == program_id)
	).all()
	return sorted(rows)


class ProgramHold(SQLModel, table=True):
	"""Durable operator-owned hold for one program (loom-program-hold-durable-flag).
	A hold is a database fact, not a commented-out env var. Keyed by program_id (==
	Plane project id); additive beside ``issue_edges``, auto-registered in
	SQLModel.metadata via the existing ``import loom.plan.edges`` in init_db, so
	create_all builds it (new table, no migration). Consumers: the two admission-point
	gates (executor + watchdog) and status surfacing are SIBLING plans that read
	get_hold(); THIS plan only writes/reads via the CLI + typed API and enforces
	nothing."""

	__tablename__ = "program_holds"

	program_id: str = Field(primary_key=True, index=True)
	held: bool = False
	reason: str = ""
	held_at: float = 0.0


def program_exists(session: Session, program_id: str) -> bool:
	"""True iff the program is known to loom — it has an ``issue_edges`` row (the §6.1
	DAG), a persisted issue (``issue_advances``, written per issue by persist_plan), or
	a ``program_source`` row (written for every approved-and-persisted program). The
	CLI's unknown-program guard: a single-issue program has NO edge row, so edges alone
	made ``python -m loom.plan hold/resume`` refuse it as unknown."""
	if session.exec(
		select(IssueEdge).where(IssueEdge.program_id == program_id)
	).first() is not None:
		return True
	if session.exec(
		select(IssueAdvances).where(IssueAdvances.program_id == program_id)
	).first() is not None:
		return True
	return session.get(ProgramSource, program_id) is not None


def set_hold(
	session: Session,
	*,
	program_id: str,
	reason: str,
	now: Callable[[], float] = time.time,
) -> ProgramHold:
	"""Idempotent per-program hold set keyed by program_id: create or flip the row to
	held=True with the operator's VERBATIM reason and the held_at wall-clock stamp
	(binding-declaration doctrine — no model hop restates it). ``now=`` is the
	injectable clock seam."""
	row = session.get(ProgramHold, program_id)
	if row is None:
		row = ProgramHold(program_id=program_id, held=True, reason=reason, held_at=now())
	else:
		row.held = True
		row.reason = reason
		row.held_at = now()
	session.add(row)
	session.commit()
	session.refresh(row)
	return row


def clear_hold(session: Session, program_id: str) -> ProgramHold | None:
	"""Idempotent per-program hold clear: flip held=False (keeping the row) or return
	None when no hold row exists. Resume on a never-held program is a no-op success."""
	row = session.get(ProgramHold, program_id)
	if row is None:
		return None
	row.held = False
	row.reason = ""
	row.held_at = 0.0
	session.add(row)
	session.commit()
	session.refresh(row)
	return row


def get_hold(session: Session, program_id: str) -> ProgramHold | None:
	"""CRUD read — the ProgramHold row when the program is currently held (held=True),
	else None. Consumers treat a missing row and held=False identically (not held)."""
	row = session.get(ProgramHold, program_id)
	if row is not None and row.held:
		return row
	return None


class ProgramHoldRelease(SQLModel, table=True):
	"""Durable append-only attribution record for an operator RELEASE of a held program (release-held-program). One row per release: who released it (actor) and the free-text reason, stamped released_at. Additive beside issue_edges, auto-registered in SQLModel.metadata via the existing `import loom.plan.edges` in init_db, so create_all builds it (new table, no migration)."""

	__tablename__ = "program_hold_releases"

	id: int | None = Field(default=None, primary_key=True)
	program_id: str = Field(index=True)
	actor: str = ""
	reason: str = ""
	released_at: float = 0.0


def release_hold(session: Session, program_id: str, *, actor: str, reason: str, now: Callable[[], float] = time.time) -> ProgramHoldRelease:
	"""Deliberate operator release of ONE held program. Refuses loud (raises ValueError) when reason or actor is empty/whitespace, or when the program is not currently held — a still-valid hold is never swept up and a release always carries attribution. Clears the hold via clear_hold (reusing the existing transition) and writes ONE durable ProgramHoldRelease row keyed by program_id (targeted). now= is the injectable clock seam."""
	if not (reason or "").strip():
		raise ValueError("release requires a non-empty reason")
	if not (actor or "").strip():
		raise ValueError("release requires a non-empty actor")
	if get_hold(session, program_id) is None:
		raise ValueError(f"program {program_id} is not held; nothing to release")
	clear_hold(session, program_id)
	row = ProgramHoldRelease(program_id=program_id, actor=actor, reason=reason, released_at=now())
	session.add(row)
	session.commit()
	session.refresh(row)
	return row


def list_hold_releases(session: Session, program_id: str) -> list[ProgramHoldRelease]:
	"""CRUD read — every release attribution row for a program, oldest first (released_at then id)."""
	rows = session.exec(select(ProgramHoldRelease).where(ProgramHoldRelease.program_id == program_id)).all()
	return sorted(rows, key=lambda r: (r.released_at, r.id or 0))


class ProgramSource(SQLModel, table=True):
	"""Durable per-program record of the brief a program was planned from and its
	target repo, captured at persist time (persist-program-brief-and-target) so a
	running server can advance the program without a human re-supplying a --brief path.
	Keyed by program_id (== Plane project id); additive beside ``issue_edges``,
	auto-registered in SQLModel.metadata via the existing ``import loom.plan.edges`` in
	init_db, so create_all builds it (new table, no migration; existing DBs gain an
	empty table, existing programs read back None). Consumer: the sibling
	approved-unheld-predicate-tick reads get_program_source() off-loop; THIS plan only
	writes it in persist_plan and reads it back in tests."""

	__tablename__ = "program_source"

	program_id: str = Field(primary_key=True, index=True)
	repo: str = ""
	brief_json: str = ""
	created_ts: float = 0.0


def set_program_source(
	session: Session,
	*,
	program_id: str,
	repo: str,
	brief_json: str,
	now: Callable[[], float] = time.time,
) -> ProgramSource:
	"""Idempotent per-program source upsert keyed by program_id: store the target repo
	and the full brief JSON captured at persist time, so a later read needs no
	re-supplied --brief path. ``now=`` is the injectable clock seam."""
	row = session.get(ProgramSource, program_id)
	if row is None:
		row = ProgramSource(
			program_id=program_id, repo=repo, brief_json=brief_json, created_ts=now()
		)
	else:
		row.repo = repo
		row.brief_json = brief_json
		row.created_ts = now()
	session.add(row)
	session.commit()
	session.refresh(row)
	return row


def get_program_source(session: Session, program_id: str) -> ProgramSource | None:
	"""CRUD read — the ProgramSource row for a program, or None when none was persisted
	(absence is a true unknown; programs predating this field read back None, never
	crash)."""
	return session.get(ProgramSource, program_id)


def list_program_sources(session: Session) -> list[ProgramSource]:
	"""CRUD read — every persisted ProgramSource (one row per approved-and-persisted
	program), ordered by program_id for deterministic iteration. The server tick's
	self-selection source: a program has a ProgramSource iff persist_plan wrote it for an
	approved plan."""
	return list(
		session.exec(select(ProgramSource).order_by(ProgramSource.program_id)).all()
	)


def program_advance_ready(session: Session, program_id: str) -> bool:
	"""First-class advance predicate: True iff the program is APPROVED (a durable
	ProgramSource row exists) AND not currently held (get_hold returns None). False
	for unapproved, held, or both. Exact field checks, never string matching."""
	if get_program_source(session, program_id) is None:
		return False
	return get_hold(session, program_id) is None


class ProgramHalt(SQLModel, table=True):
	"""Durable program halt (program-durable-halt, PROGRAM_DURABLE_HALT). A halt —
	a HIGH-severity run failure or a failed node that has unfinished dependents —
	is a DATABASE FACT consulted before admission, never re-derived per pass
	(2026-09-09 06:24-06:41: five superseded programs were re-admitted after a
	scheduler change). One row per (program_id, halt_issue): the program is halted
	while ANY row is halted. ONLY the operator clears it — ``python -m loom.plan
	resume`` flips every row to halted=False and stamps ``acknowledged_at``. The one
	machinery acknowledgement is narrow and typed: the reconciler releases a halt
	whose OWN evidence run it reclassified as a substrate-limit pause (the halt was
	never a work failure — reconciler._release_program_halt, typed
	program_halt_released); it acknowledges the row (keeping reason + evidence), it
	never deletes it, and it never touches a halt latched on another run. An
	acknowledged issue re-halts the program only when a NEW run of it fails after
	the acknowledgement. Additive beside ``issue_edges``, auto-registered in
	SQLModel.metadata via the existing ``import loom.plan.edges`` in init_db, so
	create_all builds it (new table, no migration)."""

	__tablename__ = "program_halts"

	program_id: str = Field(primary_key=True, index=True)
	halt_issue: str = Field(primary_key=True)
	halted: bool = False
	reason: str = ""
	halted_at: float = 0.0
	acknowledged_at: float = 0.0
	evidence_run_id: str = ""  # the failed/cancelled run the halt latched on ("" = node-only)
	# The consult (halted_skip) emits ONE program_halted_skip per halt epoch, not one
	# per idle tick: a halt stands until an operator resumes, and the loop consults it
	# every 30s (server liveness beat), so a per-tick event is a ledger flood that
	# degrades every other ledger reader. Set when the skip is reported, cleared
	# whenever the row is (re-)halted or acknowledged.
	skip_reported: bool = False


def record_halt(
	session: Session,
	*,
	program_id: str,
	reason: str,
	halt_issue: str,
	failed_at: float = 0.0,
	evidence_run_id: str = "",
	now: Callable[[], float] = time.time,
) -> tuple[ProgramHalt, bool]:
	"""Idempotent halt write keyed by (program_id, halt_issue). Returns (row, created):
	created is True for a NEW halting issue, and for an ACKNOWLEDGED issue whose
	failure evidence (``failed_at`` — the failing run's terminal time) is newer than
	the acknowledgement (the operator acknowledged an earlier failure; this is a new
	one). A row still halted, or acknowledged after ``failed_at``, is returned
	unchanged whatever ``reason`` the caller derived this pass (the same failed
	issue reaches the halt from more than one rule). ``now=`` is the injectable
	clock seam."""
	row = session.get(ProgramHalt, (program_id, halt_issue))
	if row is not None:
		if row.halted or failed_at <= row.acknowledged_at:
			return row, False
		row.halted = True
		row.reason = reason
		row.halted_at = now()
		row.evidence_run_id = evidence_run_id
		# skip_reported needs no reset here: a row only reaches the re-arm branch
		# through an ACKNOWLEDGEMENT (clear_halt or the reconciler's release), and both
		# clear the latch — acknowledgement is the sole reset point.
	else:
		row = ProgramHalt(program_id=program_id, halt_issue=halt_issue, halted=True,
						  reason=reason, halted_at=now(), evidence_run_id=evidence_run_id)
	session.add(row)
	session.commit()
	session.refresh(row)
	return row, True


def clear_halt(
	session: Session,
	program_id: str,
	*,
	pre_acknowledge: Iterable[str] = (),
	pre_ack_reason: str = "",
	now: Callable[[], float] = time.time,
) -> list[ProgramHalt]:
	"""The operator's acknowledgement, in ONE transaction: flip EVERY halted row of
	the program to halted=False and stamp acknowledged_at, keeping the rows (reason
	+ halt_issue) so record_halt recognises the acknowledged issues; and stamp the
	same acknowledgement epoch on every ``pre_acknowledge`` issue that has no halt
	row yet (a failed blocker that WOULD halt the program on its first tick after
	the resume). A pre-acknowledged row is written acknowledged — never halted-then-
	cleared — so an interrupted resume can never leave a halt the operator did not
	cause, and an existing row keeps its original ``reason`` (halt provenance is not
	overwritten by the acknowledgement). Returns the rows that were HALTED (empty
	when the program was not halted — resume on a never-halted program is a no-op
	success)."""
	rows = list(session.exec(
		select(ProgramHalt).where(ProgramHalt.program_id == program_id,
								  ProgramHalt.halted == True)
	).all())
	stamp = now()
	touched = list(rows)
	for row in rows:
		row.halted = False
		row.acknowledged_at = stamp
		row.skip_reported = False
		session.add(row)
	# de-duped, first-occurrence order preserved: one row per id whatever the caller
	# passes (the CLI passes a set difference; a future caller need not).
	for halt_issue in dict.fromkeys(pre_acknowledge):
		row = session.get(ProgramHalt, (program_id, halt_issue))
		if row is None:
			row = ProgramHalt(program_id=program_id, halt_issue=halt_issue, halted=False,
							  reason=pre_ack_reason, acknowledged_at=stamp)
			session.add(row)
			touched.append(row)
		elif not row.halted:  # keep the original reason; move the epoch forward
			row.acknowledged_at = stamp
			session.add(row)
			touched.append(row)
	if touched:
		session.commit()
		for row in touched:
			session.refresh(row)
	return rows


def mark_skip_reported(session: Session, program_id: str) -> None:
	"""Latch skip_reported on every halted row of the program — the consult reports
	one program_halted_skip per halt epoch (see ProgramHalt.skip_reported)."""
	rows = session.exec(
		select(ProgramHalt).where(ProgramHalt.program_id == program_id,
								  ProgramHalt.halted == True)
	).all()
	changed = [r for r in rows if not r.skip_reported]
	for row in changed:
		row.skip_reported = True
		session.add(row)
	if changed:
		session.commit()


def get_halt(session: Session, program_id: str) -> ProgramHalt | None:
	"""CRUD read — the EARLIEST halted row of the program (halted_at, then
	halt_issue order), or None when no row is halted. Acknowledged rows
	(halted=False) read as not halted."""
	rows = session.exec(
		select(ProgramHalt).where(ProgramHalt.program_id == program_id,
								  ProgramHalt.halted == True)
	).all()
	if not rows:
		return None
	return min(rows, key=lambda r: (r.halted_at, r.halt_issue))


def list_halts(session: Session, program_id: str) -> list[ProgramHalt]:
	"""CRUD read — every halt row of the program (halted and acknowledged), in
	halt_issue order, for the consult/status/resume surfaces."""
	rows = session.exec(
		select(ProgramHalt).where(ProgramHalt.program_id == program_id)
	).all()
	return sorted(rows, key=lambda r: r.halt_issue)
