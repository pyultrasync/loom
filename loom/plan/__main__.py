"""python -m loom.plan run — production entrypoint for the B49 planning pipeline.

run_planning (loom/plan/pipeline.py) and persist_plan (loom/plan/persist.py) shipped as
library-only inventory (b49b); this module is their real caller. Load a ProgramBrief
JSON, drive run_planning with loom's model transport, and on an approved plan persist it
into Plane + issue_edges, printing the typed PersistResult. --dry-run stops after the
review verdict and persists nothing. Model/DB/Plane surfaces are injectable so all three
paths are hermetically testable (tests/test_plan_cli.py).
"""

from __future__ import annotations

import argparse
import contextlib
import os
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session, select

from loom import escalation_answer, owner_cancel, owner_resume
from loom.board_backend import (
    REFUSAL_REASON,
    BoardBackendRefused,
    build_board,
    resolve_board_backend,
)
from loom.config import config, load_env
from loom.core.agent_sandbox import AgentSandboxUnavailableError
from loom.core.events import (
    EventLedger,
    event_board_save_refused,
    event_brief_missing_target_checkout,
    event_brief_shape_normalized,
    event_brief_shape_refused,
    event_grounding_preflight_findings_shadowed,
    event_grounding_preflight_refused,
    event_halted_program_name_check_failed,
    event_halted_program_name_refused,
    event_library_switch_pair_half_on_observed,
    event_library_switch_pair_refused,
    event_planning_checkout_not_a_repo,
    event_planning_plane_preflight_skipped,
    event_planning_plane_unreachable_refused,
    event_planning_planned_against_commit,
    event_planning_review_round,
    event_planning_transport_unparseable,
    event_planning_usage_record_failed,
    event_planning_usage_recorded,
    event_program_halt_cleared,
    event_program_run_command_failed,
    event_program_single_owner_refused,
)
from loom.core.failures import classify_failure_with_rule
from loom.core.preflight import (
    PLANE_REACH_REACHABLE,
    PLANE_REACH_SKIPPED_SWITCH_OFF,
    PLANE_REACH_UNREACHABLE,
    check_plane_reachable,
)
from loom.core.transports import AgentResult, run_agent
from loom.plan.battery_author import BatteryStageError, run_battery_authoring
from loom.plan.brief_shape import BriefShapeRefusal, BriefShapeRefusalReason, normalize_brief
from loom.plan.checkout_sync import (
    REFUSED_DIRTY,
    REFUSED_DIVERGED,
    REFUSED_LOCK_RESYNC,
    sync_checkout_ff,
)
from loom.plan.checkpoint import (
    brief_fingerprint,
    record_battery_checkpoint,
    record_planning_checkpoint,
    resume_load_planning,
    resume_skip_battery,
)
from loom.plan.contracts import ProgramBrief, run_brief_of
from loom.plan.edges import (
    clear_halt,
    clear_hold,
    get_hold,
    get_program_source,
    list_halts,
    program_exists,
    release_hold,
    set_hold,
)
from loom.plan.execute_bindings import (
    MissingTargetRepoError,
    launch_order,
    resolve_repo,
    runner_launch,
)
from loom.plan.executor import (
    HALT_ACKNOWLEDGED_AT_RESUME,
    execute_program,
    halting_blockers,
    ledger_escalate,
    program_tick_drive,
)
from loom.plan.grounding_preflight import check_grounding
from loom.plan.lease import AlreadyExecuting, program_lease, program_lease_dir
from loom.plan.local_board_program_hold import (
    OP_RELEASE,
    OP_RESUME,
    PATH_EXECUTE,
    PATH_TICK,
    hold_if_program_nodes_missing,
    refuse_resume_if_nodes_missing,
)
from loom.plan.persist import (
    RecordedSaveRefused,
    SingleOwnerConflict,
    dead_blocked_issue_ids,
    halted_name_matches,
    persist_plan,
    program_deliverables,
    read_approved_plan,
    single_owner_conflicts,
    source_brief,
    unfinished_issue_ids,
    would_own,
    write_approved_plan,
    write_planning_escalation,
)
from loom.plan.pipeline import PlanEscalation, Transport, run_planning
from loom.plan.program_run import (
    EXIT_CODES,
    FinalState,
    ProgramOutcome,
    ProgramRunDied,
    ProgramRunHeld,
    StderrTee,
    delivery_refs,
    follow_program,
    held_aware_poll,
    render_outcome,
    server_is_driving,
    with_recorded_reasons,
)
from loom.plan.status_cmd import run_status
from loom.plane.client import PlaneClient
from loom.plane.schemas import PlaneAPIError
from loom.runner import Runner
from loom.storage import (
    BATTERY_AUTHOR_ROLE,
    PROGRAM_PLANNER_ROLE,
    User,
    init_db,
    make_engine,
    record_quota,
)
from loom.workspace.isolation import Workspace


def _cli_transport(
    model: str,
    *,
    record: Callable[[AgentResult, str], None] | None = None,
    run: Callable[..., AgentResult] | None = None,
) -> Transport:
    """Adapt loom's EXISTING model transport to the pipeline's Transport shape.

    The graph roles invoke the ONE run_agent() wrapper (loom/core/graph.py `_agent`
    -> `deps.run_agent`); this REUSES that exact wrapper — no new transport — mapping
    the role's {system_brief, user_payload} pair to one prompt string and running it in
    a throwaway scratch workspace (planning needs no repo checkout, mirroring
    graph._throwaway_workspace). Returns the raw model text run_planning parses.
    record= (called with the AgentResult and prompt text after each call) and run= (in
    place of run_agent) are optional seams; both None == the plain transport."""

    def _transport(prompt: dict[str, str]) -> str:
        workspace = Workspace(
            path=Path(tempfile.mkdtemp(prefix="loom-plan-")),
            branch="",
            mode="throwaway",
            lease_id="",
        )
        text = f"{prompt['system_brief']}\n\n{prompt['user_payload']}"
        result = (run or run_agent)(workspace, text, model=model)
        if record is not None:
            record(result, text)
        return result.text

    return _transport


def _usage_recorder(engine, ledger, brief: ProgramBrief, role: str, model: str):
    """One quota_ledger row per planning call; attribution rides the brief (program,
    user_id), never ambient state. A miss or DB failure emits a typed event and returns
    — it never fails the planning call."""
    program = str(brief.config_answers.get("program") or "")
    user_id = str(brief.config_answers.get("user_id") or "")

    def _record(result: AgentResult, prompt_text: str) -> None:
        detail = {"program": program, "role": role, "model": model}
        if not program:
            ledger.append(
                kind=event_planning_usage_record_failed, run_id=program, plan_slug=program,
                detail={**detail, "reason": "brief names no program (config_answers['program'])"},
            )
            return
        try:
            with Session(engine) as session:
                record_quota(
                    session, user_id=user_id, run_id=program,
                    input_tokens=result.usage.input_tokens,
                    output_tokens=result.usage.output_tokens,
                    input_chars=len(prompt_text), role=role, model=model,
                    cache_read_input_tokens=result.usage.cache_read_input_tokens,
                    cache_creation_input_tokens=result.usage.cache_creation_input_tokens,
                )
        except (SQLAlchemyError, OSError) as exc:
            ledger.append(
                kind=event_planning_usage_record_failed, run_id=program, plan_slug=program,
                detail={**detail, "reason": str(exc)[:400]},
            )
            return
        ledger.append(
            kind=event_planning_usage_recorded, run_id=program, plan_slug=program,
            detail={
                **detail,
                "input_tokens": result.usage.input_tokens,
                "output_tokens": result.usage.output_tokens,
            },
        )

    return _record


