"""Production Launch binding for executor.execute_program (B58 completion).

execute_program (loom.plan.executor) drives a program through an injected ``launch``
seam; this module supplies the PRODUCTION binding over the EXISTING run-launch surface
(loom.server.runs.create_run + Runner.submit), polling the run's DB row to a terminal
storage.RunStatus via an injectable ``sleep``. Escalation reuses the shipped
executor.ledger_escalate EventLedger operator surface (no new notifier). Wired by
loom.plan.__main__ `execute`.
"""
from __future__ import annotations

import time
from collections import defaultdict
from collections.abc import Callable
from pathlib import Path

from pydantic import BaseModel, ConfigDict
from sqlmodel import Session, select

from loom.config import config
from loom.core.events import (
    EventLedger,
    event_relaunch_prior_failure_attached,
    event_relaunch_prior_failure_unavailable,
    event_relaunch_refused_unchanged,
    event_run_brief_constraints_undeclared,
    event_run_need_repo_id_prefixed,
)
from loom.failure_grouping import FailureSignature
from loom.ledger_summary import RUN_FAILURE_KIND
from loom.plan.contracts import DeclaredConstraints, DownstreamNode, RunBrief
from loom.plan.edges import get_issue_declared_constraints, list_edges
from loom.plan.executor import LaunchOutcome
from loom.plan.node_staleness import STALENESS_MODE_OFF, ReadGit, report_node_staleness
from loom.server.runs import create_run as _create_run
from loom.storage import Run, RunStatus
from loom.ui.task_text import plain_text

# storage.RunStatus (exactly nine values) partitioned once, never invented: pending
# statuses keep polling; the three terminal statuses end the launch.
_TERMINAL_SUCCESS = frozenset({RunStatus.done})
_TERMINAL_FAILURE = frozenset({RunStatus.failed, RunStatus.cancelled})
_PENDING = frozenset({
    RunStatus.queued, RunStatus.running, RunStatus.awaiting_approval,
    RunStatus.resuming, RunStatus.quota_paused, RunStatus.resource_paused,
})


class MissingTargetRepoError(ValueError):
    """config_answers carries no non-empty 'repo' — block loud, launch nothing."""


def resolve_repo(config_answers: dict) -> str:
    """The target repo is config_answers['repo'] (parent escalation: --brief reality).
    Absent / empty / non-str fails loud with an operator-readable message."""
    repo = config_answers.get("repo")
    if not isinstance(repo, str) or not repo.strip():
        raise MissingTargetRepoError(
            "execute: brief config_answers has no non-empty 'repo' — cannot resolve "
            "the target repo; supply config_answers.repo in the ProgramBrief JSON"
        )
    return repo


def launch_order(engine, program_id: str) -> list[str]:
    """Topological launch order (Kahn, sorted tie-break) of a program's issues from its
    persisted blocks-edges. PURE dry-run projection: reads only issue_edges, never Plane,
    never the runner, launches nothing."""
    with Session(engine) as session:
        edges = [e for e in list_edges(session, program_id) if e.kind == "blocks"]
    succ: dict[str, list[str]] = defaultdict(list)
    indeg: dict[str, int] = defaultdict(int)
    nodes: set[str] = set()
    for e in edges:
        nodes.add(e.from_issue_id)
        nodes.add(e.to_issue_id)
        succ[e.from_issue_id].append(e.to_issue_id)
        indeg[e.to_issue_id] += 1
    order: list[str] = []
    frontier = sorted(n for n in nodes if indeg[n] == 0)
    while frontier:
        n = frontier.pop(0)
        order.append(n)
        newly = []
        for m in succ.get(n, ()):
            indeg[m] -= 1
            if indeg[m] == 0:
                newly.append(m)
        if newly:
            frontier = sorted(frontier + newly)
    return order


def _read_status(engine, run_id: str):
    with Session(engine) as session:
        run = session.get(Run, run_id)
    if run is None:
        raise ValueError(f"execute: run {run_id!r} vanished from the DB mid-poll")
    return run.status


