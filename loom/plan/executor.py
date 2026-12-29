"""B58 executor core — deterministic scheduler->runner bridge (DESIGN §0 pillar 1).

Turns a persisted, approved ProgramPlan into executed runs: ask
loom.plan.scheduler for the ready set (DEPS_REQUIRE_SUCCESS holds already —
projection.launch_ready counts ONLY the "completed" Plane group as satisfying a
blocker, so a FAILED blocker written to the "cancelled" group never unblocks its
dependents), launch one run per ready issue via the injected ``launch`` seam,
write the terminal outcome back to the Plane issue state (success->"Done",
failure->"Cancelled"), re-ask, and on a HIGH-severity failure HALT + escalate
through the injected ``escalate`` seam — never a silent stop.

Pure DECISION+DRIVE layer: no run_agent, no model calls, no waits. ``launch`` is
the ONLY execution boundary (TRAPS production-assembly: the fake replaces only
the runner, never this driver). The production binding of the EXISTING run-launch
surface (loom.server.runs.create_run + GRAPH_RUN_ARGV + Runner.submit, then poll
the run row to a terminal via injectable sleep/monotonic) plugs into ``launch``;
that LIVE wiring is the follow-up run-launch adapter, not this slice.
"""
from __future__ import annotations

import time
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field
from sqlmodel import Session, select

from loom.config import config
from loom.core.events import (
    REQUEUE_ELIGIBLE_CLASSES,
    event_blocker_halted_dependents,
    event_program_halt_deferred,
    event_program_halt_recorded,
    event_program_halted_skip,
    event_program_node_resumed,
    event_program_node_skipped_verified,
    event_program_resume_from_verified,
    event_program_tick_skip_launched,
    event_program_tick_skip_live_run,
)
from loom.plan.edges import (
    DONE_WRITEBACK_WRITTEN,
    TERMINAL_NODE_STATUSES,
    Edge,
    get_halt,
    list_edges,
    list_halts,
    list_program_nodes,
    mark_skip_reported,
    record_done_writeback,
    record_halt,
    upsert_program_node,
)
from loom.plan.scheduler import next_admissible
from loom.plan.work_relaunch import relaunch_after_first_work_failure
from loom.plane.schemas import IssueUpdate, PlaneAPIError
from loom.programs import regression_gate
from loom.storage import Run, RunStatus

_SUCCESS_STATE = "Done"      # Plane-seeded completed-group terminal (mapping.SEEDED_STATES)
_FAILED_STATE = "Cancelled"  # Plane-seeded cancelled-group terminal (mapping.SEEDED_STATES)


# --- B58 program-DAG node-status vocabulary: pinned ONCE, derived, never invented ---
NodeStatus = Literal["ready", "running", "succeeded", "failed", "blocked", "paused"]
"""The complete program-DAG node-status vocabulary (exactly six values):

* ``ready``     - not yet launched and no transitive blocker has failed (a root
  whose blockers are satisfied, or a node still waiting on in-progress blockers).
* ``running``   - a run is in progress.
* ``succeeded`` - the run completed successfully.
* ``failed``    - the run completed with a failure.
* ``blocked``   - a transitive blocker failed, so this node can never run.
"""
READY: NodeStatus = "ready"
RUNNING: NodeStatus = "running"
SUCCEEDED: NodeStatus = "succeeded"
FAILED: NodeStatus = "failed"
BLOCKED: NodeStatus = "blocked"
PAUSED: NodeStatus = "paused"  # B58: budget (quota) pause — blocked-pending-operator, a RESOURCE-class hold, distinct from failed/running
NODE_STATUSES: tuple[NodeStatus, ...] = (READY, RUNNING, SUCCEEDED, FAILED, BLOCKED, PAUSED)


class LaunchOutcome(BaseModel):
    """Terminal outcome of ONE issue's run — the launch seam's return. ``severity``
    uses the shipped HIGH/MEDIUM/LOW vocabulary (contracts.ReviewFinding)."""

    model_config = ConfigDict(extra="forbid")

    issue_id: str
    success: bool
    severity: Literal["HIGH", "MEDIUM", "LOW"] = "LOW"
    detail: str = ""
    run_id: str = ""  # B61: launch-seam run id, threaded to ledger/writeback (traceability)
    paused: bool = False  # B58: run hit the budget (quota) cap — a RESOURCE-class hold, not a terminal outcome


class ExecutionResult(BaseModel):
    """Typed program-drive outcome — never a prose marker (hard rule)."""

    model_config = ConfigDict(extra="forbid")

    program_id: str
    launched: list[str] = Field(default_factory=list)
    succeeded: list[str] = Field(default_factory=list)
    failed: list[str] = Field(default_factory=list)
    halted: bool = False
    halt_issue: str | None = None
    escalated: bool = False
    paused: list[str] = Field(default_factory=list)  # B58: issues held budget-paused (blocked-pending-operator)

    @property
    def success(self) -> bool:
        """Succeeded iff driven to exhaustion with no failed issue, no halt, and
        no budget-paused (held) node."""
        return not self.halted and not self.failed and not self.paused


class Launch(Protocol):
    def __call__(self, issue_id: str, name: str, brief_html: str) -> LaunchOutcome: ...


class Escalate(Protocol):
    def __call__(self, outcome: LaunchOutcome) -> None: ...