def _planning_transports(
    brief: ProgramBrief,
    model: str,
    *,
    engine: Any | None = None,
    ledger: Any | None = None,
    run: Callable[..., AgentResult] | None = None,
) -> tuple[Transport, Transport]:
    """(planning, battery) transports; each records one quota_ledger row per call under its own role."""
    if engine is None:
        engine = make_engine(config().database_url)
        init_db(engine)
    if ledger is None:
        ledger = EventLedger(Path(config().graph_checkpoint_path).parent / "events.jsonl")
    return (
        _cli_transport(
            model, run=run,
            record=_usage_recorder(engine, ledger, brief, PROGRAM_PLANNER_ROLE, model),
        ),
        _cli_transport(
            model, run=run,
            record=_usage_recorder(engine, ledger, brief, BATTERY_AUTHOR_ROLE, model),
        ),
    )


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m loom.plan")
    sub = parser.add_subparsers(dest="command", required=True)
    run_p = sub.add_parser("run", help="drive run_planning from a ProgramBrief JSON")
    run_p.add_argument("--brief", required=True, help="path to a ProgramBrief JSON file")
    run_p.add_argument(
        "--dry-run",
        action="store_true",
        help="stop after the review verdict; print the plan, persist nothing",
    )
    rp_p = sub.add_parser(
        "run-program",
        help="plan a brief, start the program and follow it to its final or held state",
    )
    rp_target = rp_p.add_mutually_exclusive_group(required=True)
    rp_target.add_argument("--brief", help="path to a ProgramBrief JSON file")
    rp_target.add_argument(
        "--program",
        help="id of an existing program: only follow it; plan, start and write nothing",
    )
    ex_p = sub.add_parser("execute", help="drive a persisted program through the runner")
    ex_p.add_argument(
        "--program", required=True, help="persisted program id (== Plane project id)"
    )
    ex_p.add_argument(
        "--brief", required=True,
        help="ProgramBrief JSON supplying config_answers.repo (the target repo)",
    )
    ex_p.add_argument(
        "--dry-run", action="store_true",
        help="print the topological launch order; launch nothing",
    )
    tick_p = sub.add_parser(
        "tick", help="drive ONE live tick of a persisted program via program_tick"
    )
    tick_p.add_argument(
        "--program", required=True, help="persisted program id (== Plane project id)"
    )
    tick_p.add_argument(
        "--brief", required=True,
        help="ProgramBrief JSON supplying config_answers.repo (the target repo)",
    )
    hold_p = sub.add_parser("hold", help="set a durable operator hold on a program")
    hold_p.add_argument(
        "--program", required=True, help="persisted program id (== Plane project id)"
    )
    hold_p.add_argument(
        "--reason", required=True, help="operator-facing hold reason (stored verbatim)"
    )
    resume_p = sub.add_parser("resume", help="clear a durable operator hold on a program")
    resume_p.add_argument(
        "--program", required=True, help="persisted program id (== Plane project id)"
    )
    release_p = sub.add_parser(
        "release", help="release a held program, recording the actor and reason"
    )
    release_p.add_argument(
        "--program", required=True, help="persisted program id (== Plane project id)"
    )
    release_p.add_argument(
        "--actor", required=True, help="who is releasing the hold (recorded verbatim)"
    )
    release_p.add_argument(
        "--reason", required=True, help="why the hold is released (recorded verbatim)"
    )
    status_p = sub.add_parser("status", help="print the status picture for a program")
    status_p.add_argument(
        "--program", required=True, help="persisted program id (== Plane project id)"
    )
    persist_p = sub.add_parser(
        "persist",
        help="persist-only: read a durable approved-plan file and retry persistence",
    )
    persist_p.add_argument(
        "--plan", required=True,
        help="path to a durable approved-plan JSON file written write-ahead by `run`",
    )
    answer_p = sub.add_parser(
        "answer-escalation",
        help="answer a waiting VP escalation (dark, ESCALATION_ANSWER)",
    )
    answer_p.add_argument("--run", required=True, help="run id waiting on the VP escalation")
    answer_p.add_argument(
        "--actor", required=True, help="acting loom user id; must be the run's owner")
    answer_p.add_argument(
        "--answer", required=True, help="answer text written to the escalation issue")
    resume_blocked_p = sub.add_parser(
        "resume-blocked",
        help="owner resume of a run paused on a Blocked issue (dark, OWNER_RESUME_BLOCKED)",
    )
    resume_blocked_p.add_argument("--run", required=True, help="run id paused on the Blocked issue")
    resume_blocked_p.add_argument(
        "--issue", required=True, help="board issue id the run is paused on")
    resume_blocked_p.add_argument(
        "--actor", required=True, help="acting loom user id; must be the run's owner")
    cancel_run_p = sub.add_parser(
        "cancel-run",
        help="owner cancel of a NOT-executing run",
    )
    cancel_run_p.add_argument("--run", required=True, help="run id to cancel")
    cancel_run_p.add_argument(
        "--actor", required=True, help="acting loom user id; must be the run's owner")
    switch_p = sub.add_parser(
        "switch-report",
        help="read-only: classify every registered switch from its fire evidence",
    )
    switch_p.add_argument(
        "--ledger", default=None,
        help="event ledger JSONL (default: work/state/events.jsonl beside the checkpoint)",
    )
    summary_p = sub.add_parser(
        "ledger-summary",
        help="read-only: failures by stage and class plus token spend over a period",
    )
    summary_p.add_argument(
        "--since", type=float, default=None,
        help="period start, epoch seconds (default: --until minus 24h)")
    summary_p.add_argument(
        "--until", type=float, default=None,
        help="period end (exclusive), epoch seconds (default: now)")
    summary_p.add_argument(
        "--recurring-signatures", action="store_true", default=False,
        help="opt-in: append failure signatures seen 2+ times in the period, with counts")
    summary_p.add_argument(
        "--ledger", default=None,
        help="event ledger JSONL (default: work/state/events.jsonl beside the checkpoint)",
    )
    record_p = sub.add_parser(
        "round-record",
        help="write record.md beside a finished evaluation round's manifest: every pass "
             "criterion with its evidence, wall clock and tokens (stores are only read)",
    )
    record_p.add_argument("manifest", type=Path, help="manifest.json of the round")
    return parser.parse_args(argv)


def _planning_ledger(ledger: Any, slug: str):
    """Adapt the durable EventLedger to run_planning's ``ledger=`` seam so the CLI
    path lands the SAME typed events the server path does: each bounded
    planner<->reviewer round (event_planning_review_round: round, findings, repeat)
    and each unparseable transport body before its re-ask
    (event_planning_transport_unparseable: stage, attempt, error). Before this the
    CLI passed the pipeline's no-op seam and program 4 attempt 15 escalated with no
    review-round trail in work/state/events.jsonl."""
    def _record(rec: dict[str, Any]) -> None:
        if rec.get("kind") == event_planning_review_round:
            detail = {"round": rec["round"], "findings": rec["findings"],
                      "repeat": rec["repeat"]}
            kind = event_planning_review_round
        else:
            detail = {k: v for k, v in rec.items() if k != "kind"}
            kind = rec.get("kind") or event_planning_transport_unparseable
        ledger.append(kind=kind, run_id=slug, plan_slug=slug, detail=detail)

    return _record


def _persist_ledger(ledger: Any, slug: str):
    """Adapt the durable EventLedger to persist_plan's dict ``ledger=`` seam so a
    TYPED persist note (one carrying ``kind`` — the program_single_owner_refused
    refusal) lands on work/state/events.jsonl. The pre-existing kind-less
    best-effort notes (echo failure, no-repo source) are dropped exactly as the
    no-op default dropped them, so the knob-off CLI path is byte-identical."""
    def _record(rec: dict[str, Any]) -> None:
        kind = rec.get("kind")
        if not kind:
            return
        detail = {k: v for k, v in rec.items() if k != "kind"}
        ledger.append(kind=kind, run_id=slug, plan_slug=slug, detail=detail)

    return _record


BOARD_SAVE_REFUSED = "refused"
BOARD_SAVE_UNREACHABLE = "unreachable"


