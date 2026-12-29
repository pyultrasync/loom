"""§6.5 deterministic admission scheduler (PROGRAM-PLANNER-SPEC.md §6.5, B49c stage 5).

Pure DECISION layer over the shipped launch-ready projection: ``next_admissible``
returns the program's issue ids that may be launched NOW — the ``launch_ready``
output (topological layer order preserved) minus issues already running, capped so
the count of currently-running issues stays under ``max_parallel``, and gated by an
injectable ``budget_check`` (the P5 envelope hook, default always-true). The
scheduler ONLY decides; the existing runner machinery executes — no ``run_agent``,
no run-spawning, no model calls anywhere in this module.

"Running" is the Plane ``started`` state group: loom stores no per-issue run-state in
its own DB (Plane owns work state — DESIGN hard rule; ``runs`` carries no program/
issue linkage), so ``started`` is the sole in-progress marker. "Done" is
``completed``, mirroring projection.py. "Cancelled" (the group the executor writes a
FAILED node into) is never admitted: it is held with reason ``"cancelled"`` — an
admitted cancelled issue would relaunch a failed node every tick. All DB and Plane reads happen INSIDE the
functions on the passed-in ``engine``/``plane_client`` seams: importing this module
does ZERO database work (import-smoke gate — contract amendment 2026-08-05), and the
dry-run CLI (``python -m loom.plan.scheduler <program_id>``) builds its engine and
client inside ``main`` only.
"""

from __future__ import annotations

import sys
from collections import defaultdict
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field
from sqlmodel import Session

from loom.board_backend import BoardBackendRefused, build_board, resolve_board_backend
from loom.config import load_env
from loom.core.events import EventLedger, event_scheduler_empty_universe
from loom.plan.edges import list_edges, list_program_issue_ids
from loom.plan.projection import launch_ready

_DONE_GROUP = "completed"  # Plane state group that retires/satisfies an issue (schemas)
_RUNNING_GROUP = "started"  # Plane state group marking an in-progress (running) issue
_CANCELLED_GROUP = "cancelled"  # Plane state group of a withdrawn/failed issue — never admitted
_BLOCKS = "blocks"  # only "blocks" edges impose a dependency (edges.IssueEdge.kind)
SCHEDULER_RUN_ID = "program-scheduler"  # run_id on the dry-run CLI's board-resolution events


def _always_true() -> bool:
    """Default budget hook — the P5 envelope is not implemented in this slice."""
    return True


class HeldIssue(BaseModel):
    """One non-admitted issue plus its one-line hold reason (never a prose marker)."""

    model_config = ConfigDict(extra="forbid")

    issue_id: str
    reason: str


class AdmissionDecision(BaseModel):
    """Typed admission outcome: the admitted ids (launch order) + the held issues."""

    model_config = ConfigDict(extra="forbid")

    admitted: list[str] = Field(default_factory=list)
    held: list[HeldIssue] = Field(default_factory=list)