def _terminal_state_id(plane_client, project_id: str, *, success: bool) -> str:
    """Resolve the write-back state UUID by exact name (SEEDED_STATES): "Done" for
    success, "Cancelled" for failure. Fail LOUD if absent — an unmapped terminal
    is never silently treated as pending forever (risk note; Plane owns state)."""
    want = _SUCCESS_STATE if success else _FAILED_STATE
    for s in plane_client.list_states(project_id).results:
        if s.name == want:
            return s.id
    raise ValueError(f"program {project_id}: no terminal state named {want!r}")


def _run_delivery_ref(engine, run_id: str) -> str:
    """The merged PR reference recorded on the launched run of record at ship
    (Run.delivery_ref), or "" when there is no run_id or no such run — the node then
    carries an empty deliverable exactly as before (nothing delivered)."""
    if not run_id:
        return ""
    with Session(engine) as session:
        row = session.get(Run, run_id)
        return row.delivery_ref if row is not None else ""


def _stamp_node(engine, program_id: str, issue_id: str, need: str,
                status: RunStatus, pr_url: str = "") -> None:
    """B61 observability write: upsert this issue's program_nodes row with a pinned
    RunStatus VALUE (never a free string), keyed (program_id, issue_id) so repeated
    transitions update the one row. Side-effect only — never alters run disposition.
    ``pr_url`` carries the delivered run's Run.delivery_ref at the success writeback;
    default "" keeps every non-success stamp byte-identical."""
    with Session(engine) as session:
        upsert_program_node(
            session, program_id=program_id, issue_id=issue_id,
            need=need, status=status.value, pr_url=pr_url,
        )


def write_back_node_done(engine, plane_client, program_id: str, project_id: str,
                         issue_id: str, need: str, run_id: str) -> None:
    """THE completed-group ('Done') write, shared by both drivers and the reconciler's
    write-back: board state, then the program_nodes mirror, then the durable per-run
    confirmation. Safe to repeat: the same state is written and no comment is posted.
    Strict: a board error propagates before anything local is recorded."""
    state_id = _terminal_state_id(plane_client, project_id, success=True)
    plane_client.update_issue(project_id, issue_id, IssueUpdate(state=state_id))
    _stamp_node(engine, program_id, issue_id, need, RunStatus.done,
                pr_url=_run_delivery_ref(engine, run_id))
    if run_id:  # a launch seam without a run has nothing to confirm
        with Session(engine) as session:
            record_done_writeback(session, run_id=run_id, program_id=program_id,
                                  issue_id=issue_id, outcome=DONE_WRITEBACK_WRITTEN)


def _stamp_remaining_blocked(engine, program_id: str, launched: list[str]) -> None:
    """On halt, upsert a ``queued`` row for every edge-universe issue not launched so
    the unchanged read_dag derives its READY/BLOCKED (failed-ancestor) status at
    render — the halt path leaves no edge node without a row."""
    with Session(engine) as session:
        edges = list_edges(session, program_id)
        terminal = ({n.issue_id for n in list_program_nodes(session, program_id)
                     if n.status in TERMINAL_NODE_STATUSES}
                    if config().program_durable_halt else set())
    universe = {n for e in edges for n in (e.from_issue_id, e.to_issue_id)}
    # program-durable-halt: a TERMINAL row (done/failed/cancelled) is never downgraded
    # to queued — the durable halt predicate reads program_nodes.status, and clobbering
    # a failed row from an earlier process would erase the very fact the halt derives
    # from. Knob off the set is empty: byte-identical prior behavior.
    for issue_id in sorted(universe - set(launched) - terminal):
        _stamp_node(engine, program_id, issue_id, "", RunStatus.queued)


# program-durable-halt reason vocabulary (exact strings, never free text).
HALT_HIGH_SEVERITY = "high_severity_failure"
HALT_FAILED_NODE_WITH_DEPENDENTS = "failed_node_with_dependents"
HALT_FAILED_NODE = "failed_node"  # a failed node with no unfinished dependent
HALT_ACKNOWLEDGED_AT_RESUME = "acknowledged_at_resume"  # pre-acknowledged failed node
HALT_SCENARIO_REGRESSION = "scenario_regression"  # a previously-green acceptance scenario regressed after an issue


# The launch seam reports BOTH terminal failure statuses as HIGH failures
# (execute_bindings._TERMINAL_FAILURE); a halt's run evidence is the same set.
_FAILED_RUN_STATUSES = (RunStatus.failed, RunStatus.cancelled)


def _run_failure_class(session_engine, program_id: str, issue_id: str,
                       run_id: str | None = None) -> str | None:
    """The failure_class of the launched run of record (``run_id`` when the launch
    seam named it) else of the latest failed/cancelled run bound to the node, or
    None (no run of record — a launch seam without a run, e.g. execute fakes). A
    CANCELLED run has no failure class of its own: an operator cancel is never a
    transient the reconciler will requeue (a stale class left from an earlier
    requeue does not make it one)."""
    with Session(session_engine) as session:
        row = session.get(Run, run_id) if run_id else None
        if row is None:
            rows = session.exec(
                select(Run).where(Run.program_id == program_id, Run.plane_issue_id == issue_id,
                                  Run.status.in_(_FAILED_RUN_STATUSES)).order_by(Run.updated_ts)
            ).all()
            row = rows[-1] if rows else None
        if row is None or row.status == RunStatus.cancelled:
            return None
        return row.failure_class