def _save_to_board(plan: Any, plane_client: Any, engine: Any, ledger: Any, slug: str, *,
                   artifact: Path, command: str,
                   on_saved: Callable[[str], None] | None = None) -> int:
    """Persist an approved plan to the board. `run` and `persist` both call this, so their
    refusal paths cannot diverge. Only board errors are caught: a PlaneAPIError reply is
    `refused`, an httpx.TransportError is `unreachable`. Either one gives exactly one typed
    board_save_refused event, one stderr line and exit 1. The approved-plan artifact is
    never touched, so `persist --plan <artifact>` can retry. Every other exception
    propagates unchanged. ``on_saved`` receives the program id once the save succeeded."""
    try:
        result = persist_plan(plan, plane_client, engine,
                              ledger=_persist_ledger(ledger, slug))
    except (SingleOwnerConflict, RecordedSaveRefused) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (PlaneAPIError, httpx.TransportError) as exc:
        is_reply = isinstance(exc, PlaneAPIError)
        refusal = BOARD_SAVE_REFUSED if is_reply else BOARD_SAVE_UNREACHABLE
        failure_class, rule = classify_failure_with_rule(exc)
        error = " ".join(str(exc).split())[:400]
        ledger.append(
            kind=event_board_save_refused, run_id=slug, plan_slug=slug,
            detail={"command": command, "refusal_class": refusal,
                    "failure_class": failure_class, "classifying_rule": rule,
                    "error": error, "http_status": exc.status if is_reply else None,
                    "artifact": str(artifact)},
        )
        print(f"board save {refusal} ({failure_class}): {error}; approved plan kept at "
              f"{artifact} (retry: python -m loom.plan persist --plan {artifact})",
              file=sys.stderr)
        return 1
    print(f"program_id: {result.program_id}")
    print(f"issues: {len(result.issue_ids)}")
    print(f"edges: {result.edges_created}")
    if on_saved is not None:
        on_saved(result.program_id)
    return 0


def _switch_report(args: argparse.Namespace) -> int:
    """Read-only switch fire-evidence report: one typed row per registered switch
    (fired/within_soak/dormant/no_recording_point) or an explicit inapplicable
    outcome. Writes nothing to the registry, the ledger or any state; exits 0."""
    from loom import switch_registry
    path = (Path(args.ledger) if args.ledger
            else Path(config().graph_checkpoint_path).parent / "events.jsonl")
    report = switch_registry.classify_switch_fires(
        switch_registry.SWITCH_REGISTRY, path, now=time.time)
    print(switch_registry.render_switch_fire_report(report))
    return 0


def _ledger_summary(args: argparse.Namespace, *, engine: Any | None = None) -> int:
    """Read-only period summary: the B6 aggregator's failures by stage and failure
    class plus token spend over [since, until). Writes nothing; exits 0."""
    from loom.ledger_summary_report import ledger_summary_report
    path = (Path(args.ledger) if args.ledger
            else Path(config().graph_checkpoint_path).parent / "events.jsonl")
    until = args.until if args.until is not None else time.time()
    since = args.since if args.since is not None else until - 86400.0
    if engine is None:
        engine = make_engine(config().database_url)
        init_db(engine)
    print(ledger_summary_report(engine, path, period_start=since, period_end=until,
                                recurring=args.recurring_signatures))
    return 0


def _open_existing_store(engine: Any | None) -> Any:
    """An engine on the run database that never creates or migrates it; an absent sqlite
    file raises FileNotFoundError."""
    engine = engine or make_engine(config().database_url)
    if engine.url.get_backend_name() == "sqlite" and not Path(engine.url.database).is_file():
        raise FileNotFoundError(f"no run database at {engine.url.database}")
    return engine


def _round_record(args: argparse.Namespace, *, engine: Any | None = None) -> int:
    """Write the record of one evaluation round. The database is never created or migrated:
    an absent or unreadable one is refused (exit 2), as is an unreadable manifest."""
    from loom.eval_record import write_round_record
    try:
        print(write_round_record(_open_existing_store(engine), args.manifest))
    except (OSError, ValueError, SQLAlchemyError) as exc:
        print(f"round-record refused: {exc}", file=sys.stderr)
        return 2
    return 0


def _program_backend(ledger: Any | None, run_id: str) -> str:
    """ONE resolution of BOARD_BACKEND for a program command that builds its own board.
    This is the server's resolver (loom.board_backend.resolve_board_backend), never a
    second one. It emits board_backend_resolved, or emits board_backend_refused and
    raises BoardBackendRefused before any board is built."""
    if ledger is None:
        ledger = EventLedger(Path(config().graph_checkpoint_path).parent / "events.jsonl")
    return resolve_board_backend(config().board_backend, ledger, run_id=run_id)


def _program_board(backend: str, engine: Any) -> Any:
    """Build the board for the resolved backend with the server's factory (build_board).
    The Plane seam stays this module's PlaneClient name, so the existing CLI patch
    points keep working."""
    return build_board(backend, engine, plane_factory=PlaneClient)


def _board_refused(exc: BoardBackendRefused) -> int:
    """Write one stderr line naming the typed refusal (the event is already on the
    ledger), then return exit 1."""
    print(f"program command refused: {exc} (reason: {REFUSAL_REASON})", file=sys.stderr)
    return 1


#: library-switch-pair-mismatch-refusal: typed reason carried by both library-switch-pair events.
LIBRARY_SWITCH_PAIR_HALF_ON = "library_switch_pair_half_on"


def _library_switch_pair_half(brief: ProgramBrief) -> tuple[str, str] | None:
    """(switch_on, switch_off) .env knob names when ``brief`` declares library_deliverable and
    EXACTLY ONE of WIRING_LIBRARY_TEST_CREDIT / BATTERY_LIBRARY_TEST_BINDING is on; None for an
    undeclared brief or a matched pair (both on / both off) -- those paths emit nothing so they
    stay byte-identical. Pure: bool reads of config() only."""
    if brief.library_deliverable is not True:
        return None
    gate_on = config().wiring_library_test_credit
    author_on = config().battery_library_test_binding
    if gate_on == author_on:
        return None
    if gate_on:
        return "WIRING_LIBRARY_TEST_CREDIT", "BATTERY_LIBRARY_TEST_BINDING"
    return "BATTERY_LIBRARY_TEST_BINDING", "WIRING_LIBRARY_TEST_CREDIT"


def _refuse_halted_name(engine: Any, ledger: Any, *, brief: ProgramBrief, command: str) -> bool:
    """halted-program-name-preplan-refusal (caller gates on the knob): True = refused. A
    brief whose program slug + repo match a durably halted program (halted_name_matches,
    the save-time adoption match) lands ONE typed halted_program_name_refused naming each
    program, its halt reason and the ways forward, one stderr line; the caller exits 1
    before any planner call or board write. A lookup that raises SQLAlchemyError lands
    typed halted_program_name_check_failed and ALSO refuses (fail closed: save reads the
    same store)."""
    slug = str(brief.config_answers.get("program") or "").strip()
    repo = str(brief.config_answers.get("repo") or "").strip()
    try:
        with Session(engine) as session:
            matches = halted_name_matches(session, repo=repo, slug=slug,
                                          ledger=_persist_ledger(ledger, slug))
    except SQLAlchemyError as exc:
        reason = " ".join(str(exc).split())[:400]
        ledger.append(kind=event_halted_program_name_check_failed, run_id=slug, plan_slug=slug,
                      detail={"command": command, "repo": repo, "slug": slug,
                              "reason": reason, "disposition": "refused"})
        print(f"{command} refused: halted-program lookup failed: {reason}", file=sys.stderr)
        return True
    if not matches:
        return False
    ways = [f"python -m loom.plan resume --program {m['program_id']}" for m in matches]
    ways.append("choose a new program name (config_answers['program'])")
    ledger.append(kind=event_halted_program_name_refused, run_id=slug, plan_slug=slug,
                  detail={"command": command, "repo": repo, "slug": slug,
                          "halted_programs": matches, "ways_forward": ways})
    names = ", ".join(f"{m['program_id']} (halt: {m['reason']})" for m in matches)
    print(f"{command} refused: program {slug!r} on repo {repo!r} matches durably halted "
          f"program(s) {names}; ways forward: " + " | ".join(ways), file=sys.stderr)
    return True


#: Where a person reads their own loom user id; ends every user id refusal.
_USER_ID_HINT = ("sign in to the loom server in a browser, open its /api/me page and copy the "
                 "id value (http://localhost:5757/api/me by default)")