def decide(
    engine,
    program_id: str,
    plane_client,
    project_id: str,
    *,
    max_parallel: int,
    budget_check=_always_true,
    ledger=None,
) -> AdmissionDecision:
    """Compute the admission decision for one program. Reads the program's edges
    (``issue_edges``) and every referenced issue's current Plane state through the
    injected seams, then:

    * ``budget_check()`` falsy → admit nothing; every not-done, not-running issue is
      held with reason ``"budget"`` (the P5 envelope holds the whole program).
    * otherwise admit the ``launch_ready`` ids (topological layer order) that are not
      already running, up to ``max_parallel - running_count`` free slots; ready ids
      past the cap are held ``"parallel cap"`` and blocked ids are held
      ``"blocked-by <unsatisfied blocker ids>"``.
    * an issue in the Plane ``cancelled`` group is NEVER admitted (budget or not): it
      is held with reason ``"cancelled"``; as a blocker it stays unsatisfied.

    Pure decision code — no writes, no run-spawning, no model calls."""
    with Session(engine) as session:
        edges = list_edges(session, program_id)
        persisted = list_program_issue_ids(session, program_id)
    universe = sorted(
        {n for e in edges for n in (e.from_issue_id, e.to_issue_id)} | set(persisted)
    )
    if not universe:
        if ledger is not None:
            ledger.append(
                kind=event_scheduler_empty_universe,
                run_id=program_id,
                plan_slug=program_id,
                detail={"program_id": program_id},
            )
        return AdmissionDecision(admitted=[], held=[])
    states = plane_client.list_states(project_id).results
    group_of = {s.id: s.group for s in states}
    issue_group = {
        i: group_of.get(plane_client.get_issue(project_id, i).state) for i in universe
    }
    done = {i for i in universe if issue_group[i] == _DONE_GROUP}
    running = {i for i in universe if issue_group[i] == _RUNNING_GROUP}
    cancelled = {i for i in universe if issue_group[i] == _CANCELLED_GROUP}

    if not budget_check():
        held = [
            HeldIssue(issue_id=i, reason="cancelled" if i in cancelled else "budget")
            for i in universe
            if i not in done and i not in running
        ]
        return AdmissionDecision(admitted=[], held=held)

    ready = launch_ready(engine, program_id, plane_client, project_id)
    launchable = [i for i in ready if i not in running and i not in cancelled]
    slots = max(0, max_parallel - len(running))
    admitted = launchable[:slots]
    held = [HeldIssue(issue_id=i, reason="parallel cap") for i in launchable[slots:]]
    held.extend(HeldIssue(issue_id=i, reason="cancelled") for i in sorted(cancelled))

    blockers_of: dict[str, list[str]] = defaultdict(list)
    for e in edges:
        if e.kind == _BLOCKS:
            blockers_of[e.to_issue_id].append(e.from_issue_id)
    ready_set = set(ready)
    for i in universe:
        if i in done or i in running or i in ready_set or i in cancelled:
            continue
        unsat = sorted(b for b in blockers_of.get(i, ()) if b not in done)
        held.append(HeldIssue(issue_id=i, reason=f"blocked-by {', '.join(unsat)}"))
    return AdmissionDecision(admitted=admitted, held=held)


def next_admissible(
    engine,
    program_id: str,
    plane_client,
    project_id: str,
    *,
    max_parallel: int,
    budget_check=_always_true,
    ledger=None,
) -> list[str]:
    """The launchable-NOW issue ids for one program — ``decide(...).admitted``.
    ``launch_ready`` output filtered by running-count < ``max_parallel`` and a truthy
    ``budget_check()`` (default always-true), topological layer order preserved."""
    return decide(
        engine,
        program_id,
        plane_client,
        project_id,
        max_parallel=max_parallel,
        budget_check=budget_check,
        ledger=ledger,
    ).admitted


def main(argv: list[str] | None = None, *, engine=None, plane_client=None, out=None) -> int:
    """Dry-run CLI: ``python -m loom.plan.scheduler <program_id>`` prints the
    admission decision (admitted ids + a one-line hold reason per held issue) and
    spawns NOTHING. The Plane project id IS the program_id (persist.py), so the one
    positional arg doubles as project_id. Engine and client are built HERE (never at
    import) so the import-smoke gate stays green."""
    argv = sys.argv[1:] if argv is None else argv
    out = out or sys.stdout
    if len(argv) != 1:
        print("usage: python -m loom.plan.scheduler <program_id>", file=sys.stderr)
        return 2
    program_id = argv[0]
    load_env()  # entrypoint-only .env load (config() itself is env-pure)
    from loom.config import config
    from loom.storage import make_engine

    cfg = config()
    if engine is None:
        engine = make_engine(cfg.database_url)
    ledger = EventLedger(Path(cfg.graph_checkpoint_path).parent / "events.jsonl")
    if plane_client is None:
        try:
            backend = resolve_board_backend(cfg.board_backend, ledger,
                                            run_id=SCHEDULER_RUN_ID)
        except BoardBackendRefused as exc:
            print(f"scheduler refused: {exc}", file=sys.stderr)
            return 1
        plane_client = build_board(backend, engine)
    max_parallel = cfg.max_parallel_agents
    decision = decide(
        engine, program_id, plane_client, program_id, max_parallel=max_parallel,
        ledger=ledger,
    )
    print(
        f"program {program_id}: {len(decision.admitted)} admissible "
        f"(max_parallel={max_parallel})",
        file=out,
    )
    for issue_id in decision.admitted:
        print(f"  admit  {issue_id}", file=out)
    for h in decision.held:
        print(f"  hold   {h.issue_id}  {h.reason}", file=out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