def _reconciler_owns(session_engine, program_id: str, issue_id: str,
                     run_id: str | None = None) -> bool:
    """True iff the reconciler will still act on this node's failure: the stored run's
    class is one its bounded REQUEUE accepts (events.REQUEUE_ELIGIBLE_CLASSES —
    transient/environment) AND that requeue's ceiling is not yet exhausted.

    Both halves matter, and both were learned from zombies. The class set is the
    requeue's, not every class the reconciler nominally owns: the resource path acts on the
    resource_paused STATUS, so a row stored `failed` with class `resource` (what
    graph_main writes for a transport/network failure) is requeued by nobody and its
    attempts counter never moves. The ceiling matters because the requeue pass GIVES UP
    at attempts >= REQUEUE_MAX_ATTEMPTS and leaves the row failed/transient forever. In
    either case a class-only test defers the halt of a node nothing will ever retry — a
    program that keeps admitting its siblings with no stored stop (the #384 class)."""
    with Session(session_engine) as session:
        row = session.get(Run, run_id) if run_id else None
        if row is None:
            rows = session.exec(
                select(Run).where(Run.program_id == program_id, Run.plane_issue_id == issue_id,
                                  Run.status.in_(_FAILED_RUN_STATUSES)).order_by(Run.updated_ts)
            ).all()
            row = rows[-1] if rows else None
        if row is None or row.status == RunStatus.cancelled:
            return False
        if row.failure_class not in REQUEUE_ELIGIBLE_CLASSES:
            return False  # nothing requeues a stored-failed row of any other class
        return (row.attempts or 0) < config().requeue_max_attempts


def failure_evidence(session: Session, program_id: str, issue_id: str,
                     *, now: float | None = None) -> tuple[float, str]:
    """The failure evidence for (program, issue): (epoch, run_id) of the latest
    failed-or-cancelled run row bound to the node — its terminal updated_ts — or
    (0.0, "") when there is no run of record (a node stamped failed by a fake
    launch) OR the row is dated in the future (clock skew / a hand-edited row):
    such evidence never re-arms an acknowledged halt (it would re-arm on every
    pass), while a NEW real failure carries a real timestamp."""
    rows = session.exec(
        select(Run).where(Run.program_id == program_id, Run.plane_issue_id == issue_id,
                          Run.status.in_(_FAILED_RUN_STATUSES)).order_by(Run.updated_ts)
    ).all()
    if not rows:
        return 0.0, ""
    ts = float(rows[-1].updated_ts or 0.0)
    if ts > (time.time() if now is None else now):
        return 0.0, rows[-1].run_id
    return ts, rows[-1].run_id


def halting_blockers(engine, program_id: str) -> list[str]:
    """program-durable-halt, DERIVED FROM DURABLE STATE (not from an in-process launch
    outcome): the issues of the program whose ``program_nodes`` row is FAILED, that
    have no LIVE run, and whose failure class the reconciler does not own — i.e.
    every node the machinery will never re-admit on its own. Sorted, deterministic.

    This is the predicate that closes the #384 class: a program that failed in an
    EARLIER process (or whose node row was stamped failed off the executor loop, e.g.
    by the DAG panel refresh) carries no in-process outcome for the tick to halt on,
    which is exactly the population the 2026-09-09 scheduler change re-admitted. Both
    the tick (which records the halts) and ``python -m loom.plan resume`` (which
    pre-acknowledges them) read THIS function, so the two can never disagree about
    which failed nodes halt."""
    with Session(engine) as session:
        failed = sorted(n.issue_id for n in list_program_nodes(session, program_id)
                        if n.status == RunStatus.failed.value)
    return [issue_id for issue_id in failed
            if live_run_for_node(engine, program_id, issue_id) is None
            and not _reconciler_owns(engine, program_id, issue_id)]


def _record_halt(engine, program_id: str, reason: str, halt_issues: list[str],
                 ledger, *, failed_at: float | None = None,
                 evidence_run_id: str = "",
                 now: Callable[[], float] = time.time) -> None:
    """program-durable-halt (PROGRAM_DURABLE_HALT): persist one program_halts row per
    NEW halting issue and emit program_halt_recorded once per row created (or
    re-armed: an acknowledged issue whose failure evidence post-dates the
    acknowledgement). ``failed_at`` is that evidence: the HIGH paths pass the
    launch's own terminal time (a launch that just returned failed IS a new
    failure); the failed-node-with-dependents rule derives it from the runs table
    (the latest failed/cancelled run of the node; the nodes mirror's updated_ts is
    bumped every poll and is never used). An issue still halted, or acknowledged
    after its evidence, is left untouched (no re-halt, no event), whatever rule
    derived it this pass. Knob off -> nothing written."""
    if not config().program_durable_halt:
        return
    for halt_issue in halt_issues:
        with Session(engine) as session:
            evidence_ts, evidence_run = failure_evidence(session, program_id, halt_issue,
                                                         now=now())  # injected clock
            row, created = record_halt(
                session, program_id=program_id, reason=reason, halt_issue=halt_issue,
                failed_at=failed_at if failed_at is not None else evidence_ts,
                evidence_run_id=evidence_run_id or evidence_run, now=now)
        if created and ledger is not None:
            ledger.append(
                kind=event_program_halt_recorded, run_id=halt_issue or program_id,
                plan_slug=program_id,
                detail={"program_id": program_id, "reason": row.reason,
                        "halt_issue": row.halt_issue},
            )