def _brief_user_id(engine: Any, given: object) -> str:
    """The user a brief's runs belong to: the given id when it is exactly one of this server's
    users, or the only user when the brief gives none (absent, null or blank). Anything else
    raises BriefShapeRefusal; a near match is never guessed."""
    missing = given is None or (isinstance(given, str) and not given.strip())
    with Session(engine) as session:
        if missing:
            ids = session.exec(select(User.id).limit(2)).all()
            if len(ids) == 1:
                return ids[0]
        elif isinstance(given, str) and session.get(User, given) is not None:
            return given
    if missing:
        who = "more than one user" if ids else "no users"
        raise BriefShapeRefusal(
            reason=BriefShapeRefusalReason.USER_ID_MISSING, field="config_answers.user_id",
            detail=f"the brief gives no user id and this server has {who}, so it cannot tell "
                   f"who owns the runs; {_USER_ID_HINT}")
    raise BriefShapeRefusal(
        reason=BriefShapeRefusalReason.USER_ID_UNKNOWN, field="config_answers.user_id",
        detail=f"{given!r} matches no user of this server; {_USER_ID_HINT}")


def main(
    argv: list[str] | None = None,
    *,
    transport: Transport | None = None,
    plane_client: Any | None = None,
    engine: Any | None = None,
    runner: Any | None = None,
    launch: Any | None = None,
    ledger: Any | None = None,
    battery_verify: Any | None = None,
    battery_root: Any | None = None,
    proof_dir: Any | None = None,
    sleep: Callable[[float], None] | None = None,
    on_saved: Callable[[str], None] | None = None,
    on_outcome: Callable[[ProgramOutcome, str], None] | None = None,
) -> int:
    """Entry point. Returns a process exit code (0 success, 1 escalation/block).
    ``sleep`` is the wait seam of `run-program`; ``on_saved`` receives the program id when
    `run` has saved its plan to the board. ``on_outcome`` receives the final ProgramOutcome
    and the program id ('' when none started) of `run-program`; an interrupt reports none."""
    args = _parse_args(argv)
    # ENTRYPOINT: load .env per the config doctrine (config() itself never touches
    # .env — hermeticity rule, config.py load_env docstring). Missing this line cost
    # dogfood runs 1-9 their Plane workspace slug: /workspaces//projects/ -> 404.
    # Under pytest (PYTEST_CURRENT_TEST set) we roll back any new keys added by
    # load_env() so that .env values do not bleed into subsequent tests (load_env
    # docstring: "tests that monkeypatch os.environ are hermetic by construction").
    # load_env() is always called so tests that patch M.load_env can verify it ran.
    _in_test = "PYTEST_CURRENT_TEST" in os.environ
    _env_keys_before = set(os.environ.keys()) if _in_test else None
    load_env()
    if _in_test and _env_keys_before is not None:
        for _k in set(os.environ.keys()) - _env_keys_before:
            del os.environ[_k]
    if args.command == "switch-report":
        return _switch_report(args)
    if args.command == "ledger-summary":
        return _ledger_summary(args, engine=engine)
    if args.command == "round-record":
        return _round_record(args, engine=engine)
    if args.command == "status":
        if engine is None:
            engine = make_engine(config().database_url)
            init_db(engine)
        if plane_client is None:
            try:
                plane_client = _program_board(_program_backend(ledger, args.program), engine)
            except BoardBackendRefused as exc:
                return _board_refused(exc)
        return run_status(
            args.program,
            engine=engine,
            plane_client=plane_client,
            battery_root=battery_root,
            proof_dir=proof_dir,
        )
    if args.command == "run-program":
        return _run_program(
            args, transport=transport, plane_client=plane_client, engine=engine,
            runner=runner, launch=launch, ledger=ledger, battery_verify=battery_verify,
            battery_root=battery_root, proof_dir=proof_dir, sleep=sleep,
            on_outcome=on_outcome,
        )
    if args.command == "execute":
        return _execute(
            args, plane_client=plane_client, engine=engine,
            runner=runner, launch=launch, ledger=ledger,
        )
    if args.command == "tick":
        return _tick(
            args, plane_client=plane_client, engine=engine,
            runner=runner, launch=launch, ledger=ledger,
        )
    if args.command in ("hold", "resume"):
        return _hold(args, engine=engine, ledger=ledger)
    if args.command == "release":
        return _release(args, engine=engine, ledger=ledger)
    if args.command == "answer-escalation":
        return _answer_escalation(args, plane_client=plane_client, engine=engine,
                                  runner=runner, ledger=ledger)
    if args.command == "resume-blocked":
        return _resume_blocked(args, plane_client=plane_client, engine=engine, ledger=ledger)
    if args.command == "cancel-run":
        return _cancel_run(args, engine=engine, runner=runner, ledger=ledger)
    if args.command == "persist":
        return _persist(args, plane_client=plane_client, engine=engine)
    brief = ProgramBrief.model_validate_json(Path(args.brief).read_text())
    try:
        brief, _shape_norms = normalize_brief(brief)
    except BriefShapeRefusal as exc:
        if ledger is None:
            ledger = EventLedger(
                Path(config().graph_checkpoint_path).parent / "events.jsonl"
            )
        _slug = str(brief.config_answers.get("program") or "")
        ledger.append(
            kind=event_brief_shape_refused, run_id=_slug, plan_slug=_slug,
            detail={"reason": exc.reason.value, "field": exc.field, "detail": exc.detail},
        )
        print(f"planning refused: brief shape: {exc}", file=sys.stderr)
        return 1
    if _shape_norms:
        if ledger is None:
            ledger = EventLedger(
                Path(config().graph_checkpoint_path).parent / "events.jsonl"
            )
        _slug = str(brief.config_answers.get("program") or "")
        for _norm in _shape_norms:
            ledger.append(
                kind=event_brief_shape_normalized, run_id=_slug, plan_slug=_slug,
                detail={"field": _norm.field, "before": _norm.before, "after": _norm.after},
            )
    # library-switch-pair-mismatch-refusal: a declared library brief with exactly one library
    # switch on is a half mode. LIBRARY_SWITCH_PAIR_REFUSAL on -> typed refusal before any model
    # call; off -> one typed observation and planning proceeds. Undeclared brief / matched pair ->
    # nothing emitted (byte-identical).
    _lib_half = _library_switch_pair_half(brief)
    if _lib_half is not None:
        if ledger is None:
            ledger = EventLedger(
                Path(config().graph_checkpoint_path).parent / "events.jsonl"
            )
        _slug = str(brief.config_answers.get("program") or "")
        _lib_detail = {"reason": LIBRARY_SWITCH_PAIR_HALF_ON,
                       "switch_on": _lib_half[0], "switch_off": _lib_half[1]}
        if config().library_switch_pair_refusal:
            ledger.append(kind=event_library_switch_pair_refused, run_id=_slug,
                          plan_slug=_slug, detail=_lib_detail)
            print(f"planning refused: library brief with {_lib_half[0]} on but "
                  f"{_lib_half[1]} off (LIBRARY_SWITCH_PAIR_REFUSAL)", file=sys.stderr)
            return 1
        ledger.append(kind=event_library_switch_pair_half_on_observed, run_id=_slug,
                      plan_slug=_slug, detail=_lib_detail)
    if config().halted_program_name_preplan_refusal:
        if engine is None:
            engine = make_engine(config().database_url)
            init_db(engine)
        if ledger is None:
            ledger = EventLedger(
                Path(config().graph_checkpoint_path).parent / "events.jsonl"
            )
        if _refuse_halted_name(engine, ledger, brief=brief, command="run"):
            return 1
    _backend = ""
    # dry-run and saving runs share ONE board-value check before any planning spend.
    if plane_client is None:
        try:
            _backend = _program_backend(
                ledger, str(brief.config_answers.get("program") or ""))
        except BoardBackendRefused as exc:
            return _board_refused(exc)
    battery_transport = transport
    if transport is None:
        transport, battery_transport = _planning_transports(
            brief, config().planner_model, engine=engine, ledger=ledger)
    slug = str(brief.config_answers.get("program") or "")
    # program-plan-plane-reachability-preflight (dark, PLAN_PLANE_REACHABILITY_PREFLIGHT): a
    # saving run probes Plane once (read-only probe_served = GET workspace projects list, a served endpoint; an HTTP error reply refuses like unreachable)
    # BEFORE any model call; unreachable STOPS planning with a typed, §6.1-classified
    # reason. Off == byte-identical (no probe, no ledger, no event).
    def _plane_probe() -> None:
        if plane_client is not None:
            plane_client.probe_served()
            return
        own = _program_board(_backend, engine)
        try:
            own.probe_served()
        finally:
            own.close()

    _reach = check_plane_reachable(dry_run=bool(args.dry_run), probe=_plane_probe)
    if _reach.verdict not in (PLANE_REACH_SKIPPED_SWITCH_OFF, PLANE_REACH_REACHABLE):
        if ledger is None:
            ledger = EventLedger(
                Path(config().graph_checkpoint_path).parent / "events.jsonl"
            )
        if _reach.verdict == PLANE_REACH_UNREACHABLE:
            ledger.append(
                kind=event_planning_plane_unreachable_refused, run_id=slug, plan_slug=slug,
                detail={"reason": _reach.verdict, "failure_class": _reach.failure_class,
                        "classifying_rule": _reach.classifying_rule, "error": _reach.error,
                        "http_status": _reach.http_status,
                        "plane_base_url": config().plane_base_url},
            )
            ledger.record_failure(
                failure_class=_reach.failure_class, run_id=slug, plan_slug=slug,
                detail={"error": _reach.error}, classifying_rule=_reach.classifying_rule,
            )
            print(
                f"planning refused: Plane unreachable at {config().plane_base_url} "
                f"({_reach.failure_class}): {_reach.error}", file=sys.stderr)
            return 1
        ledger.append(
            kind=event_planning_plane_preflight_skipped, run_id=slug, plan_slug=slug,
            detail={"reason": _reach.verdict,
                    **({"board_backend": _reach.board_backend} if _reach.board_backend else {})},
        )
    # require-brief-target-checkout (dark, default-off knob REQUIRE_BRIEF_CHECKOUT): the
    # target checkout is a mandatory part of an authored brief. A brief that omits
    # config_answers['checkout'] (or names one that is not a present directory) would
    # otherwise silently skip grounding and plan from prose alone (the failure that let a
    # planner rebuild already-shipped work). When the knob is ON such a brief is REFUSED
    # here, before any model-token stage, with a typed event naming the missing target
    # checkout (no silent seam). OFF (default) == byte-identical prior behavior.
    _target_checkout = str(brief.config_answers.get("checkout") or "").strip()
    if config().require_brief_checkout and not (
        _target_checkout and Path(_target_checkout).is_dir()
    ):
        if ledger is None:
            ledger = EventLedger(
                Path(config().graph_checkpoint_path).parent / "events.jsonl"
            )
        ledger.append(
            kind=event_brief_missing_target_checkout, run_id=slug, plan_slug=slug,
            detail={
                "reason": "brief omits a present target-repo checkout "
                          "(config_answers['checkout']); refusing to plan from prose alone",
                "checkout": _target_checkout,
            },
        )
        print(
            "planning refused: the brief omits a present target checkout "
            "(config_answers['checkout']) — set it to the target-repo checkout path.",
            file=sys.stderr,
        )
        return 1
    # wire-ff-guard-into-planning (dark, default-off PLANNING_CHECKOUT_FF_GUARD): the
    # FIRST repo-touching step on the planning path. Runs the existing fast-forward-or-
    # refuse checkout guard BEFORE grounding preflight, battery author, or the planner
    # read any code. A non-fast-forward refusal (dirty/diverged — the guard emits its
    # own typed checkout_sync_refused_* event through the emit= seam wired to the ledger)
    # or a path that is not a git repository (the guard raises ValueError; translated to
    # a distinct typed event here) STOPS planning (exit 1) — never a bare return, never a
    # swallowed except. On success the resolved HEAD is the planned-against commit:
    # emitted as a typed event and (below) stamped onto the approved plan. Target branch
    # is config_answers['branch'] or 'main' (loom trunk). OFF (default) == byte-identical
    # prior behavior (no guard, no fetch, no event).
    _planned_against = ""
    if config().planning_checkout_ff_guard and _target_checkout and Path(_target_checkout).is_dir():
        if ledger is None:
            ledger = EventLedger(
                Path(config().graph_checkpoint_path).parent / "events.jsonl"
            )
        _branch = str(brief.config_answers.get("branch") or "main").strip() or "main"
        try:
            _ff = sync_checkout_ff(
                Path(_target_checkout), _branch,
                emit=lambda k, d: ledger.append(
                    kind=k, run_id=slug, plan_slug=slug, detail=d),
                lock_resync=config().planning_checkout_lock_resync,
            )
        except ValueError as exc:
            ledger.append(
                kind=event_planning_checkout_not_a_repo, run_id=slug, plan_slug=slug,
                detail={"checkout": _target_checkout, "branch": _branch,
                        "reason": str(exc)[:400]},
            )
            print(
                "planning refused: target checkout is not a git repository "
                f"({_target_checkout}): {exc}", file=sys.stderr)
            return 1
        except AgentSandboxUnavailableError as exc:
            print(
                "planning held: agent sandbox unavailable for the checkout lock resync "
                f"({exc.reason}); provision it and re-run", file=sys.stderr)
            return 1
        if _ff.outcome in (REFUSED_DIRTY, REFUSED_DIVERGED, REFUSED_LOCK_RESYNC):
            print(
                "planning refused: target checkout is not fast-forward to "
                f"{_branch} ({_ff.outcome}): {_ff.reason}", file=sys.stderr)
            return 1
        _planned_against = _ff.sha
        ledger.append(
            kind=event_planning_planned_against_commit, run_id=slug, plan_slug=slug,
            detail={"sha": _ff.sha, "outcome": _ff.outcome, "branch": _branch,
                    "checkout": _target_checkout},
        )
    # wire-grounding-preflight-refusal: after brief-shape validation, before any
    # model-token stage (battery author + planner). Run the deterministic zero-token
    # grounding pre-check against the refreshed target-repo checkout
    # (config_answers['checkout']). Guard on a PRESENT directory: an absent/unset
    # checkout is a no-op (byte-identical prior behavior — nothing to ground against),
    # never an accidental cwd walk via Path(''). A non-empty findings list REFUSES
    # planning when GROUNDING_PREFLIGHT_REFUSE is ON, else fires the shadow observation
    # and proceeds — never a bare skip (no-silent-seams).
    _checkout = str(brief.config_answers.get("checkout") or "").strip()
    if _checkout and Path(_checkout).is_dir():
        _findings = check_grounding(brief, _checkout)
        if _findings:
            if ledger is None:
                ledger = EventLedger(
                    Path(config().graph_checkpoint_path).parent / "events.jsonl"
                )
            _detail = {
                "reason": "brief factual claims contradict the target-repo checkout at HEAD",
                "checkout": _checkout,
                "findings": [f.model_dump() for f in _findings],
            }
            if config().grounding_preflight_refuse:
                ledger.append(
                    kind=event_grounding_preflight_refused, run_id=slug,
                    plan_slug=slug, detail=_detail,
                )
                print(
                    "planning refused: grounding preflight found "
                    f"{len(_findings)} brief claim(s) contradicting the checkout:",
                    file=sys.stderr,
                )
                for _f in _findings:
                    print(f"  - claim {_f.claim!r} ({_f.field}): {_f.evidence}",
                          file=sys.stderr)
                return 1
            ledger.append(
                kind=event_grounding_preflight_findings_shadowed, run_id=slug,
                plan_slug=slug, detail=_detail,
            )
    _brief_fp = brief_fingerprint(brief)
    _resume_slug = slug
    if brief.use_cases and not resume_skip_battery(slug, brief_fp=_brief_fp):
        try:
            run_battery_authoring(
                brief, battery_transport, verify=battery_verify, battery_root=battery_root,
            )
        except BatteryStageError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        record_battery_checkpoint(slug, brief_fp=_brief_fp)
    outcome = resume_load_planning(slug, brief_fp=_brief_fp)
    if outcome is None:
        if ledger is None:
            ledger = EventLedger(
                Path(config().graph_checkpoint_path).parent / "events.jsonl"
            )
        outcome = run_planning(brief, transport, ws_path=_checkout, head_commit=_planned_against,
                               ledger=_planning_ledger(ledger, slug))

    if isinstance(outcome, PlanEscalation):
        print(f"planning escalated: {outcome.reason}", file=sys.stderr)
        for finding in outcome.findings:
            print(f"  - {finding}", file=sys.stderr)
        if ledger is None:
            ledger = EventLedger(
                Path(config().graph_checkpoint_path).parent / "events.jsonl"
            )
        write_planning_escalation(
            outcome, slug,
            ledger=lambda rec: ledger.append(
                kind=rec["kind"], run_id=slug, plan_slug=slug,
                detail={
                    "artifact": rec["artifact"],
                    "reason": outcome.reason,
                    "findings": outcome.findings,
                    "program_id": "",
                    "program_association": "none-pre-persist",
                },
            ),
        )
        return 1

    print(outcome.model_dump_json(indent=2))
    if args.dry_run:
        return 0

    if engine is None:
        engine = make_engine(config().database_url)
        init_db(engine)
    if plane_client is None:
        plane_client = _program_board(_backend, engine)
    if ledger is None:
        ledger = EventLedger(
            Path(config().graph_checkpoint_path).parent / "events.jsonl"
        )
    slug = str(outcome.brief.config_answers.get("program") or "")
    if _planned_against:
        outcome.planned_against_commit = _planned_against

    artifact = write_approved_plan(
        outcome,
        ledger=lambda rec: ledger.append(
            kind=rec["kind"], run_id=slug, plan_slug=slug,
            detail={"artifact": rec["artifact"]},
        ),
    )
    record_planning_checkpoint(_resume_slug, brief_fp=_brief_fp)
    print(f"approved-plan artifact: {artifact}")
    return _save_to_board(outcome, plane_client, engine, ledger, slug,
                          artifact=artifact, command="run", on_saved=on_saved)