def _node_downstream(engine, program_id: str, issue_id: str) -> list[DownstreamNode]:
    """This node's DIRECT program-DAG downstream: the issues its blocks-edges point at
    (edges where from_issue_id == issue_id and kind == 'blocks'). A program-DAG node id
    IS its Plane issue UUID in loom, so node_id == issue_id. Sorted by issue for a
    deterministic list; empty for a leaf node or an edgeless program (pure DB read)."""
    with Session(engine) as session:
        edges = list_edges(session, program_id)
    return [
        DownstreamNode(node_id=e.to_issue_id, issue_id=e.to_issue_id)
        for e in sorted(
            (e for e in edges if e.kind == "blocks" and e.from_issue_id == issue_id),
            key=lambda e: e.to_issue_id,
        )
    ]


def _node_declared_constraints(engine, program_id: str, issue_id: str) -> DeclaredConstraints | None:
    """THIS node's persisted DeclaredConstraints (issue_declared_constraints row), or None
    when the node declared none. Pure DB read; a malformed row raises (never swallowed)."""
    with Session(engine) as session:
        return get_issue_declared_constraints(session, program_id, issue_id)


_REPO_ID_PREFIX = "[repo: {repo_id}]"


def repo_id_for(repo_url: str) -> str:
    """Human-readable registered repo id derived from the typed repo url — the SOLE
    binding address. Last non-empty path segment with a trailing '.git' removed; the
    whole trimmed value when there is no path separator."""
    trimmed = repo_url.strip().rstrip("/")
    seg = trimmed.rsplit("/", 1)[-1] if "/" in trimmed else trimmed
    return seg.removesuffix(".git") or trimmed


def prefix_need_with_repo_id(
    need: str, repo_url: str, *, emit: Callable[[str], None] | None = None
) -> str:
    """Prepend '[repo: <id>]\n' to a brief-composed run need so any model hop reading the
    need knows the target repo, though the run still binds SOLELY through repo_url.
    Idempotent: a need already opening with THIS repo's prefix is returned unchanged
    (guards double-prefix across >1 composition seam). Calls ``emit(repo_id)`` exactly
    once per APPLIED prefix (never on the idempotent skip) — the prefix is an observable
    typed event, never a silent seam."""
    repo_id = repo_id_for(repo_url)
    prefix = _REPO_ID_PREFIX.format(repo_id=repo_id)
    if need.startswith(prefix):
        return need
    if emit is not None:
        emit(repo_id)
    return f"{prefix}\n{need}"


# relaunch-prior-failure-into-planning (DARK, RELAUNCH_PRIOR_FAILURE): exact reason tokens
# for each case where the prior attempt's failure record cannot be attached.
PRIOR_FAILURE_NO_PRIOR_RUN = "no_prior_run"
PRIOR_FAILURE_NO_FAILURE_CLASS = "prior_run_no_failure_class"
PRIOR_FAILURE_NOT_WORK = "prior_run_not_work_failure"
PRIOR_FAILURE_TAIL_ABSENT = "error_tail_absent"
_PRIOR_FAILURE_HEADER = (
    "PRIOR ATTEMPT FAILURE (typed record of this node's previous run; plan so the same "
    "failure does not recur):")


class PriorFailure(BaseModel):
    """The immediately previous attempt's WORK failure for a relaunched program node."""

    model_config = ConfigDict(extra="forbid")

    run_id: str
    failure_class: str
    error_tail: str