def halted_skip(engine, program_id: str, ledger, *, caller: str) -> ExecutionResult | None:
    """program-durable-halt consult: when the knob is on and a program_halts row
    says halted, emit program_halted_skip and return the typed halted
    ExecutionResult the caller returns WITHOUT admitting any issue. The machinery
    never un-halts here — only `python -m loom.plan resume` does. None when not
    halted or the knob is off (byte-identical prior behavior).

    The event fires ONCE PER HALT EPOCH (ProgramHalt.skip_reported), not once per
    consult: a halt stands until the operator resumes while the server loop consults
    it every liveness beat, so a per-tick event would add ~3k lines/day to
    events.jsonl per halted program and slow every other ledger reader. The skip is
    still never silent — the epoch's first consult reports it, a re-halt reports
    again, and EVERY consult returns the typed halted result its caller surfaces
    (the CLI prints it; the idle driver reports reason=halted)."""
    if not config().program_durable_halt:
        return None
    with Session(engine) as session:
        row = get_halt(session, program_id)
        if row is None:
            return None
        # Read every attribute BEFORE any commit: mark_skip_reported commits, which
        # expires the loaded instance, and the session closes with this block.
        halt_issue, reason, halted_at = row.halt_issue, row.reason, row.halted_at
        reported = row.skip_reported
        halted = [r.halt_issue for r in list_halts(session, program_id) if r.halted]
    if ledger is not None and not reported:
        # Append FIRST, latch second: a crash between the two costs one duplicate
        # event; the reverse order costs the halt's ONLY ledger trace.
        ledger.append(
            kind=event_program_halted_skip, run_id=program_id, plan_slug=program_id,
            detail={"program_id": program_id, "reason": reason,
                    "halt_issue": halt_issue, "halted_at": halted_at,
                    "halted_issues": halted, "caller": caller},
        )
        with Session(engine) as session:
            mark_skip_reported(session, program_id)
    return ExecutionResult(program_id=program_id, halted=True, halt_issue=halt_issue)


def record_derived_halts(engine, program_id: str, ledger,
                         now: Callable[[], float] = time.time) -> list[str]:
    """Record a durable halt row for every ``halting_blockers`` issue of the program,
    with the reason that says whether the failed node also strands dependents
    (HALT_FAILED_NODE_WITH_DEPENDENTS) or not (HALT_FAILED_NODE) — but ONLY while the
    program still has unfinished work: a failed node in an otherwise finished program
    strands nothing, and a halt exists to stop admission. Idempotent — record_halt
    leaves a standing or already-acknowledged row untouched — so both drivers
    (program_tick and execute_program) can call it every pass. Returns the blocker ids
    considered. Knob off: nothing read, nothing written."""
    if not config().program_durable_halt:
        return []
    blockers = halting_blockers(engine, program_id)
    if not blockers:
        return []
    from loom.plan.persist import unfinished_issue_ids  # persist imports executor

    with Session(engine) as session:
        unfinished = unfinished_issue_ids(session, program_id)
        edges = list_edges(session, program_id)
    if not unfinished:
        # Nothing left to admit: a failed node in a program whose every other issue
        # is finished strands no work, so RE-DERIVING a halt for it would only make a
        # finished program report HALTED forever. This gate is the derived path's
        # alone — a HIGH failure the launch seam just reported is fresh evidence and
        # records unconditionally, because admission is decided from PLANE state,
        # which can disagree with the node mirror (a failed Plane write-back leaves an
        # admissible issue behind a "finished" row).
        return []
    succ: dict[str, list[str]] = {}
    for edge in edges:
        if edge.kind == "blocks":
            succ.setdefault(edge.from_issue_id, []).append(edge.to_issue_id)
    universe = {n for e in edges for n in (e.from_issue_id, e.to_issue_id)}
    for blocker in blockers:
        stranded = _transitive_dependents(blocker, universe, succ) & unfinished
        _record_halt(engine, program_id,
                     HALT_FAILED_NODE_WITH_DEPENDENTS if stranded else HALT_FAILED_NODE,
                     [blocker], ledger, now=now)
    return blockers