def _run_program(
    args, *, transport: Transport | None = None, plane_client: Any | None = None,
    engine: Any | None = None, runner: Any | None = None, launch: Any | None = None,
    ledger: Any | None = None, battery_verify: Any | None = None,
    battery_root: Any | None = None, proof_dir: Any | None = None,
    sleep: Callable[[float], None] | None = None,
    on_outcome: Callable[[ProgramOutcome, str], None] | None = None,
) -> int:
    """`run-program --brief <path>`: plan the brief with the existing `run`, start the saved
    program (a live loom server drives it, else this process does through `_execute`), follow
    it read-only and print its final or held state, reason and recorded pull requests. Never
    approves, resumes or cancels. The state comes from persisted rows; exit codes are
    program_run.EXIT_CODES, plus 130 on an interrupt. `run-program --program <id>` only follows
    an existing program, and plans, starts and writes nothing (no init_db, no board, no
    event). The brief's user id is resolved against this server's users before any planning."""
    def _finish(outcome: ProgramOutcome, program_id: str = "") -> int:
        refs = delivery_refs(engine, program_id) if program_id else []
        print(render_outcome(outcome, program_id=program_id, refs=refs))
        if on_outcome is not None:
            on_outcome(outcome, program_id)
        return EXIT_CODES[outcome.state]

    def _interrupted(program_id: str) -> int:
        hint = f" (python -m loom.plan status --program {program_id})" if program_id else ""
        print(f"stopped following; nothing was cancelled{hint}", file=sys.stderr)
        return 130

    if args.program is not None:
        try:
            engine = _open_existing_store(engine)
            with Session(engine) as session:
                known = program_exists(session, args.program)
            if not known:
                return _finish(ProgramOutcome(
                    FinalState.refused, f"unknown program: {args.program}"))
            ledger = ledger or EventLedger(
                Path(config().graph_checkpoint_path).parent / "events.jsonl")
            outcome = follow_program(engine, args.program, sleep=sleep)
            return _finish(with_recorded_reasons(outcome, engine, ledger, args.program),
                           args.program)
        except KeyboardInterrupt:
            return _interrupted(args.program)
        except (OSError, SQLAlchemyError) as exc:
            return _finish(ProgramOutcome(
                FinalState.refused,
                f"program {args.program} could not be read: {' '.join(str(exc).split())}"))

    try:
        brief = ProgramBrief.model_validate_json(Path(args.brief).read_text())
        resolve_repo(brief.config_answers)
    except (OSError, ValueError) as exc:
        return _finish(ProgramOutcome(FinalState.refused, f"brief: {exc}"))
    slug = str(brief.config_answers.get("program") or "")
    if engine is None:
        engine = make_engine(config().database_url)
        init_db(engine)
    if ledger is None:
        ledger = EventLedger(Path(config().graph_checkpoint_path).parent / "events.jsonl")
    given = brief.config_answers.get("user_id")
    try:
        user_id = _brief_user_id(engine, given)
    except BriefShapeRefusal as exc:
        ledger.append(
            kind=event_brief_shape_refused, run_id=slug, plan_slug=slug,
            detail={"reason": exc.reason.value, "field": exc.field, "detail": exc.detail})
        return _finish(ProgramOutcome(FinalState.refused, f"brief: {exc}"))
    if user_id != given:
        ledger.append(
            kind=event_brief_shape_normalized, run_id=slug, plan_slug=slug,
            detail={"field": "config_answers.user_id", "before": str(given or ""),
                    "after": user_id})
        brief.config_answers["user_id"] = user_id
    if plane_client is None:
        try:
            plane_client = _program_board(_program_backend(ledger, slug), engine)
        except BoardBackendRefused as exc:
            _board_refused(exc)
            return _finish(ProgramOutcome(FinalState.refused, str(exc)))

    saved: list[str] = []
    # Planning and launch both read this one checked copy, so they cannot disagree on the user.
    tmp = tempfile.TemporaryDirectory(prefix="loom-brief-")
    checked_brief = Path(tmp.name) / "brief.json"
    try:
        checked_brief.write_text(brief.model_dump_json(exclude_unset=True), encoding="utf-8")
        tee = StderrTee(sys.stderr)
        with contextlib.redirect_stderr(tee):
            code = main(["run", "--brief", str(checked_brief)], transport=transport,
                        plane_client=plane_client, engine=engine, ledger=ledger,
                        battery_verify=battery_verify, battery_root=battery_root,
                        on_saved=saved.append)
        if not saved:
            reason = tee.text or f"planning exited {code}"
            return _finish(ProgramOutcome(FinalState.refused, reason))
        program_id = saved[0]
        outcome = None
        if server_is_driving():
            print(f"program {program_id} handed to the running loom server")
        else:
            print(f"program {program_id} starting in this process")
            runner = runner or Runner()
            try:
                _execute(
                    argparse.Namespace(program=program_id, brief=str(checked_brief), dry_run=False),
                    plane_client=plane_client, engine=engine, runner=runner, launch=launch,
                    ledger=ledger, poll_status=held_aware_poll(engine, runner), sleep=sleep,
                )  # exit code ignored: the persisted state below decides
            except ProgramRunHeld as exc:
                print(f"{exc}; this command stops driving the program here", file=sys.stderr)
            except ProgramRunDied as exc:
                if not server_is_driving():  # a live server reclaims the run: follow it
                    outcome = ProgramOutcome(FinalState.failed, str(exc))
        outcome = outcome or follow_program(engine, program_id, sleep=sleep)
        run_status(program_id, engine=engine, plane_client=plane_client,
                   battery_root=battery_root, proof_dir=proof_dir)
        return _finish(with_recorded_reasons(outcome, engine, ledger, program_id), program_id)
    except KeyboardInterrupt:
        return _interrupted(saved[0] if saved else "")
    except Exception as exc:  # noqa: BLE001 - reported, classified and evented below
        program_id = saved[0] if saved else ""
        failure_class, rule = classify_failure_with_rule(exc)
        error = f"{type(exc).__name__}: {' '.join(str(exc).split())}"[:400]
        ledger.append(
            kind=event_program_run_command_failed, run_id=program_id or slug,
            plan_slug=program_id or slug,
            detail={"program_id": program_id, "error": error,
                    "failure_class": failure_class, "classifying_rule": rule},
        )
        return _finish(ProgramOutcome(FinalState.failed, error), program_id)
    finally:
        tmp.cleanup()


