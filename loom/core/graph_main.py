"""argv entrypoint for the graph process (GRAPH-SPEC §1).

``python -m loom.core.graph_main --run <run_id>`` seeds initial state from the
runs row and invokes the graph on ``thread_id = run_id``; ``--resume <run_id>``
re-enters the SAME thread — LangGraph reloads the durable checkpoint, so a
resume is a real round-trip through the SqliteSaver, never an in-memory
continue. At a durable interrupt the process records
``status=awaiting_approval`` + ``pending_gate`` and EXITS 0 (S1-10); typed
resource/environment pauses exit 0 with ``status=resource_paused``; completion
exits 0 with ``status=done``.

Tests drive :func:`main` in-process with injected ``deps`` (tmp engine, THE
fakes, canned clocks) — never a real subprocess.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time as _time
import traceback
from dataclasses import replace
from pathlib import Path

from langgraph.types import Command
from sqlalchemy import update
from sqlmodel import Session

import loom
from loom.board_backend import BoardBackendRefused, build_board, resolve_board_backend
from loom.budget import RunBudgetExceeded
from loom.config import config
from loom.core.events import (
    FAILURE_CLASSES,
    MERGE_POLICY_HOLD_KIND,
    EventLedger,
    event_run_gate_failed,
    event_run_paused_unclassified_substrate,
    event_run_terminal_cas_yield,
    event_run_terminal_from_outcome,
)
from loom.core.failures import REMEDY_HINTS, FailureRecord, build_failure_record, error_tail
from loom.core.graph import (
    GraphDeps,
    ProvisioningStageError,
    ResourceUnavailableError,
    RunState,
    build_graph,
)
from loom.resources import ResourceUnavailableError as SubstrateResourceUnavailable
from loom.resources import parse_reset_ts
from loom.runner.local_board_hold import PATH_GRAPH_MAIN_RESUME, hold_if_local_board_project_missing
from loom.storage import Run, RunStatus, make_engine


def _durable_state_dir() -> Path:
    """Absolute orchestrator-side state dir for run-subprocess ledger writes.
    GRAPH_CHECKPOINT_PATH's default is repo-relative (config.py:37); a run
    subprocess whose CWD is the (discarded) run clone would resolve
    events.jsonl into that clone and lose every row on teardown (run 97f9411b:
    zero durable rows). An absolute GRAPH_CHECKPOINT_PATH passes through
    unchanged; a relative one anchors at the loom install root (parents[2] of
    this file — orchestrator-side because the subprocess runs the installed
    package, never clone code), NEVER the process CWD."""
    ckpt = Path(config().graph_checkpoint_path)
    if not ckpt.is_absolute():
        ckpt = Path(__file__).resolve().parents[2] / ckpt
    return ckpt.parent


def _build_default_deps(run_id: str = "") -> GraphDeps:
    """Production wiring: the board BOARD_BACKEND names (resolve_board_backend +
    build_board, the ONE resolution path the program commands share; the Plane
    client under the default), real engine, the ONE run_agent seam, ship
    defaults already bound in GraphDeps. An unaccepted BOARD_BACKEND raises
    BoardBackendRefused after the resolver records board_backend_refused."""
    from loom.auth.vault import get_secret
    from loom.core.preflight import SHIP_TOKEN_SECRET_NAME
    from loom.core.transports import run_agent

    ledger = EventLedger(_durable_state_dir() / "events.jsonl")
    engine = make_engine(config().database_url)
    board = build_board(
        resolve_board_backend(config().board_backend, ledger, run_id=run_id), engine)

    def _vault_ship_token(user_id: str) -> str:
        """The production ship-token seam: the user's vault-stored push token
        (preflight b10 guarantees presence for https repos BEFORE any spend).
        Was silently unwired — GraphDeps' empty-token default stood, so every
        remote ship would have died at push despite a stored token."""
        return get_secret(engine, user_id, SHIP_TOKEN_SECRET_NAME,
                          secret_key=config().loom_secret_key) or ""

    return GraphDeps(
        plane=board,
        engine=engine,
        run_agent=run_agent,
        ledger=ledger,
        ship_token=_vault_ship_token,
    )


def _make_satisfied_probe(run):
    """B60 probe CONSTRUCTION at the one production call site. Three cascade
    slices shipped the gate (#240), the brief carrier (#247), and the dual
    resolution + refusal (#251) — none constructed the callable, so
    GraphDeps.probe_satisfied stayed None and every satisfied verdict rode the
    unverified path (findings ledger: built-but-unwired #4). Returns None only
    when the run carries no brief (pre-B60 runs keep today's behavior)."""
    from loom.battery.probe import IssueRef, probe_satisfied_issue

    if not run.brief:
        return None
    brief = json.loads(run.brief) if isinstance(run.brief, str) else dict(run.brief)
    program_slug = str(
        brief.get("program") or (brief.get("config_answers") or {}).get("program") or "")
    has_use_cases = bool(brief.get("use_cases"))
    program_uuid = str(run.program_id or "")
    battery_root = Path(__file__).resolve().parents[2] / "battery"
    repo_url = run.repo_url

    def _probe(sp, *, _clone=None):
        # Scenarios run against a FRESH shallow clone (satisfied plans never
        # provision a worktree, and the probe must never touch a live checkout).
        with tempfile.TemporaryDirectory(prefix="loom-probe-") as td:
            checkout = Path(td) / "co"
            if _clone is not None:
                _clone(checkout)
            else:
                subprocess.run(
                    ["git", "clone", "--depth", "1", repo_url, str(checkout)],
                    capture_output=True, text=True, check=True)
            return probe_satisfied_issue(
                IssueRef(id=sp.slug, advances=[]),
                battery_root=battery_root, program_uuid=program_uuid,
                program_slug=program_slug, has_use_cases=has_use_cases,
                checkout_path=checkout)

    return _probe


def _briefless_refusing_probe(sp):
    """B60 safety net (run efed6eeb resolved 'done' with no PR): a program run
    whose brief is absent can construct no satisfied-probe, so no scenario can
    verify the claim. REFUSE the satisfied verdict via the typed 'refusal'
    verdict #251 introduced (routes _resolve_satisfied to Scoped->Blocked) rather
    than let it fall through to Done on the unmapped-allow path. No evidence."""
    from loom.battery.probe import ProbeResult
    return ProbeResult(verdict="refusal")


def _make_park_verifier(run, deps: GraphDeps):
    """park-evidence-gate: the production verify_park seam. Resolves a checkout at
    the run's repo HEAD via loom.park_checkout (local mirror -> authenticated
    clone; NEVER an anonymous HTTPS clone of a private repo, which exits 128) and
    runs the park-claim verifier (loom/park_verify.verify) against it. _clone
    stays an injectable materialize-directly seam for tests."""
    from loom.core import ship
    from loom.park_checkout import ParkCheckoutTransportError, resolved_checkout
    from loom.park_verify import verify as _pv
    from loom.workspace.git import GitError

    repo_url = run.repo_url
    user_id = run.user_id

    def _verify(blocked_reason, *, _clone=None):
        if _clone is not None:
            with tempfile.TemporaryDirectory(prefix="loom-park-") as td:
                checkout = Path(td) / "co"
                try:
                    _clone(checkout)
                except (GitError, OSError, subprocess.CalledProcessError) as exc:
                    # A genuine clone/transport failure of the CHECK's own checkout
                    # is ENVIRONMENT, never the parked plan's fault: convert to the
                    # typed transport signal so _verify_park's ParkCheckoutTransportError
                    # branch HOLDs the run (resource_paused), matching the production
                    # resolved_checkout path which already raises it.
                    raise ParkCheckoutTransportError(str(exc)) from exc
                return _pv(blocked_reason, checkout)
        auth_env = None
        if not repo_url.startswith("/"):
            token = deps.ship_token(user_id)
            if token:
                auth_env = ship.askpass_env(token)
        with resolved_checkout(repo_url, user_id, config().loom_home,
                               auth_env=auth_env) as rc:
            return _pv(blocked_reason, rc.path)

    return _verify


def _resolve_probe_seam(run):
    """Pick the satisfied-probe seam: the constructed scenario probe when the run
    carries a brief; the REFUSING probe when a program run (run.program_id) has no
    brief (can build no probe -> refuse, never unmapped-allow); None for ad-hoc
    runs (program_id None) that legitimately carry no probe and keep today's path."""
    probe = _make_satisfied_probe(run)
    if probe is not None:
        return probe
    if run.program_id:
        return _briefless_refusing_probe
    return None


_TERMINAL_STATUSES = frozenset({RunStatus.done, RunStatus.failed, RunStatus.cancelled})


def _write_run(deps: GraphDeps, run_id: str, *, status: RunStatus,
               pending_gate: dict | None = None, clear_gate: bool = False,
               failure_class: str | None = None) -> None:
    values: dict = {"status": status, "updated_ts": deps.now()}
    if failure_class is not None:
        values["failure_class"] = failure_class
    if pending_gate is not None or clear_gate:
        values["pending_gate"] = pending_gate
    if status not in _TERMINAL_STATUSES:
        # Non-terminal transitions (pauses, awaiting_approval) are unconditional
        # mid-run state writes — never CAS-guarded (a run legitimately re-pauses).
        with Session(deps.engine) as session:
            run = session.get(Run, run_id)
            for _field, _value in values.items():
                setattr(run, _field, _value)
            session.add(run)
            session.commit()
        return
    # run-terminal-status-single-cas-writer: the terminal write is a
    # compare-and-swap on the OBSERVED status — it lands ONLY when the run is not
    # already terminal, so an already-written terminal verdict is authoritative and
    # a later (lower-authority) stamp yields instead of clobbering it, and two
    # writers can never both reach a terminal status. A lost CAS emits a typed yield
    # event (never a silent overwrite, never a swallowed no-op).
    with Session(deps.engine) as session:
        res = session.exec(
            update(Run)
            .where(Run.run_id == run_id, Run.status.notin_(_TERMINAL_STATUSES))
            .values(**values)
        )
        session.commit()
        if res.rowcount != 1:
            observed = session.get(Run, run_id)
            observed_status = observed.status.value if observed is not None else None
            if deps.ledger is not None:
                deps.ledger.append(
                    kind=event_run_terminal_cas_yield, run_id=run_id,
                    detail={"attempted": status.value, "observed": observed_status,
                            "reason": "terminal verdict already landed — CAS yielded"})


def _death_context(graph, lg_config: dict) -> tuple[str, dict]:
    """B60: best-effort failing-node + provisioning snapshot from the durable
    checkpoint. Wrapped — the evidence record must never itself crash the
    terminal-failure handler (the early-death path has no checkpoint at all)."""
    try:
        snapshot = graph.get_state(lg_config)
    except Exception:  # noqa: BLE001 — no checkpoint yet (run f7ff6f26 early death)
        return "unknown", {}
    values = snapshot.values or {}
    stage = ",".join(snapshot.next) if snapshot.next else "unknown"
    return stage, {"worktree_paths": values.get("worktree_paths", {}),
                   "commit_shas": values.get("commit_shas", {})}


def _completion_has_evidence(result: dict, *, program_context: bool = False) -> bool:
    """SITE 2 done-gate: a graph completion earns `done` ONLY with a typed
    terminal conclusion. An EMPTY roadmap is the VP's deliberate no-op (E1 —
    empty roadmap routes to END, done) and passes; a NON-EMPTY roadmap that
    resolved NO plan to ship / failed-plan / parked / satisfied verdict is the
    vacuous 'done' defect (battery 0/6 red). Deterministic: list/dict emptiness
    + a \"satisfied_reason\" in plan` membership test, no text heuristics."""
    plans = (result.get("roadmap") or {}).get("plans") or []
    if not plans:
        # E1 empty-roadmap no-op is the VP's deliberate `done` for AD-HOC runs.
        # On a program run (program_id or an attached brief) the issue IS the
        # work order, so an empty roadmap is a vacuous no-op — never done
        # (run f63fda68 resolved 'done' in 46s with no PR, zero verdict rows).
        return not program_context
    if (result.get("shipped") or result.get("failed_plans") or result.get("parked")
            or result.get("already_delivered")):
        return True
    return any(isinstance(p, dict) and "satisfied_reason" in p for p in plans)


def _terminal_evidence(result: dict) -> dict:
    """The graph's final terminal state as a typed evidence payload on the
    FailureRecord (never prose in a log line)."""
    plans = (result.get("roadmap") or {}).get("plans") or []
    return {"shipped": list(result.get("shipped") or []),
            "failed_plans": list(result.get("failed_plans") or []),
            "parked": sorted((result.get("parked") or {}).keys()),
            "roadmap_plan_count": len(plans)}


def _gate_failed_terminal(result: dict) -> bool:
    """run-gate-failure-records-failed: a graph completion that resolved plans ONLY to
    pre-push gate failures — failed_plans present, with NO shipped PR, NO satisfied
    verdict, and NO commit_sha for any failed plan (meaning no PR was ever pushed).
    A pushed PR that was later CI-blocked (commit_sha set) is a plan-level work failure
    with the run still done; a gate rejection before any push is a run-level failure.
    Deterministic: list/dict emptiness + membership tests, no text heuristics."""
    if result.get("shipped") or result.get("already_delivered"):
        return False
    plans = (result.get("roadmap") or {}).get("plans") or []
    if any(isinstance(p, dict) and "satisfied_reason" in p for p in plans):
        return False
    failed = result.get("failed_plans") or []
    if not failed:
        return False
    # A commit_sha on a failed plan means a PR was pushed (CIBlocked path) — the
    # plan failed AFTER push, not at the gate. That is a plan-level work failure;
    # the run stays done (mirrors the pre-existing CIBlocked disposition).
    commit_shas = result.get("commit_shas") or {}
    return not any(commit_shas.get(slug) for slug in failed)


_OUTCOME_RULE = "terminal-status-from-typed-outcome"

_TERMINAL_FAILURE_KINDS = frozenset({
    "run_failure", "work_failure", "run_gate_failed",
    "park_refused", "park_unverified", "satisfied_unverified"})


def _terminal_verdict_from_outcome(
    result: dict, events: list[dict], *, program_context: bool
) -> tuple[str, str | None, str | None]:
    """run-terminal-status-from-typed-outcome: (status, failure_class, reason)
    derived from the run's typed outcome. done ONLY on a shipped PR (the `shipped`
    result channel -- the ship node emits no event, graph.py) or a VERIFIED
    satisfied claim (a satisfied_verdict event whose detail decision=='passed';
    refused/unmapped/not_constructed are NOT verified, graph.py:551/564). An empty
    roadmap on an AD-HOC run keeps the E1 deliberate done. Otherwise failed -- the
    NEWEST terminal-failure event owns class+reason; a bare no-success completion
    is work-class. Deterministic: exact frozenset kind membership + decision
    equality + list order, no text heuristics."""
    if result.get("shipped") or result.get("already_delivered"):
        return ("done", None, None)
    if any(e.get("kind") == "satisfied_verdict"
           and (e.get("detail") or {}).get("decision") == "passed" for e in events):
        return ("done", None, None)
    plans = (result.get("roadmap") or {}).get("plans") or []
    if not plans and not program_context:
        return ("done", None, None)
    for e in reversed(events):
        if e.get("kind") in _TERMINAL_FAILURE_KINDS:
            detail = e.get("detail") or {}
            cls = detail.get("failure_class")
            if cls not in FAILURE_CLASSES:
                cls = "work"
            reason = detail.get("reason") or detail.get("error") or e.get("kind")
            return ("failed", cls, reason)
    return ("failed", "work", "no ship and no verified satisfied claim")


def _failed_plans_text(result: dict) -> str:
    drops = result.get("plan_drop_reasons") or {}
    return "; ".join(f"{s}: {drops.get(s, 'reason_unrecorded')}"
                     for s in (result.get("failed_plans") or []))


def _outcome_failure_record(
    run_id: str, result: dict, events: list[dict], *, failure_class: str, reason: str,
    provisioning: dict
) -> FailureRecord:
    """The FailureRecord for a run that failed from its typed outcome. The class is
    the run's own; the rule carries reason tokens so only a repeat of the same
    failure has an equal signature; the summary comes last because error_tail keeps
    the end."""
    failed = result.get("failed_plans") or []
    drops = result.get("plan_drop_reasons") or {}
    if failed:
        tokens = sorted({drops.get(s, "reason_unrecorded") for s in failed})
        errors = {e["plan_slug"]: e["detail"]["error"] for e in events
                  if e.get("kind") == "work_failure" and e.get("plan_slug") in failed
                  and (e.get("detail") or {}).get("error")}
        text = "\n".join([*(f"{s}: {err}" for s, err in errors.items()),
                          _failed_plans_text(result)])
    elif not (result.get("roadmap") or {}).get("plans"):
        tokens = ["empty_roadmap"]
        text = "empty roadmap: vacuous no-op on a program issue"
    else:
        tokens = ["no_plan_shipped"]
        text = str(reason)
    tail, truncated = error_tail(text)
    return FailureRecord(
        run_id=run_id, stage="graph_complete", error_tail=tail, error_truncated=truncated,
        provisioning=provisioning, failure_class=failure_class,
        classifying_rule=f"{_OUTCOME_RULE}:{','.join(tokens)}")


def main(argv: list[str] | None = None, *, deps: GraphDeps | None = None) -> int:
    # GRAPH-SPEC §1 self-identification: the FIRST act, before argparse, any
    # deps build, or any ledger write, is one greppable stdout line naming
    # WHERE this process resolves — the resolved durable-ledger absolute path
    # (exactly as _build_default_deps resolves it, line 70), the cwd, the
    # interpreter, and the loom install. flush=True so a startup crash after
    # this line still leaves the identification on record.
    print(
        f"loom.core.graph_main self-id: "
        f"ledger={_durable_state_dir() / 'events.jsonl'} "
        f"cwd={os.getcwd()} python={sys.executable} loom={loom.__file__}",
        flush=True,
    )
    parser = argparse.ArgumentParser(prog="loom.core.graph_main",
                                     description="loom graph process (GRAPH-SPEC §1)")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--run", metavar="RUN_ID", help="start a new graph thread for this run")
    group.add_argument("--resume", metavar="RUN_ID", help="resume the run's existing thread")
    args = parser.parse_args(argv)
    run_id = args.run or args.resume

    if deps is None:
        try:
            deps = _build_default_deps(run_id)
        except BoardBackendRefused as exc:
            # The resolver already recorded the typed board_backend_refused (environment
            # class); no board was built, so nothing (Plane included) was reached.
            print(f"loom.core.graph_main: run {run_id} refused: {exc}", file=sys.stderr)
            return 1

    with Session(deps.engine) as session:
        run = session.get(Run, run_id)
    if run is None:
        print(f"loom.core.graph_main: unknown run_id {run_id!r}", file=sys.stderr)
        return 2

    if args.resume and hold_if_local_board_project_missing(
            deps.engine, run_id, path=PATH_GRAPH_MAIN_RESUME):
        print(f"loom.core.graph_main: run {run_id} held — checkpoint project absent from "
              "the local board; not resumed", file=sys.stderr)
        return 0

    # GRAPH-SPEC §1 spawn bookkeeping (soak run 8852c2a6: this was never
    # implemented — the run sat 'queued' with pgid NULL forever): the child
    # records its own group + start time as its FIRST act.
    with Session(deps.engine) as session:
        row = session.get(Run, run_id)
        row.status = RunStatus.running
        row.pgid = os.getpgid(0)
        row.proc_start_ts = deps.now() if deps.now else _time.time()
        row.updated_ts = row.proc_start_ts
        session.add(row)
        session.commit()

    if deps.probe_satisfied is None:
        seam = _resolve_probe_seam(run)
        if seam is not None:
            deps = replace(deps, probe_satisfied=seam)
    if deps.verify_park is None:
        deps = replace(deps, verify_park=_make_park_verifier(run, deps))

    graph = build_graph(deps)
    lg_config = {"configurable": {"thread_id": run_id}}
    try:
        if args.run:
            init: RunState = {"run_id": run_id, "user_id": run.user_id,
                              "need": run.need, "repo_url": run.repo_url,
                              "brief": run.brief, "program_id": run.program_id,
                              "log": []}
            result = graph.invoke(init, config=lg_config)
        else:
            snapshot = graph.get_state(lg_config)
            pending_interrupt = any(t.interrupts for t in snapshot.tasks)
            gate = run.pending_gate or {}
            if gate.get("kind") == MERGE_POLICY_HOLD_KIND and snapshot.next == ("wave_ship",):
                # The approval of the held commit replaces the one recorded at the ship gate.
                # Checkpointed, so a later pause of this step does not ask for it again.
                shown = gate.get("owner_approved_commits", {})
                graph.update_state(lg_config, {"approved_commits": {
                    **snapshot.values.get("approved_commits", {}),
                    **{slug: shown[ref["issue_id"]]
                       for slug, ref in snapshot.values["plane_refs"].items()
                       if ref["issue_id"] in shown}}}, as_node="wave_red_review")
            result = graph.invoke(Command(resume=True) if pending_interrupt else None,
                                  config=lg_config)
    except RunBudgetExceeded as exc:
        # §6.1 QUOTA disposition (B2): the between-node budget guard stopped the
        # run at a safe node boundary because recorded spend >= the effective
        # cap. A HOLD, never a work failure — NO FailureRecord. The durable
        # LangGraph checkpoint holds execution state; pending_gate carries the
        # spend/cap/boundary so the operator sees why. Resume (after raising the
        # cap) re-enters this SAME thread and the guard re-checks green.
        _write_run(deps, run_id, status=RunStatus.quota_paused,
                   pending_gate={"kind": "budget", "spend": exc.spend_tokens,
                                 "cap": exc.cap, "boundary": getattr(exc, "boundary", None)})
        return 0
    except (ResourceUnavailableError, SubstrateResourceUnavailable) as exc:
        # §6.1 RESOURCE disposition: HOLD the run at its checkpoint, never fail
        # it. A substrate limit raised by run_agent (loom.resources) and the
        # graph's own ship-pause both land here. Persist the parsed resume-at
        # (when known) into pending_gate so the reconciler's §7(a) resume-at
        # path re-enters the SAME durable thread. NO failure record.
        resume_gate = (
            {"resume_after": exc.resume_after_ts}
            if exc.resume_after_ts is not None else {}
        )
        resume_gate.update(getattr(exc, "pending_gate", None) or {})
        _write_run(deps, run_id, status=RunStatus.resource_paused,
                   pending_gate=(resume_gate or None))
        return 0
    except Exception as exc:  # noqa: BLE001 — §6.1: an unhandled crash is classified
        # honestly (B40) rather than dull-stamped 'work'; never a silent 'queued'
        # ghost (soak run 8852c2a6: PlaneAPIError crashed the child, no disposition).
        # B60: a durable failure-evidence record on the run-terminal path ITSELF,
        # so the operator reads what died without forensics (motivating run
        # f7ff6f26, which wrote nothing). Built by orchestrator code, typed.
        stage, provisioning = _death_context(graph, lg_config)
        if isinstance(exc, ProvisioningStageError):
            # The checkpoint (if any) points at wave_execute; the provisioning
            # boundary knows the true stage — the record classifies environment.
            stage = exc.stage
        full_text = traceback.format_exc()
        record = build_failure_record(
            run_id=run_id, stage=stage, traceback_text=full_text,
            provisioning=provisioning, exc=exc)
        failure_class = record.failure_class
        if record.substrate_marker_hit:
            # §6.1 RESOURCE disposition reached through a plain exception carrying
            # the pinned substrate-limit text (the CLI's "You've hit your weekly
            # limit" surfacing as a crash instead of ResourceUnavailableError):
            # HOLD the run exactly like the branch above — resource_paused with the
            # parsed resume-at — and keep the typed record (marker + hit flag,
            # decided on the UNTRUNCATED text) as the run_failure evidence. Never a
            # failed/work stamp the reconciler would then have to repause.
            resume_after = parse_reset_ts(f"{full_text}\n{exc}")
            _write_run(deps, run_id, status=RunStatus.resource_paused,
                       failure_class=failure_class,
                       pending_gate=({"resume_after": resume_after}
                                     if resume_after is not None else None))
            if deps.ledger is not None:
                deps.ledger.append(kind="run_failure", run_id=run_id,
                                   detail=record.model_dump())
            print(f"loom.core.graph_main: run {run_id} held (resource: "
                  f"{record.substrate_marker}); resume_after={resume_after}",
                  file=sys.stderr)
            return 0

        if record.unclassified_substrate_hit:
            # unclassified-substrate-limit-pause: the failure text matches the
            # limit/quota/usage shape but NO pinned marker — a novel/unpinned substrate
            # limit. Doctrine: fail loud as a substrate PAUSE (resource_paused), never
            # blame the work. HOLD exactly like the pinned branch above; NO failed/work
            # stamp, NO record_failure/work_failure — one typed event carrying the
            # record (unclassified_shape + captured error_tail as the reason).
            resume_after = parse_reset_ts(f"{full_text}\n{exc}")
            _write_run(deps, run_id, status=RunStatus.resource_paused,
                       failure_class=failure_class,
                       pending_gate=({"resume_after": resume_after}
                                     if resume_after is not None else None))
            if deps.ledger is not None:
                deps.ledger.append(kind=event_run_paused_unclassified_substrate,
                                   run_id=run_id, detail=record.model_dump())
            print(f"loom.core.graph_main: run {run_id} held (unclassified_substrate: "
                  f"{record.unclassified_shape})", file=sys.stderr)
            return 0
        _write_run(deps, run_id, status=RunStatus.failed, failure_class=failure_class)
        if deps.ledger is not None:
            deps.ledger.append(kind="run_failure", run_id=run_id,
                               detail=record.model_dump())
            deps.ledger.record_failure(
                failure_class=failure_class, run_id=run_id,
                classifying_rule=record.classifying_rule,
                detail={"error": f"{type(exc).__name__}: {exc}"[:500],
                        "remedy": REMEDY_HINTS[failure_class]})
        print(f"loom.core.graph_main: run {run_id} failed ({failure_class}): {exc}",
              file=sys.stderr)
        return 1

    interrupts = result.get("__interrupt__")
    if interrupts:
        _write_run(deps, run_id, status=RunStatus.awaiting_approval,
                   pending_gate=dict(interrupts[0].value))
        return 0
    program_run = bool(run.program_id or run.brief)
    if config().terminal_status_from_outcome:
        # run-terminal-status-from-typed-outcome: derive the terminal from the
        # run's typed outcome. Dark by default (knob) so the evidence-gate path
        # below is byte-identical when off. A FAILED verdict short-circuits here;
        # a DONE verdict FALLS THROUGH to the SINGLE evidence-gated RunStatus.done
        # write at the end (graph_main's sole done writer stays intact -- no new
        # done write appears before the _completion_has_evidence gate).
        run_events = [e for e in (deps.ledger.read() if deps.ledger else [])
                      if e.get("run_id") == run_id]
        verdict, cls, reason = _terminal_verdict_from_outcome(
            result, run_events, program_context=program_run)
        if verdict == "failed":
            _write_run(deps, run_id, status=RunStatus.failed, failure_class=cls)
            if deps.ledger is not None:
                deps.ledger.append(
                    kind=event_run_terminal_from_outcome, run_id=run_id,
                    detail={"failure_class": cls, "reason": reason,
                            "terminal_state": _terminal_evidence(result)})
                if program_run:
                    _stage, provisioning = _death_context(graph, lg_config)
                    record = _outcome_failure_record(
                        run_id, result, run_events, failure_class=cls, reason=reason,
                        provisioning={**provisioning,
                                      "terminal_state": _terminal_evidence(result)})
                    deps.ledger.append(kind="run_failure", run_id=run_id,
                                       detail=record.model_dump())
                deps.ledger.record_failure(
                    failure_class=cls, run_id=run_id,
                    classifying_rule=_OUTCOME_RULE,
                    detail={"error": reason, "remedy": REMEDY_HINTS[cls]})
            print(f"loom.core.graph_main: run {run_id} terminal-from-outcome "
                  f"({cls}) -- failed: {reason}", file=sys.stderr)
            return 1
    if _gate_failed_terminal(result):
        # run-gate-failure-records-failed: the graph resolved plans ONLY to gate/work
        # failures (failed_plans present, no shipped PR, no satisfied verdict). That is
        # a FAILED run, never done — route through the SAME failed path as §6.1 with the
        # terminal state as typed evidence and a typed event carrying the failure class.
        _stage, provisioning = _death_context(graph, lg_config)
        provisioning = {**provisioning, "terminal_state": _terminal_evidence(result)}
        record = build_failure_record(
            run_id=run_id, stage="graph_complete", traceback_text="",
            provisioning=provisioning,
            exc=RuntimeError("gate failure: no PR shipped and no satisfied verdict"))
        record = record.model_copy(update={"error_tail": _failed_plans_text(result)})
        _write_run(deps, run_id, status=RunStatus.failed,
                   failure_class=record.failure_class)
        if deps.ledger is not None:
            deps.ledger.append(
                kind=event_run_gate_failed, run_id=run_id,
                detail={"failure_class": record.failure_class,
                        "reason": "gate failure: no ship, no satisfied verdict",
                        "failed_plans": list(result.get("failed_plans") or []),
                        "terminal_state": _terminal_evidence(result)})
            deps.ledger.append(kind="run_failure", run_id=run_id,
                               detail=record.model_dump())
            deps.ledger.record_failure(
                failure_class=record.failure_class, run_id=run_id,
                classifying_rule=record.classifying_rule,
                detail={"error": "gate failure: run resolved only to failed plans",
                        "remedy": REMEDY_HINTS[record.failure_class]})
        print(f"loom.core.graph_main: run {run_id} gate-failed "
              f"({record.failure_class}) — failed", file=sys.stderr)
        return 1
    if not _completion_has_evidence(result, program_context=program_run):
        # SITE 2 done-gate: a completion with no typed terminal conclusion is the
        # vacuous 'done' defect (battery 0/6 red) — a WORK-class failure with the
        # final state as typed evidence, never done. Two shapes reach here: a
        # non-empty roadmap that resolved nothing, and (run f63fda68) a PROGRAM
        # run whose VP emitted an EMPTY roadmap — on a program issue the issue IS
        # the work order, so a zero-artifact 'done' is a vacuous no-op (E1 stays
        # done ONLY for ad-hoc runs). Mirrors the §6.1 terminal-failure path.
        _stage, provisioning = _death_context(graph, lg_config)
        if program_run and not (result.get("roadmap") or {}).get("plans"):
            reason = "vacuous no-op on a program issue"
            record_error = reason
            provisioning = {**provisioning, "vp_final": result.get("roadmap") or {}}
        else:
            reason = "graph completed with no ship, satisfied, or typed no-op evidence"
            record_error = "vacuous completion: no done-evidence"
            provisioning = {**provisioning, "terminal_state": _terminal_evidence(result)}
        record = build_failure_record(
            run_id=run_id, stage="graph_complete", traceback_text="",
            provisioning=provisioning, exc=RuntimeError(reason))
        _write_run(deps, run_id, status=RunStatus.failed,
                   failure_class=record.failure_class)
        if deps.ledger is not None:
            deps.ledger.append(kind="run_failure", run_id=run_id,
                               detail=record.model_dump())
            deps.ledger.record_failure(
                failure_class=record.failure_class, run_id=run_id,
                classifying_rule=record.classifying_rule,
                detail={"error": record_error,
                        "remedy": REMEDY_HINTS[record.failure_class]})
        print(f"loom.core.graph_main: run {run_id} completed with no evidence "
              f"(work) — failed", file=sys.stderr)
        return 1
    _write_run(deps, run_id, status=RunStatus.done, clear_gate=True)
    return 0


if __name__ == "__main__":
    from loom.config import load_env

    load_env()  # entrypoint-only .env load (config() itself is env-pure)
    raise SystemExit(main())