def execute_program(
    engine,
    plane_client,
    program_id: str,
    *,
    launch: Launch,
    escalate: Escalate,
    project_id: str | None = None,
    max_parallel: int = 1,
    ledger=None,
) -> ExecutionResult:
    """Drive one persisted program to completion or HIGH-failure halt. project_id
    defaults to program_id (the created Plane project id IS the program_id —
    persist.py). Deterministic: no waits/model calls; ``launch`` is the sole
    execution seam. Re-asks the scheduler after every terminal outcome; the
    ``launched`` set + Plane writeback guarantee no issue launches twice."""
    project_id = project_id or program_id
    # A standing halt short-circuits (no derivation, no scans); otherwise a failure
    # from an EARLIER process — which has no in-process outcome to halt on — is derived
    # BEFORE the scheduler is asked, else this driver re-launches the failed node and
    # the program reports success (#384, through the execute CLI). Same shape as
    # program_tick_drive: consult, derive, consult.
    skip = halted_skip(engine, program_id, ledger, caller="execute_program")
    if skip is None and record_derived_halts(engine, program_id, ledger):
        skip = halted_skip(engine, program_id, ledger, caller="execute_program")
    if skip is not None:
        return skip
    launched: list[str] = []
    succeeded: list[str] = []
    failed: list[str] = []
    paused: list[str] = []
    live_owned: list[str] = []
    halted = False
    halt_issue: str | None = None
    halt_run_id: str | None = None
    escalated = False

    while True:
        ready = next_admissible(
            engine, program_id, plane_client, project_id, max_parallel=max_parallel
        )
        pending = [i for i in ready if i not in launched and i not in live_owned]
        if not pending:
            break
        issue_id = pending[0]
        # execute-program-live-run-guard: consult the runs table BEFORE launching — the
        # same durable ownership fact program_tick_drive checks (live_run_for_node). A
        # node whose run is already live (LIVE_RUN_STATUSES: running/resuming/...) is
        # OWNED by the reconciler/runner; a concurrent hand execute must never start a
        # second run beside it (the 2026-09-07 19:42 double-launch class). Record it in
        # live_owned (excluded from re-selection and from _stamp_remaining_blocked so its
        # live mirror is never downgraded), emit the typed refusal, and skip.
        _owner = live_run_for_node(engine, program_id, issue_id)
        if _owner is not None:
            live_owned.append(issue_id)
            if ledger is not None:
                ledger.append(
                    kind=event_program_tick_skip_live_run,
                    run_id=_owner.run_id,
                    plan_slug=program_id,
                    detail={"program_id": program_id, "issue_id": issue_id,
                            "run_id": _owner.run_id, "run_status": _owner.status.value,
                            "pgid": _owner.pgid},
                )
            continue
        issue = plane_client.get_issue(project_id, issue_id)
        _stamp_node(engine, program_id, issue_id, issue.name, RunStatus.queued)
        launched.append(issue_id)  # a FAILED issue re-appears ready; this filters it
        _stamp_node(engine, program_id, issue_id, issue.name, RunStatus.running)
        outcome = launch(issue_id, issue.name, issue.description_html)
        outcome = relaunch_after_first_work_failure(
            engine, program_id, issue_id, issue.name, issue.description_html,
            outcome, launch, ledger)
        if outcome.paused:
            # B58: a budget (quota) pause is a RESOURCE-class hold, never a failure.
            # Leave the Plane state untouched so the NEXT scheduling pass re-admits
            # this issue once the operator raises the cap; its dependents wait (their
            # blocker is not Done) while independent nodes keep launching. issue_id is
            # already in `launched`, so it is not re-launched within this pass.
            paused.append(issue_id)
            _stamp_node(engine, program_id, issue_id, issue.name, RunStatus.quota_paused)
            continue
        if outcome.success:
            # THE single completed-group ('Done') write — reachable only after a
            # terminal-success outcome, written at most once. Strict: a Plane error
            # here aborts loudly (loom<->Plane divergence is never silently repaired).
            write_back_node_done(engine, plane_client, program_id, project_id, issue_id,
                                 issue.name, outcome.run_id)
            succeeded.append(issue_id)
            continue
        # Failure is the truth: record it FIRST, then reconcile Plane best-effort. The
        # node moves to the NON-completed 'Cancelled' group; a revert-time Plane API
        # error (e.g. a 429 mid-update) must never mask the node failure and never
        # leave the node in the completed group.
        failed.append(issue_id)
        _stamp_node(engine, program_id, issue_id, issue.name, RunStatus.failed)
        try:
            state_id = _terminal_state_id(plane_client, project_id, success=False)
            plane_client.update_issue(project_id, issue_id, IssueUpdate(state=state_id))
        except PlaneAPIError:
            pass  # best-effort reconciliation; the recorded failure is the truth
        if outcome.severity == "HIGH":
            escalate(outcome)
            halted, halt_issue, escalated = True, issue_id, True
            halt_run_id = outcome.run_id or None  # the run of record the seam named
            break

    if halted:
        _stamp_remaining_blocked(engine, program_id, launched + live_owned)
        if _reconciler_owns(engine, program_id, halt_issue or "", halt_run_id):
            if ledger is not None and config().program_durable_halt:
                _cls = _run_failure_class(engine, program_id, halt_issue or "", halt_run_id)
                ledger.append(
                    kind=event_program_halt_deferred, run_id=halt_issue or program_id,
                    plan_slug=program_id,
                    detail={"program_id": program_id, "issue_id": halt_issue,
                            "deferred_failure_class": _cls,
                            "reason": "the reconciler's bounded requeue still owns "
                                      "this failure (transient/environment, ceiling "
                                      "not reached); not a halt"})
        else:
            _record_halt(engine, program_id, HALT_HIGH_SEVERITY, [halt_issue or ""], ledger,
                         failed_at=time.time(), evidence_run_id=halt_run_id or "")
    # Both drivers agree about the same DB state: a failed node this pass left behind
    # (a non-HIGH failure, or a node stamped failed outside this loop) halts the
    # program durably here exactly as it does in program_tick. Idempotent: a halt
    # already standing or already acknowledged is left untouched.
    record_derived_halts(engine, program_id, ledger)

    return ExecutionResult(
        program_id=program_id, launched=launched, succeeded=succeeded,
        failed=failed, halted=halted, halt_issue=halt_issue, escalated=escalated,
        paused=paused,
    )