def _execute(
    args,
    *,
    plane_client: Any | None = None,
    engine: Any | None = None,
    runner: Any | None = None,
    launch: Any | None = None,
    ledger: Any | None = None,
    poll_status: Callable[[str], Any] | None = None,
    sleep: Callable[[float], None] | None = None,
) -> int:
    """`execute --program <id> --brief <path>`: resolve the target repo from the brief
    config_answers (block loud if absent), then drive the persisted program through
    executor.execute_program over the production Launch binding. HIGH failures halt +
    escalate onto the EventLedger via executor.ledger_escalate. --dry-run prints the
    pure topological launch order and launches nothing. poll_status= and sleep= reach
    runner_launch; None is its default for each."""
    brief = ProgramBrief.model_validate_json(Path(args.brief).read_text())
    try:
        repo_url = resolve_repo(brief.config_answers)
    except MissingTargetRepoError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    if engine is None:
        engine = make_engine(config().database_url)
        init_db(engine)

    if args.dry_run:
        order = launch_order(engine, args.program)
        for issue_id in order:
            print(f"  launch  {issue_id}")
        print(f"launch order: {len(order)} issue(s)")
        return 0

    if plane_client is None:
        try:
            plane_client = _program_board(_program_backend(ledger, args.program), engine)
        except BoardBackendRefused as exc:
            return _board_refused(exc)
    if runner is None:
        runner = Runner()
    if launch is None:
        launch = runner_launch(
            engine, runner,
            user_id=brief.config_answers.get("user_id", ""),
            repo_url=repo_url, now=time.time,
            program_id=args.program,
            run_brief=run_brief_of(brief),
            poll_status=poll_status, sleep=sleep,
        )
    if ledger is None:
        ledger = EventLedger(
            Path(config().graph_checkpoint_path).parent / "events.jsonl"
        )

    hold_if_program_nodes_missing(engine, args.program, path=PATH_EXECUTE, ledger=ledger)
    with Session(engine) as session:
        held = get_hold(session, args.program)
        if held is not None:
            print(
                f"program {args.program} held: {held.reason}", file=sys.stderr
            )
            return 3

    try:
        with program_lease(args.program, lease_dir=program_lease_dir()):
            result = execute_program(
                engine, plane_client, args.program,
                launch=launch, escalate=ledger_escalate(ledger, args.program),
                ledger=ledger,
            )
    except AlreadyExecuting as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(result.model_dump_json(indent=2))
    return 0 if result.success else 1