def prior_failure_for(
    engine, ledger, program_id: str, issue_id: str
) -> tuple[PriorFailure | None, str, str]:
    """(record, reason, prior_run_id) for the node's latest run (created_ts order).
    record is None iff reason is one of the PRIOR_FAILURE_* tokens. A cancelled run has
    no failure class of its own (executor._run_failure_class semantics). The error tail
    is the LAST run_failure event for that run_id (graph_main's writer); GC-pruned or
    never written -> error_tail_absent, never reconstructed. Pure reads."""
    with Session(engine) as session:
        rows = session.exec(
            select(Run).where(Run.program_id == program_id, Run.plane_issue_id == issue_id)
            .order_by(Run.created_ts)
        ).all()
    if not rows:
        return None, PRIOR_FAILURE_NO_PRIOR_RUN, ""
    prior = rows[-1]
    if prior.status != RunStatus.failed or not prior.failure_class:
        return None, PRIOR_FAILURE_NO_FAILURE_CLASS, prior.run_id
    if prior.failure_class != "work":
        return None, PRIOR_FAILURE_NOT_WORK, prior.run_id
    tails = [
        e["detail"]["error_tail"] for e in ledger.read()
        if e.get("kind") == "run_failure" and e.get("run_id") == prior.run_id
        and isinstance((e.get("detail") or {}).get("error_tail"), str)
    ]
    if not tails:
        return None, PRIOR_FAILURE_TAIL_ABSENT, prior.run_id
    return (PriorFailure(run_id=prior.run_id, failure_class=prior.failure_class,
                         error_tail=tails[-1]), "", prior.run_id)


def render_prior_failure(prior: PriorFailure) -> str:
    """Deterministic render FROM the typed record (model_dump_json), never model prose."""
    return f"{_PRIOR_FAILURE_HEADER}\n{prior.model_dump_json(indent=2)}"


# refuse-unchanged-relaunch-after-two-fails (DARK, REFUSE_UNCHANGED_RELAUNCH).
REFUSE_UNCHANGED_REASON = "unchanged_after_two_identical_work_failures"
# The exact separator runner_launch puts before the machinery's prior-failure block.
_PRIOR_FAILURE_BLOCK_SEP = f"\n\n{_PRIOR_FAILURE_HEADER}\n"


class UnchangedRelaunch(BaseModel):
    """Evidence for refusing a third unchanged launch of a program node."""

    model_config = ConfigDict(extra="forbid")

    older_run_id: str
    latest_run_id: str
    signature: FailureSignature


def operator_need(stored_need: str) -> str:
    """The operator-authored part of a stored Run.need: everything before the
    machinery-appended prior-failure block (exact separator via str.partition, never a
    regex). A need without that block is returned unchanged."""
    return stored_need.partition(_PRIOR_FAILURE_BLOCK_SEP)[0]


def _last_failure_signature(events: list[dict], run_id: str) -> FailureSignature | None:
    """FailureSignature of this run's LAST run_failure record; None if there is none or
    the record is malformed (fail-open: a refusal needs complete evidence)."""
    sig: FailureSignature | None = None
    for e in events:
        if e.get("kind") != RUN_FAILURE_KIND or e.get("run_id") != run_id:
            continue
        d = e.get("detail")
        vals = ((d.get("failure_class"), d.get("stage"), d.get("classifying_rule"))
                if isinstance(d, dict) else (None, None, None))
        sig = (FailureSignature(failure_class=vals[0], stage=vals[1],
                                classifying_rule=vals[2])
               if all(isinstance(v, str) for v in vals) else None)
    return sig


def unchanged_relaunch_refusal(
    engine, ledger, program_id: str, issue_id: str, need: str
) -> UnchangedRelaunch | None:
    """Refusal evidence iff the node's last two runs (created_ts order) are BOTH
    status failed with failure_class 'work', BOTH have operator_need(run.need) == need,
    and their last run_failure FailureSignatures are EQUAL (exact pydantic equality,
    error_tail never compared). Fewer than two runs, any other status or class, an
    edited need, a missing, malformed or unreadable record -> None, and the launch
    goes ahead. Only reads."""
    with Session(engine) as session:
        rows = session.exec(
            select(Run).where(Run.program_id == program_id, Run.plane_issue_id == issue_id)
            .order_by(Run.created_ts)
        ).all()
    if len(rows) < 2:
        return None
    older, latest = rows[-2], rows[-1]
    for r in (older, latest):
        if r.status != RunStatus.failed or r.failure_class != "work":
            return None
        if operator_need(r.need) != need:
            return None
    try:
        events = ledger.read()
    except (OSError, ValueError):  # unreadable ledger: fail-open, never refuse
        return None
    sig_old = _last_failure_signature(events, older.run_id)
    sig_new = _last_failure_signature(events, latest.run_id)
    if sig_old is None or sig_new is None or sig_old != sig_new:
        return None
    return UnchangedRelaunch(older_run_id=older.run_id, latest_run_id=latest.run_id,
                             signature=sig_new)