def ledger_escalate(ledger, program_id: str) -> Escalate:
    """Production escalation seam: record a ``program_halt`` event on the EXISTING
    append-only EventLedger capture stream (DESIGN §6.2) carrying the failing issue
    + failure evidence — the operator surface, never an ad-hoc notifier."""

    def _escalate(outcome: LaunchOutcome) -> None:
        # run_id is the launch seam's run of record when it named one, else the Plane
        # issue id — B61's pinned traceability contract
        # (tests/test_plan_executor_program_nodes.py::
        # test_run_id_traceability_threaded_into_ledger). runner_launch populating
        # LaunchOutcome.run_id (this change) is what finally makes the first branch
        # reachable in production: the field was added for exactly this and the seam
        # never filled it. The issue id still rides detail["issue_id"], so a reader
        # correlating program_halt rows by issue keeps a key either way.
        ledger.append(
            kind="program_halt",
            run_id=outcome.run_id or outcome.issue_id,
            plan_slug=program_id,
            detail={"severity": outcome.severity, "detail": outcome.detail,
                    "program_id": program_id, "issue_id": outcome.issue_id},
        )

    return _escalate


def program_tick(
    engine,
    plane_client,
    program_id: str,
    project_id: str | None = None,
    *,
    sleep=None,
    monotonic=None,
    ledger=None,
) -> dict:
    """Tick consumer: return the ready issue-IDs from next_admissible as a typed launch list."""
    _ = (sleep, monotonic)
    _project_id = project_id or program_id
    blocked: list[str] = []
    with Session(engine) as _sess:
        _nodes = list_program_nodes(_sess, program_id)
        _edges = list_edges(_sess, program_id)
    _failed_ids = {n.issue_id for n in _nodes if n.status == RunStatus.failed.value}
    _status_by_id = {n.issue_id: n.status for n in _nodes}
    if _failed_ids:
        _succ: dict[str, list[str]] = {}
        for _e in _edges:
            if _e.kind == "blocks":
                _succ.setdefault(_e.from_issue_id, []).append(_e.to_issue_id)
        _edge_universe = {n for _e in _edges for n in (_e.from_issue_id, _e.to_issue_id)}
        for _failed_id in sorted(_failed_ids):
            _halted = _transitive_dependents(_failed_id, _edge_universe, _succ)
            if not _halted:
                continue
            blocked.extend(sorted(_halted))
            if ledger is not None:
                ledger.append(
                    kind=event_blocker_halted_dependents,
                    run_id=_failed_id,
                    plan_slug=program_id,
                    detail={
                        "blocker_run_id": _failed_id,
                        "blocker_status": _status_by_id[_failed_id],
                        "halted_dependent_ids": sorted(_halted),
                    },
                )
    # program-durable-halt: a failed node the machinery will never re-admit halts the
    # PROGRAM durably — derived from the DURABLE node/run state (record_derived_halts),
    # so a program that failed in an earlier process halts too, which is the #384
    # class. Every not-yet-recorded halting blocker gets its row before the scheduler
    # is asked, and program_tick_drive's post-tick consult then admits nothing.
    record_derived_halts(engine, program_id, ledger)
    ready = next_admissible(engine, program_id, plane_client, _project_id, max_parallel=1, ledger=ledger)
    # program-tick-failed-node-blocks-dependents: a FAILED node never satisfies its
    # dependents. Its transitive dependents (already collected in `blocked` from the
    # RunStatus.failed program_nodes rows via _transitive_dependents) are withheld from
    # the launch set even when the failed node's Plane work-state has diverged into the
    # completed (Done) group — only a genuinely DONE upstream leaves a dependent
    # admissible. Never launch a dependent on top of a run that never shipped.
    _blocked = set(blocked)
    launched = [i for i in ready if i not in _blocked]
    return {"launched": launched, "terminal": [], "blocked": blocked}


_TICK_INFLIGHT_OR_TERMINAL = frozenset({
    RunStatus.running.value, RunStatus.done.value,
    RunStatus.failed.value, RunStatus.quota_paused.value,
    # the off-loop nodes-writer (ui.dag_panel.refresh_program_nodes) mirrors the
    # owning run's status verbatim; a node whose run is resuming/awaiting/paused
    # is in flight, never launchable (the 2026-09-07 double launch rode a
    # 'resuming' row that this set did not name).
    RunStatus.resuming.value, RunStatus.awaiting_approval.value,
    RunStatus.resource_paused.value,
})

# A run in any of these statuses OWNS its node: the reconciler/runner drives it to a
# terminal state; the program driver must never launch a second run beside it.
LIVE_RUN_STATUSES = frozenset({
    RunStatus.queued, RunStatus.running, RunStatus.awaiting_approval,
    RunStatus.resuming, RunStatus.quota_paused, RunStatus.resource_paused,
})


def live_run_for_node(engine, program_id: str, issue_id: str) -> Run | None:
    """The LIVE run (LIVE_RUN_STATUSES) bound to (program_id, plane_issue_id), or
    None. Exact enum membership over the runs table — the durable ownership fact
    the tick consults BEFORE launching, independent of the program_nodes mirror."""
    with Session(engine) as session:
        rows = session.exec(
            select(Run).where(
                Run.program_id == program_id,
                Run.plane_issue_id == issue_id,
                Run.status.in_(tuple(LIVE_RUN_STATUSES)),
            ).order_by(Run.created_ts)
        ).all()
    return rows[-1] if rows else None