def _tick(
    args,
    *,
    plane_client: Any | None = None,
    engine: Any | None = None,
    runner: Any | None = None,
    launch: Any | None = None,
    ledger: Any | None = None,
) -> int:
    """`tick --program <id> --brief <path>`: drive ONE live tick of a persisted program
    through executor.program_tick_drive over the production Launch binding — launch the
    currently-ready issues and write each run's terminal outcome back to the Plane board.
    Idempotent: a second tick does not relaunch an in-flight/terminal issue. Honors the
    durable operator hold; the program lease serializes concurrent ticks."""
    brief = ProgramBrief.model_validate_json(Path(args.brief).read_text())
    try:
        repo_url = resolve_repo(brief.config_answers)
    except MissingTargetRepoError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    if engine is None:
        engine = make_engine(config().database_url)
        init_db(engine)
    if plane_client is None:
        try:
            plane_client = _program_board(_program_backend(ledger, args.program), engine)
        except BoardBackendRefused as exc:
            return _board_refused(exc)
    if runner is None:
        runner = Runner()
    if launch is None:
        launch = runner_launch(
            engine, runner,
            user_id=brief.config_answers.get("user_id", ""),
            repo_url=repo_url, now=time.time,
            program_id=args.program,
            run_brief=run_brief_of(brief),
        )
    if ledger is None:
        ledger = EventLedger(
            Path(config().graph_checkpoint_path).parent / "events.jsonl"
        )

    hold_if_program_nodes_missing(engine, args.program, path=PATH_TICK, ledger=ledger)
    with Session(engine) as session:
        held = get_hold(session, args.program)
        if held is not None:
            print(f"program {args.program} held: {held.reason}", file=sys.stderr)
            return 3

    try:
        with program_lease(args.program, lease_dir=program_lease_dir()):
            result = program_tick_drive(
                engine, plane_client, args.program, launch=launch, ledger=ledger,
            )
    except AlreadyExecuting as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(result.model_dump_json(indent=2))
    return 0 if result.success else 1


def _hold(args, *, engine: Any | None = None, ledger: Any | None = None) -> int:
    """`hold --program <id> --reason <str>` / `resume --program <id>`: set or clear the
    durable per-program operator hold (loom.plan.edges.set_hold/clear_hold). Both fail
    loud (exit 1) on an unknown program id and are idempotent. Enforces nothing — the
    admission-point gates are sibling plans. `resume` is ALSO the durable-halt
    acknowledgement (clear_halt) and lands one typed program_halt_cleared event."""
    if engine is None:
        engine = make_engine(config().database_url)
        init_db(engine)
    if ledger is None:
        ledger = EventLedger(
            Path(config().graph_checkpoint_path).parent / "events.jsonl"
        )
    with Session(engine) as session:
        if not program_exists(session, args.program):
            print(f"unknown program: {args.program}", file=sys.stderr)
            return 1
        if args.command == "hold":
            row = set_hold(session, program_id=args.program, reason=args.reason)
            print(f"held program {args.program}: {row.reason}")
        else:
            _ledger_note = _persist_ledger(ledger, args.program)
            missing = refuse_resume_if_nodes_missing(
                engine, args.program, op=OP_RESUME, ledger=ledger)
            if missing:
                print(f"resume refused: local board is missing program nodes: "
                      f"{', '.join(missing)}", file=sys.stderr)
                return 1
            if config().program_single_owner and would_own(session, args.program):
                # program-single-owner: re-activating a held program that still HAS
                # launchable work must not create a second active owner of its
                # deliverables on the repo (a dead-blocked / finished program owns
                # nothing and resumes freely).
                source = get_program_source(session, args.program)
                if source is not None and (source.repo or "").strip():
                    brief = source_brief(source, ledger=_ledger_note)
                    slug = str(brief.config_answers.get("program") or "").strip()
                    owners = single_owner_conflicts(
                        session, repo=source.repo.strip(), slug=slug,
                        deliverables=program_deliverables(session, args.program, brief),
                        exclude_program_id=args.program, ledger=_ledger_note)
                    if owners:
                        exc = SingleOwnerConflict(repo=source.repo.strip(), slug=slug,
                                                  owners=owners)
                        ledger.append(
                            kind=event_program_single_owner_refused, run_id=args.program,
                            plan_slug=args.program,
                            detail={"stage": "resume", "op": "single_owner",
                                    "repo": source.repo.strip(), "slug": slug,
                                    "owners": owners})
                        print(f"resume refused: {exc}", file=sys.stderr)
                        return 1
            clear_hold(session, args.program)
            # program-durable-halt (knob on): resume is ALSO the operator's un-halt
            # — acknowledge every halted issue AND every currently-failed node that
            # has no halt row yet (a held program's failed blocker would otherwise
            # halt it on its first tick and demand a second resume) — one typed
            # event, never stdout-only. Knob off: byte-identical prior resume.
            cleared: list = []
            pre_acked: list[str] = []
            if config().program_durable_halt:
                # Pre-acknowledge every failed node that WOULD halt the program on
                # its first tick after the resume (executor.halting_blockers — the
                # SAME predicate the tick records halts from, so the two can never
                # disagree and demand a second resume) and has no halted row yet.
                # Written acknowledged in ONE transaction with the clear: an
                # interrupted resume can never leave a halt the operator did not
                # cause. The acknowledgement epoch is NOW.
                halting = set(halting_blockers(engine, args.program))
                had_halt = {r.halt_issue for r in list_halts(session, args.program) if r.halted}
                ack_ts = time.time()
                pre_acked = sorted(halting - had_halt)
                cleared = clear_halt(
                    session, args.program, pre_acknowledge=pre_acked,
                    pre_ack_reason=HALT_ACKNOWLEDGED_AT_RESUME, now=lambda: ack_ts)
            if cleared or pre_acked:
                halted_rows = [r for r in cleared if r.halt_issue not in pre_acked]
                ledger.append(
                    kind=event_program_halt_cleared, run_id=args.program,
                    plan_slug=args.program,
                    detail={"program_id": args.program,
                            "acknowledged": [{"halt_issue": r.halt_issue,
                                              "reason": r.reason} for r in halted_rows],
                            "pre_acknowledged": pre_acked},
                )
                if halted_rows:
                    print(f"cleared durable halt on program {args.program}: "
                          + ", ".join(f"{r.halt_issue} ({r.reason})" for r in halted_rows))
                if pre_acked:
                    print(f"acknowledged {len(pre_acked)} failed blocker(s) on program "
                          f"{args.program}: " + ", ".join(pre_acked))
            print(f"resumed program {args.program}")
            if config().program_durable_halt:
                # Honesty about what a resume can and cannot do: acknowledging a halt
                # does not repair a failed blocker, so a program whose only remaining
                # work is dead-blocked will be HELD again by the next idle tick. Say
                # so at resume time instead of letting the operator discover it.
                dead = dead_blocked_issue_ids(session, args.program)
                if dead and not (unfinished_issue_ids(session, args.program) - set(dead)):
                    print(f"warning: program {args.program} has no launchable work — "
                          + "; ".join(f"{i} is blocked by failed {','.join(bs)}"
                                      for i, bs in sorted(dead.items()))
                          + ". The driver will hold it again: re-plan the program, or "
                            "repair the blocker's Plane state and re-open it.",
                          file=sys.stderr)
    return 0