def _default_prior_failure_ledger(now: Callable[[], float]) -> EventLedger:
    # Lazy: the SAME events.jsonl graph_main writes run_failure into (absolute-anchored),
    # imported only on the knob-on path.
    from loom.core.graph_main import _durable_state_dir

    return EventLedger(_durable_state_dir() / "events.jsonl", now=now)


def runner_launch(
    engine,
    runner,
    *,
    user_id: str,
    repo_url: str,
    now: Callable[[], float],
    program_id: str | None = None,
    poll_status=None,
    sleep: Callable[[float], None] | None = None,
    poll_interval: float = 2.0,
    run_brief: RunBrief | None = None,
    create_run=_create_run,
    emit_prefix: Callable[[str], None] | None = None,
    prior_failure_ledger: EventLedger | None = None,
    emit_constraints_undeclared: Callable[[str], None] | None = None,
    staleness_ledger: EventLedger | None = None,
    staleness_read_git: ReadGit | None = None,
):
    """Build the production executor.Launch: create_run the issue's run on the EXISTING
    surface (name + the plain text of description_html become the need), then poll its DB
    status to a terminal storage.RunStatus. Only the nine RunStatus values are recognized —
    any other read fails loud, never spins (injectable-waits + fail-loud doctrine)."""
    poll_status = poll_status or (lambda run_id: _read_status(engine, run_id))
    sleep = sleep or time.sleep
    if emit_prefix is None:
        def emit_prefix(repo_id: str, _pid=program_id, _repo=repo_url) -> None:
            EventLedger(
                Path(config().graph_checkpoint_path).parent / "events.jsonl", now=now
            ).append(
                kind=event_run_need_repo_id_prefixed,
                run_id=_pid or "",
                plan_slug=_pid,
                detail={"repo_id": repo_id, "repo_url": _repo},
            )
    if emit_constraints_undeclared is None:
        def emit_constraints_undeclared(issue_id: str, _pid=program_id) -> None:
            EventLedger(
                Path(config().graph_checkpoint_path).parent / "events.jsonl", now=now
            ).append(
                kind=event_run_brief_constraints_undeclared,
                run_id=issue_id,
                plan_slug=_pid,
                detail={"program_id": _pid or "", "issue_id": issue_id,
                        "reason": "no_declared_constraints_row"},
            )

    def _launch(issue_id: str, name: str, brief_html: str) -> LaunchOutcome:
        # node-plan-head-staleness-report (DARK): report-only, before create_run and any
        # model token; never alters need/brief/outcome. Off or ad-hoc -> block skipped.
        staleness_mode = config().node_plan_head_staleness
        if program_id and staleness_mode != STALENESS_MODE_OFF:
            report_node_staleness(
                engine, staleness_ledger or _default_prior_failure_ledger(now),
                program_id=program_id, issue_id=issue_id, mode=staleness_mode,
                read_git=staleness_read_git)
        need = prefix_need_with_repo_id(
            f"{name}\n\n{plain_text(brief_html)}", repo_url, emit=emit_prefix)
        # program-downstream-run-state: in a program run, attach THIS node's direct
        # program-DAG downstream (issues its blocks-edges point at) to the typed
        # RunBrief so a later wiring gate can excuse foundation symbols consumed only
        # by those downstream nodes. program_id None (ad-hoc) leaves run_brief
        # untouched -> byte-identical producer behavior.
        brief = run_brief
        if program_id and run_brief is not None:
            update: dict = {
                "program_downstream": _node_downstream(engine, program_id, issue_id)}
            declared = _node_declared_constraints(engine, program_id, issue_id)
            if declared is None:
                emit_constraints_undeclared(issue_id)
            else:
                update["declared_file_census"] = list(declared.file_census)
                update["declared_boundaries"] = list(declared.boundaries)
            brief = run_brief.model_copy(update=update)
        # refuse-unchanged-relaunch-after-two-fails (DARK): refuse BEFORE any prior-failure
        # attach and BEFORE create_run when the last two runs failed work-class with an
        # equal FailureSignature and the operator-authored need is unchanged. Knob off or
        # ad-hoc (program_id None) -> block skipped: launch byte-identical to today.
        if program_id and config().refuse_unchanged_relaunch:
            ru_ledger = prior_failure_ledger or _default_prior_failure_ledger(now)
            refusal = unchanged_relaunch_refusal(
                engine, ru_ledger, program_id, issue_id, need)
            if refusal is not None:
                ru_ledger.append(
                    kind=event_relaunch_refused_unchanged, run_id=issue_id,
                    plan_slug=program_id,
                    detail={"program_id": program_id, "issue_id": issue_id,
                            "prior_run_ids": [refusal.older_run_id,
                                              refusal.latest_run_id],
                            "signature": refusal.signature.model_dump(),
                            "reason": REFUSE_UNCHANGED_REASON})
                return LaunchOutcome(
                    issue_id=issue_id, success=False, severity="HIGH", run_id="",
                    detail=(f"relaunch refused: {REFUSE_UNCHANGED_REASON} "
                            f"({refusal.older_run_id}, {refusal.latest_run_id})"))
        # relaunch-prior-failure-into-planning (DARK): a PROGRAM node's launch carries the
        # previous attempt's WORK failure into the planning input (the need the VP reads).
        # Looked up BEFORE create_run so the new row is never its own prior. Knob off or
        # ad-hoc (program_id None) -> block skipped: need/brief/ledger byte-identical.
        if program_id and config().relaunch_prior_failure:
            pf_ledger = prior_failure_ledger or _default_prior_failure_ledger(now)
            prior, reason, prior_run_id = prior_failure_for(
                engine, pf_ledger, program_id, issue_id)
            if prior is not None:
                need = f"{need}\n\n{render_prior_failure(prior)}"
                pf_ledger.append(
                    kind=event_relaunch_prior_failure_attached, run_id=issue_id,
                    plan_slug=program_id,
                    detail={"program_id": program_id, "issue_id": issue_id,
                            "prior_run_id": prior.run_id,
                            "failure_class": prior.failure_class,
                            "error_tail_chars": len(prior.error_tail)})
            else:
                pf_ledger.append(
                    kind=event_relaunch_prior_failure_unavailable, run_id=issue_id,
                    plan_slug=program_id,
                    detail={"program_id": program_id, "issue_id": issue_id,
                            "prior_run_id": prior_run_id, "reason": reason})
        run_id = create_run(
            engine, runner, user_id=user_id, repo_url=repo_url, need=need, now=now,
            program_id=program_id, plane_issue_id=issue_id, brief=brief,
        )
        while True:
            status = poll_status(run_id)
            if status in _TERMINAL_SUCCESS:
                return LaunchOutcome(issue_id=issue_id, success=True, run_id=run_id)
            if status in _TERMINAL_FAILURE:
                return LaunchOutcome(
                    issue_id=issue_id, success=False, severity="HIGH", run_id=run_id,
                    detail=f"run {run_id} terminal {status.value}",
                )
            if status not in _PENDING:
                raise ValueError(
                    f"execute: run {run_id} in unrecognized status {status!r}"
                )
            sleep(poll_interval)

    return _launch