def program_tick_drive(
    engine,
    plane_client,
    program_id: str,
    *,
    launch: Launch,
    project_id: str | None = None,
    ledger=None,
    checkout_path: str | None = None,
    battery_root=None,
) -> ExecutionResult:
    """One LIVE tick over a persisted program — the PRODUCTION caller of program_tick.
    Ask program_tick for the ready set, launch each ready issue AT MOST once, and write
    each launched run's terminal outcome back to the Plane board via the same writeback
    as execute_program. Idempotency: a ready issue whose program_nodes row is already
    running/terminal (in-flight or completed) is skipped with a typed
    event_program_tick_skip_launched, never relaunched. Non-blocking beyond the launch
    seam — launches the CURRENT ready set and returns; the live loop re-ticks."""
    project_id = project_id or program_id
    # program-durable-halt: an already-halted program is skipped BEFORE the
    # scheduler runs (no Plane reads, no per-pass blocker re-derivation) ...
    skip = halted_skip(engine, program_id, ledger, caller="program_tick_drive")
    if skip is not None:
        return skip
    tick = program_tick(engine, plane_client, program_id, project_id, ledger=ledger)
    # ... and a halt this very tick recorded (a failed node with unfinished
    # dependents) admits nothing either.
    skip = halted_skip(engine, program_id, ledger, caller="program_tick_drive")
    if skip is not None:
        return skip
    launched: list[str] = []
    succeeded: list[str] = []
    failed: list[str] = []
    paused: list[str] = []
    with Session(engine) as _sess:
        _status_of = {n.issue_id: n.status for n in list_program_nodes(_sess, program_id)}
        _edges = list_edges(_sess, program_id)
    _blockers_of: dict[str, list[str]] = {}
    for _e in _edges:
        if _e.kind == "blocks":
            _blockers_of.setdefault(_e.to_issue_id, []).append(_e.from_issue_id)
    # resume-program-from-verified-node: the durable verified-complete authority is the
    # program_nodes RunStatus.done row (written by _stamp_node at success writeback).
    # Nodes already Done are excluded from the launch set by next_admissible and never
    # re-executed; on a resume tick that still has remaining work, record the decision
    # plus each skipped verified node so the resume is not silent.
    _verified = sorted(i for i, s in _status_of.items() if s == RunStatus.done.value)
    if _verified and tick["launched"] and ledger is not None:
        ledger.append(
            kind=event_program_resume_from_verified,
            run_id=program_id,
            plan_slug=program_id,
            detail={
                "program_id": program_id,
                "skipped_verified_ids": _verified,
                "launch_candidates": list(tick["launched"]),
            },
        )
        for _vid in _verified:
            ledger.append(
                kind=event_program_node_skipped_verified,
                run_id=_vid,
                plan_slug=program_id,
                detail={"program_id": program_id, "issue_id": _vid,
                        "status": RunStatus.done.value},
            )
    # program-node-resume: build per-node blocker map from durable edges so each
    # launched mid-program node can detect whether it resumes from verified work.
    _blockers_of: dict[str, list[str]] = {}
    for _e in _edges:
        if _e.kind == "blocks":
            _blockers_of.setdefault(_e.to_issue_id, []).append(_e.from_issue_id)
    for issue_id in tick["launched"]:
        if _status_of.get(issue_id) in _TICK_INFLIGHT_OR_TERMINAL:
            if ledger is not None:
                ledger.append(
                    kind=event_program_tick_skip_launched,
                    run_id=issue_id,
                    plan_slug=program_id,
                    detail={"issue_id": issue_id, "status": _status_of[issue_id]},
                )
            continue
        _owner = live_run_for_node(engine, program_id, issue_id)
        if _owner is not None:
            if ledger is not None:
                ledger.append(
                    kind=event_program_tick_skip_live_run,
                    run_id=_owner.run_id,
                    plan_slug=program_id,
                    detail={"program_id": program_id, "issue_id": issue_id,
                            "run_id": _owner.run_id, "run_status": _owner.status.value,
                            "pgid": _owner.pgid},
                )
            continue
        _done_blockers = sorted(
            b for b in _blockers_of.get(issue_id, ())
            if _status_of.get(b) == RunStatus.done.value
        )
        if _done_blockers and ledger is not None:
            ledger.append(
                kind=event_program_node_resumed,
                run_id=issue_id,
                plan_slug=program_id,
                detail={
                    "program_id": program_id,
                    "issue_id": issue_id,
                    "verified_blockers": _done_blockers,
                    "resumed_from": _verified,
                },
            )
        issue = plane_client.get_issue(project_id, issue_id)
        _stamp_node(engine, program_id, issue_id, issue.name, RunStatus.running)
        launched.append(issue_id)
        outcome = launch(issue_id, issue.name, issue.description_html)
        outcome = relaunch_after_first_work_failure(
            engine, program_id, issue_id, issue.name, issue.description_html,
            outcome, launch, ledger)
        if outcome.paused:
            paused.append(issue_id)
            _stamp_node(engine, program_id, issue_id, issue.name, RunStatus.quota_paused)
            continue
        if outcome.success:
            write_back_node_done(engine, plane_client, program_id, project_id, issue_id,
                                 issue.name, outcome.run_id)
            succeeded.append(issue_id)
            # program-scenario-regression-halt (DARK): after a successful issue, re-run
            # the program's acceptance scenarios; a previously-green scenario now red
            # halts the program via the durable-halt substrate (typed event inside).
            if config().program_scenario_regression_halt and regression_gate.regressed_after_success(
                program_id, issue_id, checkout_path=checkout_path,
                battery_root=battery_root, ledger=ledger,
            ):
                _record_halt(engine, program_id, HALT_SCENARIO_REGRESSION, [issue_id],
                             ledger, failed_at=time.time())
                break
            continue
        failed.append(issue_id)
        _stamp_node(engine, program_id, issue_id, issue.name, RunStatus.failed)
        try:
            state_id = _terminal_state_id(plane_client, project_id, success=False)
            plane_client.update_issue(project_id, issue_id, IssueUpdate(state=state_id))
        except PlaneAPIError:
            pass
        if outcome.severity == "HIGH":
            # program-durable-halt: the live path's counterpart of execute_program's
            # HIGH halt (runner_launch reports every terminal run failure as HIGH) —
            # the program is halted until the operator resumes (acknowledges). A run
            # of record the reconciler's bounded REQUEUE still owns (transient /
            # environment, ceiling not reached) is not halted on:
            # the failure-meaning doctrine keeps resume control in the orchestrator;
            # the deferral is typed.
            if _reconciler_owns(engine, program_id, issue_id, outcome.run_id or None):
                if ledger is not None and config().program_durable_halt:
                    _cls = _run_failure_class(engine, program_id, issue_id,
                                              outcome.run_id or None)
                    ledger.append(
                        kind=event_program_halt_deferred, run_id=issue_id,
                        plan_slug=program_id,
                        detail={"program_id": program_id, "issue_id": issue_id,
                                "deferred_failure_class": _cls,
                                "reason": "the reconciler's bounded requeue still "
                                          "owns this failure (transient/environment, "
                                          "ceiling not reached); not a halt"})
            else:
                _record_halt(engine, program_id, HALT_HIGH_SEVERITY, [issue_id], ledger,
                             failed_at=time.time(), evidence_run_id=outcome.run_id or "")
                if config().program_durable_halt:
                    # A recorded halt stops THIS pass too: no further issue of a halted
                    # program is launched (execute_program's sibling `break`). Bounded
                    # to zero effect today — program_tick asks with max_parallel=1 —
                    # and a standing guard if that ever changes. INSIDE the knob, so
                    # the dark default is inert by construction, not by arithmetic.
                    break
    # the typed result names the halt; no program_halted_skip here — this tick DID
    # admit (the skip event means "consulted and admitted nothing")
    halted = halted_skip(engine, program_id, None, caller="program_tick_drive")
    return ExecutionResult(
        program_id=program_id, launched=launched,
        succeeded=succeeded, failed=failed, paused=paused,
        halted=halted is not None, halt_issue=halted.halt_issue if halted else None,
    )