def _release(args, *, engine: Any | None = None, ledger: Any | None = None) -> int:
    """`release --program <id> --actor <who> --reason <str>`: deliberately release a held program through the product, recording who released it and why (a durable ProgramHoldRelease row). Fails loud (exit 1) on an unknown program, a not-held program, or an empty reason/actor."""
    if engine is None:
        engine = make_engine(config().database_url)
        init_db(engine)
    with Session(engine) as session:
        if not program_exists(session, args.program):
            print(f"unknown program: {args.program}", file=sys.stderr)
            return 1
        if ledger is None:
            ledger = EventLedger(
                Path(config().graph_checkpoint_path).parent / "events.jsonl")
        missing = refuse_resume_if_nodes_missing(
            engine, args.program, op=OP_RELEASE, ledger=ledger)
        if missing:
            print(f"release refused: local board is missing program nodes: "
                  f"{', '.join(missing)}", file=sys.stderr)
            return 1
        try:
            row = release_hold(session, args.program, actor=args.actor, reason=args.reason)
        except ValueError as exc:
            print(f"release refused: {exc}", file=sys.stderr)
            return 1
    print(f"released program {args.program} by {row.actor}: {row.reason}")
    return 0


def _answer_escalation(args, *, plane_client: Any | None = None, engine: Any | None = None,
                       runner: Any | None = None, ledger: Any | None = None) -> int:
    """`answer-escalation --run <id> --actor <user> --answer <text>` (dark, ESCALATION_ANSWER): exit 0 answered and resumed, exit 1 typed refusal."""
    if ledger is None:
        ledger = EventLedger(Path(config().graph_checkpoint_path).parent / "events.jsonl")
    if config().escalation_answer:
        if engine is None:
            engine = make_engine(config().database_url)
            init_db(engine)
        if plane_client is None:
            try:
                plane_client = _program_board(_program_backend(ledger, args.run), engine)
            except BoardBackendRefused as exc:
                return _board_refused(exc)
        if runner is None:
            runner = Runner()
    result = escalation_answer.answer_escalation(
        engine, runner, plane_client, args.run, actor=args.actor, answer=args.answer,
        source=escalation_answer.SOURCE_CLI, now=time.time, ledger=ledger)
    if result.outcome is escalation_answer.AnswerOutcome.ANSWERED:
        print(f"answered escalation on run {args.run} (approval: {result.approval})")
        return 0
    print(f"answer-escalation refused: {result.reason}", file=sys.stderr)
    return 1


def _resume_blocked(args, *, plane_client: Any | None = None, engine: Any | None = None,
                    ledger: Any | None = None) -> int:
    """`resume-blocked --run <id> --issue <id> --actor <user>` (dark, OWNER_RESUME_BLOCKED): exit 0 resumed, exit 1 refused."""
    if config().owner_resume_blocked:
        if ledger is None:
            ledger = EventLedger(Path(config().graph_checkpoint_path).parent / "events.jsonl")
        if engine is None:
            engine = make_engine(config().database_url)
            init_db(engine)
        if plane_client is None:
            try:
                plane_client = _program_board(_program_backend(ledger, args.run), engine)
            except BoardBackendRefused as exc:
                return _board_refused(exc)
    result = owner_resume.owner_resume(
        engine, plane_client, args.run, args.issue, actor=args.actor,
        source=owner_resume.SOURCE_CLI, now=time.time, ledger=ledger)
    if result.outcome is owner_resume.ResumeOutcome.RESUMED:
        print(f"resumed run {args.run} issue {args.issue} to {result.return_state}")
        return 0
    print(f"resume-blocked refused: {result.reason}", file=sys.stderr)
    return 1


def _cancel_run(args, *, engine: Any | None = None, runner: Any | None = None,
                ledger: Any | None = None) -> int:
    """`cancel-run --run <id> --actor <user>`: exit 0 cancelled, exit 1 refused."""
    if ledger is None:
        ledger = EventLedger(Path(config().graph_checkpoint_path).parent / "events.jsonl")
    if engine is None:
        engine = make_engine(config().database_url)
        init_db(engine)
    result = owner_cancel.owner_cancel(
        engine, args.run, actor=args.actor, source=owner_cancel.SOURCE_CLI, now=time.time,
        ledger=ledger, home=config().loom_home, runner=runner)
    if result.outcome is owner_cancel.CancelOutcome.CANCELLED:
        print(f"cancelled run {args.run} (was {result.prior_status})")
        return 0
    print(f"cancel-run refused: {result.reason}", file=sys.stderr)
    return 1


def _persist(
    args,
    *,
    plane_client: Any | None = None,
    engine: Any | None = None,
) -> int:
    """`persist --plan <path>`: read the durable approved-plan artifact `run` wrote
    write-ahead and perform ONLY the persistence step (no re-planning) — so a persist
    failure costs a cheap retry, not a full planning re-run. Round-trips the exact
    ProgramPlan schema `run` serialized (loom.plan.persist.read_approved_plan) and wires
    the checkpoint-resume-load event into the real EventLedger at the load site, so the
    resume is on disk (mirrors how `run` wires the durable-write event)."""
    ledger = EventLedger(
        Path(config().graph_checkpoint_path).parent / "events.jsonl"
    )
    plan = read_approved_plan(
        Path(args.plan),
        ledger=lambda rec: ledger.append(
            kind=rec["kind"], run_id=rec["slug"], plan_slug=rec["slug"],
            detail={"artifact": rec["artifact"]},
        ),
    )
    if engine is None:
        engine = make_engine(config().database_url)
        init_db(engine)
    slug = str(plan.brief.config_answers.get("program") or "")
    if config().halted_program_name_preplan_refusal and _refuse_halted_name(
            engine, ledger, brief=plan.brief, command="persist"):
        return 1
    if plane_client is None:
        try:
            plane_client = _program_board(_program_backend(ledger, slug), engine)
        except BoardBackendRefused as exc:
            return _board_refused(exc)
    return _save_to_board(plan, plane_client, engine, ledger, slug,
                          artifact=Path(args.plan), command="persist")


if __name__ == "__main__":  # pragma: no cover — module execution wrapper
    raise SystemExit(main())