def _transitive_dependents(
    failed_id: str, universe: set[str], succ: dict[str, list[str]]
) -> set[str]:
    """Stack-walk from failed_id to all transitive dependents reachable within universe."""
    seen: set[str] = set()
    stack = list(succ.get(failed_id, []))
    while stack:
        node = stack.pop()
        if node in seen or node not in universe:
            continue
        seen.add(node)
        stack.extend(succ.get(node, []))
    return seen


def program_node_statuses(
    edges: Iterable[Edge],
    outcomes: Mapping[str, NodeStatus],
    *,
    nodes: Iterable[str] | None = None,
) -> dict[str, NodeStatus]:
    """Derive every program-DAG node's status (one of NODE_STATUSES) from observed
    run outcomes plus the ``blocks`` edges. PURE - no I/O, no model calls.

    ``outcomes`` carries the OBSERVED run state of started issues; each value is one
    of RUNNING / SUCCEEDED / FAILED / PAUSED (READY and BLOCKED are DERIVED, never
    inputs). PAUSED is a budget (quota) hold — blocked-pending-operator — that, like
    RUNNING/SUCCEEDED, is authoritative and does NOT propagate a block to dependents.
    A node absent from ``outcomes`` has not run. Derivation:

    * observed node -> its outcome verbatim (RUNNING/SUCCEEDED/FAILED/PAUSED);
    * un-run node with a transitively-failed blocker (a FAILED ancestor reached
      through un-run BLOCKED descendants) -> BLOCKED;
    * every other un-run node -> READY.

    ``blocks`` semantics match edges.py: ``from_issue_id`` blocks ``to_issue_id``.
    A SUCCEEDED/RUNNING intermediate stops blocked-propagation (its observed state
    is authoritative). ``nodes`` seeds isolated (edgeless) nodes into the universe.
    """
    blocks = [e for e in edges if e.kind == "blocks"]
    universe: set[str] = set(nodes or ())
    succ: dict[str, list[str]] = defaultdict(list)
    for e in blocks:
        universe.add(e.from_issue_id)
        universe.add(e.to_issue_id)
        succ[e.from_issue_id].append(e.to_issue_id)
    universe |= set(outcomes)

    # Forward reachability from every FAILED node along blocks-successor edges,
    # propagating blocked-ness only THROUGH un-run descendants (observed nodes heal).
    blocked: set[str] = set()
    stack = [n for n in universe if outcomes.get(n) == FAILED]
    while stack:
        for nxt in succ.get(stack.pop(), ()):
            if nxt not in outcomes and nxt not in blocked:
                blocked.add(nxt)
                stack.append(nxt)

    statuses: dict[str, NodeStatus] = {}
    for n in universe:
        if n in outcomes:
            statuses[n] = outcomes[n]
        elif n in blocked:
            statuses[n] = BLOCKED
        else:
            statuses[n] = READY
    return statuses
