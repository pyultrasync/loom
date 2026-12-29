from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections.abc import Callable
from pathlib import Path

from sqlmodel import Session

from loom.battery.scenario import OUTCOME_UNCLASSIFIED
from loom.config import config
from loom.core.events import (
    EventLedger,
    event_driver_submit_skipped_kickstart_pending,
    event_program_advance_dispatched,
    event_program_advance_failed,
    event_program_advance_handed_off,
    event_program_battery_red_held,
    event_program_battery_red_hold_skipped,
    event_program_dead_blocked,
    event_program_dead_failed_held,
    event_program_finished_green,
    event_program_idle_tick,
    event_program_no_live_run_held,
    event_program_red_hold_main_moved,
    event_program_red_hold_main_read_failed,
    event_program_red_hold_recheck_cleared,
    event_program_red_hold_recheck_dispatched,
    event_program_red_hold_recheck_reheld,
    event_program_red_hold_recheck_skipped,
    event_program_stalled,
)
from loom.liveness import is_restart_pending
from loom.plan.contracts import run_brief_of
from loom.plan.edges import (
    TERMINAL_NODE_STATUSES,
    ProgramSource,
    clear_hold,
    get_hold,
    list_program_nodes,
    list_program_sources,
    program_advance_ready,
    set_hold,
)
from loom.plan.execute_bindings import runner_launch
from loom.plan.executor import _TICK_INFLIGHT_OR_TERMINAL, _reconciler_owns, program_tick_drive
from loom.plan.lease import AlreadyExecuting, program_lease, program_lease_dir
from loom.plan.local_board_program_hold import PATH_IDLE_ADVANCE, hold_if_program_nodes_missing
from loom.programs.completion_on_idle import (
    DISPATCHED,
    PROOF_WRITTEN,
    RED,
    all_nodes_done,
    attempt_path,
    maybe_dispatch_completion,
    read_attempt,
)
from loom.programs.program_evidence import (
    ProgramEvidence,
    default_proof_dir,
    read_program_evidence,
)
from loom.server.runs import create_run as _create_run
from loom.storage import RunStatus
from loom.workspace.git import run_git


def _source_launch_ctx(source: ProgramSource, ledger=None):
    """Build the (repo_url, user_id, RunBrief) launch context from a program's PERSISTED
    ProgramSource — the target repo and the ProgramBrief captured at persist time — so the
    server tick needs no human --brief path. Returns None when no target repo was
    persisted (loud no-repo skip, never a silent launch). The stored brief is read
    through persist.source_brief: an unparseable stored brief lands the typed
    program_source_brief_unparseable note and SKIPS this program (returns None), rather
    than raising out of the idle loop — which skipped every OTHER program's tick in the
    pass — or launching a real run against the empty fallback brief, which would be
    worse than main's fail-loud: an agent spending tokens on a blank contract."""
    from loom.plan.persist import source_brief

    repo_url = (source.repo or "").strip()
    if not repo_url:
        return None
    brief = source_brief(source, ledger=ledger)
    if source.brief_json and not brief.config_answers and not brief.use_cases:
        return None  # the fallback empty brief: no contract to launch against
    run_brief = run_brief_of(brief)
    user_id = str(brief.config_answers.get("user_id") or "")
    return repo_url, user_id, run_brief


# NARROWER than edges.TERMINAL_NODE_STATUSES on purpose: a program of cancelled nodes
# is not a silent-limbo stall.
_STALL_TERMINAL_STATUSES = frozenset({RunStatus.done.value, RunStatus.failed.value})


def _stall_terminal_ids(engine, program_id: str, evidence: ProgramEvidence) -> list[str] | None:
    """Sorted terminal node-ids iff `program_id` is in silent limbo — every
    program_nodes row terminal (done/failed), the acceptance battery never ran
    (no battery result), AND no completion proof exists — else None. Read-only:
    program_nodes + battery/proof read via the shared program_evidence reader
    (brief-declared battery under the runner root; proof under the watchdog
    proof_dir)."""
    with Session(engine) as session:
        nodes = list_program_nodes(session, program_id)
    if not nodes or any(n.status not in _STALL_TERMINAL_STATUSES for n in nodes):
        return None
    if evidence.has_battery_result or evidence.has_proof:
        return None
    return sorted(n.issue_id for n in nodes)


def _already_stalled(ledger: EventLedger, program_id: str) -> bool:
    """True iff a program_stalled event for `program_id` is already on the ledger —
    the idempotency gate so a repeating idle tick notifies the operator once."""
    return _already_reported(ledger, event_program_stalled, program_id)


def _already_reported(ledger: EventLedger, kind: str, program_id: str) -> bool:
    return any(
        e.get("kind") == kind and e.get("detail", {}).get("program_id") == program_id
        for e in ledger.read()
    )


def _finished_green_proof(engine, program_id: str) -> dict | None:
    """PROGRAM_SKIP_FINISHED_GREEN: the finished picture iff the program's durable completion
    attempt reads PROOF_WRITTEN (written only when every battery scenario was green), the
    proof file it names exists under the proof dir, every program_nodes row is done and no
    issue of the program universe is unfinished. Local reads only (attempt marker, proof dir
    stat, loom DB), never Plane. None == not finished: the caller drives it as today."""
    from loom.plan.persist import unfinished_issue_ids

    att = read_attempt(Path(config().graph_checkpoint_path).parent, program_id)
    if att is None or att.get("outcome") != PROOF_WRITTEN:
        return None
    proof = att.get("proof")
    if not isinstance(proof, str) or proof == "":
        return None
    if not (default_proof_dir() / proof).is_file():
        return None
    if not all_nodes_done(engine, program_id):
        return None
    with Session(engine) as session:
        if unfinished_issue_ids(session, program_id):
            return None
    return {"program_id": program_id, "reason": "all-done-green-proof", "proof": proof,
            "battery": att.get("battery"), "sha": att.get("sha")}


def _battery_attempt_reason(program_id: str) -> str | None:
    """COMPLETION_BATTERY_ON_IDLE only: the idle-tick reason naming the durable
    completion-battery attempt, or None when no recorded attempt shows a battery that
    ran or is running (no marker, no_battery, run_failed, skipped, unreadable)."""
    att = read_attempt(Path(config().graph_checkpoint_path).parent, program_id)
    if att is None:
        return None
    outcome = att.get("outcome")
    if outcome == DISPATCHED:
        return "battery-dispatched"
    if outcome not in (RED, PROOF_WRITTEN):
        return None
    label = "battery-red" if outcome == RED else "battery-green"
    green, total = att.get("green"), att.get("total")
    if isinstance(green, int) and isinstance(total, int):
        return f"{label}:{green}/{total}"
    return label


BATTERY_RED_HOLD_REASON = "battery_red"
_HOLD_REASON_MAX = 400
_HOLD_OUTPUT_EXCERPT = 120


def _battery_red_attempt(program_id: str) -> dict | None:
    """PROGRAM_BATTERY_RED_HOLD: the durable completion attempt iff its outcome is RED."""
    att = read_attempt(Path(config().graph_checkpoint_path).parent, program_id)
    return att if att is not None and att.get("outcome") == RED else None


def _red_outcome_classes(raw: dict) -> dict[str, str]:
    """LIBRARY_RED_OUTCOME_CLASS only: {scenario_id: outcome_class} carried by a RED attempt's
    evidence; {} when the switch is off or no entry carries a class (older attempts)."""
    if not config().library_red_outcome_class:
        return {}
    return {str(s): ev["outcome_class"] for s, ev in raw.items()
            if isinstance(ev, dict) and isinstance(ev.get("outcome_class"), str)}


def _classed_excerpt(sid: str, cls: str, ev: dict, out: str) -> str:
    """`<sid> [<class>]: <output tail>`; unclassified also names the original exit code."""
    tag = cls
    if cls == OUTCOME_UNCLASSIFIED:
        code = ev.get("exit_code")
        tag += f" exit_code={code}" if isinstance(code, int) else " exit_code=absent"
    return f"{sid} [{tag}]: {out[-_HOLD_OUTPUT_EXCERPT:] if out else '(empty)'}"


def _battery_red_hold_parts(att: dict) -> tuple[str, list[str], dict[str, str], bool]:
    """(hold_reason, red, output, output_empty) of a RED completion attempt."""
    red = [str(s) for s in att.get("red") or []]
    raw = att.get("evidence") if isinstance(att.get("evidence"), dict) else {}
    output = {str(s): str(ev.get("output") or "") for s, ev in raw.items() if isinstance(ev, dict)}
    output_empty = not any(output.values())
    excerpt = "(empty)" if output_empty else "; ".join(
        f"{s}: {o[-_HOLD_OUTPUT_EXCERPT:]}" for s, o in output.items() if o)
    classes = _red_outcome_classes(raw)
    if classes:
        excerpt = "; ".join(_classed_excerpt(s, c, raw[s], output.get(s, ""))
                            for s, c in classes.items())
    hold_reason = (f"{BATTERY_RED_HOLD_REASON}: red {', '.join(red)}; output: {excerpt}")[:_HOLD_REASON_MAX]
    return hold_reason, red, output, output_empty


def _hold_battery_red(engine, ledger, pid: str, att: dict) -> bool:
    """Hold an un-held finished program whose battery attempt is RED; one typed
    program_battery_red_held per hold. False (no write, no event) if already held."""
    hold_reason, red, output, output_empty = _battery_red_hold_parts(att)
    with Session(engine) as session:
        if get_hold(session, pid) is not None:
            return False
        held_at = set_hold(session, program_id=pid, reason=hold_reason).held_at
    ledger.append(kind=event_program_battery_red_held, run_id=pid, plan_slug=pid,
                  detail={"program_id": pid, "reason": BATTERY_RED_HOLD_REASON, "red": red,
                          "output": output, "output_empty": output_empty,
                          "battery": att.get("battery"), "sha": att.get("sha"),
                          "held_at": held_at, "hold_reason": hold_reason})
    return True


def _note_battery_red_skip(ledger, pid: str, held_at: float, hold_reason: str) -> None:
    """One typed skip per battery-red hold epoch: the epoch is the LAST
    program_battery_red_held for pid whose held_at == the live row's held_at (exact).
    Not a battery-red hold -> prior behavior (no event)."""
    mine = [e for e in ledger.read() if e.get("detail", {}).get("program_id") == pid]
    epoch = None
    for i, e in enumerate(mine):
        if e.get("kind") == event_program_battery_red_held and e["detail"].get("held_at") == held_at:
            epoch = i
    if epoch is None or any(e.get("kind") == event_program_battery_red_hold_skipped
                            for e in mine[epoch + 1:]):
        return
    ledger.append(kind=event_program_battery_red_hold_skipped, run_id=pid, plan_slug=pid,
                  detail={"program_id": pid, "reason": BATTERY_RED_HOLD_REASON,
                          "held_at": held_at, "hold_reason": hold_reason})


MAIN_REF = "refs/heads/main"
_LS_REMOTE_TIMEOUT_SEC = 60


def _default_ls_remote_main(engine, source) -> str:
    """RED_HOLD_MAIN_MOVED_NOTICE default seam: raw `git ls-remote <repo> refs/heads/main`
    stdout through run_git. A remote URL authenticates with the program user's vault ship
    token the same way completion_on_idle._default_checkout does; a local path needs none."""
    repo_url = (source.repo or "").strip()
    auth_env = None
    if not repo_url.startswith("/"):
        from loom.auth.vault import get_secret
        from loom.core import ship
        from loom.core.preflight import SHIP_TOKEN_SECRET_NAME
        from loom.plan.persist import source_brief

        user_id = str(source_brief(source).config_answers.get("user_id") or "")
        token = get_secret(engine, user_id, SHIP_TOKEN_SECRET_NAME,
                           secret_key=config().loom_secret_key) or ""
        auth_env = ship.askpass_env(token) if token else None
    return run_git(["ls-remote", repo_url, MAIN_REF], timeout=_LS_REMOTE_TIMEOUT_SEC,
                   extra_env=auth_env).stdout


def _parse_ls_remote_main(stdout: str) -> str | None:
    """The sha of the exact `<sha>\trefs/heads/main` line, or None (empty/absent reply)."""
    for line in stdout.splitlines():
        sha, sep, ref = line.partition("\t")
        if sep and ref == MAIN_REF and sha:
            return sha
    return None


def _red_epoch_main(engine, ledger, source, held_at: float, *,
                    read_main=None) -> tuple[str, str] | None:
    """(red_sha, main_sha) of a battery-red hold epoch (the program_battery_red_held whose
    held_at == the live row's, exact); None when not a battery-red hold, or the main read
    failed/was empty (one typed program_red_hold_main_read_failed, as today)."""
    pid = source.program_id
    mine = [e for e in ledger.read() if e.get("detail", {}).get("program_id") == pid]
    red = [e for e in mine if e.get("kind") == event_program_battery_red_held
           and e["detail"].get("held_at") == held_at]
    if not red:
        return None
    red_sha = str(red[-1]["detail"].get("sha") or "")
    base = {"program_id": pid, "red_sha": red_sha, "held_at": held_at, "ref": MAIN_REF}
    try:
        raw = (read_main or _default_ls_remote_main)(engine, source)
    except Exception as exc:  # noqa: BLE001 — any read failure is typed, never fatal to the pass
        ledger.append(kind=event_program_red_hold_main_read_failed, run_id=pid, plan_slug=pid,
                      detail={**base, "reason": "read_error",
                              "error": f"{type(exc).__name__}: {exc}"[:300]})
        return None
    main_sha = _parse_ls_remote_main(raw)
    if main_sha is None:
        ledger.append(kind=event_program_red_hold_main_read_failed, run_id=pid, plan_slug=pid,
                      detail={**base, "reason": "empty_reply", "error": ""})
        return None
    return red_sha, main_sha


def _note_main_moved(ledger, pid: str, held_at: float, red_sha: str, main_sha: str) -> None:
    """One typed program_red_hold_main_moved per new main commit of a battery-red hold."""
    mine = [e for e in ledger.read() if e.get("detail", {}).get("program_id") == pid]
    base = {"program_id": pid, "red_sha": red_sha, "held_at": held_at, "ref": MAIN_REF}
    if main_sha == red_sha or any(
            e.get("kind") == event_program_red_hold_main_moved
            and e["detail"].get("red_sha") == red_sha
            and e["detail"].get("main_sha") == main_sha for e in mine):
        return
    ledger.append(kind=event_program_red_hold_main_moved, run_id=pid, plan_slug=pid,
                  detail={**base, "main_sha": main_sha,
                          "notice": (f"Program {pid} is held for a red battery run on "
                                     f"{red_sha}; {MAIN_REF} has moved to {main_sha} since.")})


_RECHECK_SUFFIX = ".red-recheck.json"


def _recheck_path(pid: str) -> Path:
    return Path(config().graph_checkpoint_path).parent / "completion_attempts" / f"{pid}{_RECHECK_SUFFIX}"


def _read_recheck(pid: str) -> dict | None:
    """The durable checked-commit record, or None. Unreadable -> {"unreadable": True} (blocks a run)."""
    path = _recheck_path(pid)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {"unreadable": True}
    return data if isinstance(data, dict) else {"unreadable": True}


def _write_recheck(pid: str, **detail) -> None:
    path = _recheck_path(pid)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps({"program_id": pid, **detail}, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def _note_recheck_skip(ledger, pid: str, held_at: float, reason: str, **detail) -> None:
    """One typed program_red_hold_recheck_skipped per (held_at, reason, main_sha)."""
    main_sha = detail.get("main_sha", "")
    if any(e.get("kind") == event_program_red_hold_recheck_skipped
           and e["detail"].get("program_id") == pid and e["detail"].get("held_at") == held_at
           and e["detail"].get("reason") == reason and e["detail"].get("main_sha", "") == main_sha
           for e in ledger.read()):
        return
    ledger.append(kind=event_program_red_hold_recheck_skipped, run_id=pid, plan_slug=pid,
                  detail={"program_id": pid, "held_at": held_at, "reason": reason, **detail})


def _resolve_recheck(engine, ledger, pid: str, held_at: float, rc: dict, att: dict) -> None:
    """Apply the recheck attempt's outcome under a held_at compare (exact) in ONE session:
    green -> clear_hold (the single hold writer resume/release use); red -> set_hold with the
    new evidence (new epoch). A hold changed meanwhile (operator) is never touched."""
    green = att.get("outcome") == PROOF_WRITTEN
    base = {"program_id": pid, "red_sha": rc.get("red_sha", ""),
            "checked_sha": rc.get("checked_sha", ""), "sha": att.get("sha"),
            "prior_held_at": held_at}
    hold_reason, red, output, output_empty = ("", [], {}, True) if green else (
        _battery_red_hold_parts(att))
    new_held_at = None
    with Session(engine) as session:
        live = get_hold(session, pid)
        if live is not None and live.held_at == held_at:
            if green:
                clear_hold(session, pid)
            else:
                new_held_at = set_hold(session, program_id=pid, reason=hold_reason).held_at
        else:
            live = None
    if live is None:
        _note_recheck_skip(ledger, pid, held_at, "hold-changed",
                           checked_sha=base["checked_sha"])
        return
    if green:
        ledger.append(kind=event_program_red_hold_recheck_cleared, run_id=pid, plan_slug=pid,
                      detail={**base, "proof": att.get("proof")})
        return
    ledger.append(kind=event_program_battery_red_held, run_id=pid, plan_slug=pid,
                  detail={"program_id": pid, "reason": BATTERY_RED_HOLD_REASON, "red": red,
                          "output": output, "output_empty": output_empty,
                          "battery": att.get("battery"), "sha": att.get("sha"),
                          "held_at": new_held_at, "hold_reason": hold_reason})
    ledger.append(kind=event_program_red_hold_recheck_reheld, run_id=pid, plan_slug=pid,
                  detail={**base, "held_at": new_held_at, "red": red,
                          "hold_reason": hold_reason})


def _clear_green_recheck_hold(engine, ledger, pid: str) -> None:
    """GREEN_RECHECK_CLEARS_UNDER_FINISHED_SKIP: resolve a green recheck the finished skip would
    otherwise step over. Clears (via _resolve_recheck) only the recheck's OWN hold: live held_at ==
    the recheck marker's held_at AND live reason == that epoch's program_battery_red_held
    hold_reason (both exact). Every non-clear with a recheck marker is one typed skip."""
    rc = _read_recheck(pid)
    if rc is None:
        return  # no recheck was ever dispatched: the finished skip as today
    with Session(engine) as session:
        hold = get_hold(session, pid)
        held = (hold.held_at, hold.reason) if hold is not None else None
    if rc.get("unreadable") is True:
        _note_recheck_skip(ledger, pid, held[0] if held else 0.0, "recheck-marker-unreadable")
        return
    rc_held_at = rc.get("held_at")
    if held is None:
        if not any(e.get("kind") == event_program_red_hold_recheck_cleared
                   and e.get("detail", {}).get("program_id") == pid
                   and e["detail"].get("prior_held_at") == rc_held_at for e in ledger.read()):
            _note_recheck_skip(ledger, pid, rc_held_at, "hold-missing")
        return
    held_at, reason = held
    epoch = [e for e in ledger.read() if e.get("kind") == event_program_battery_red_held
             and e.get("detail", {}).get("program_id") == pid
             and e["detail"].get("held_at") == held_at]
    if rc_held_at != held_at or not epoch or epoch[-1]["detail"].get("hold_reason") != reason:
        _note_recheck_skip(ledger, pid, held_at, "hold-not-recheck-owned")
        return
    att = read_attempt(Path(config().graph_checkpoint_path).parent, pid) or {}
    if att.get("outcome") != PROOF_WRITTEN or att.get("sha") == rc.get("red_sha"):
        _note_recheck_skip(ledger, pid, held_at, "recheck-not-green")
        return
    _resolve_recheck(engine, ledger, pid, held_at, rc, att)


def _recheck_red_hold(engine, ledger, source, held_at: float,
                      moved: tuple[str, str] | None, *, completion_step=None) -> None:
    """RED_HOLD_RECHECK_ON_MAIN_MOVE: at most ONE battery attempt per main commit of a
    battery-red hold. The checked commit is written durably BEFORE dispatch, so a restart
    never re-runs it; the attempt itself is the existing completion step."""
    pid = source.program_id
    state_dir = Path(config().graph_checkpoint_path).parent
    rc = _read_recheck(pid)
    if rc is not None and rc.get("unreadable") is True:
        _note_recheck_skip(ledger, pid, held_at, "recheck-marker-unreadable")
        return
    if rc is not None and rc.get("held_at") == held_at:
        att = read_attempt(state_dir, pid) or {}
        outcome = att.get("outcome")
        if outcome in (RED, PROOF_WRITTEN) and att.get("sha") != rc.get("red_sha"):
            _resolve_recheck(engine, ledger, pid, held_at, rc, att)
            return
        if outcome == DISPATCHED:
            _note_recheck_skip(ledger, pid, held_at, "recheck-in-flight",
                               checked_sha=rc.get("checked_sha", ""))
            return
    if moved is None:
        return  # not a battery-red epoch, or the read failure is already typed
    red_sha, main_sha = moved
    if main_sha == red_sha:
        _note_recheck_skip(ledger, pid, held_at, "main-not-moved", main_sha=main_sha)
        return
    if rc is not None and rc.get("checked_sha") == main_sha:
        _note_recheck_skip(ledger, pid, held_at, "already-checked", main_sha=main_sha)
        return
    _write_recheck(pid, checked_sha=main_sha, red_sha=red_sha, held_at=held_at,
                   prior_attempt=read_attempt(state_dir, pid))
    attempt_path(state_dir, pid).unlink(missing_ok=True)
    outcome = (completion_step or maybe_dispatch_completion)(engine, source, ledger=ledger)
    ledger.append(kind=event_program_red_hold_recheck_dispatched, run_id=pid, plan_slug=pid,
                  detail={"program_id": pid, "red_sha": red_sha, "checked_sha": main_sha,
                          "held_at": held_at, "outcome": outcome})


def _dead_blocked(engine, program_id: str) -> dict | None:
    """The dead-blocked picture iff EVERY unfinished issue of the program is
    transitively blocked by a failed node (persist.dead_blocked_issue_ids over the
    ONE program universe) — the program can never progress. None when something
    launchable remains or nothing is dead-blocked."""
    from loom.plan.persist import _runs_by_issue, dead_blocked_issue_ids, unfinished_issue_ids

    with Session(engine) as session:
        runs = _runs_by_issue(session, program_id)  # ONE scan for both predicates
        unfinished = unfinished_issue_ids(session, program_id, runs=runs)
        dead = dead_blocked_issue_ids(session, program_id, unfinished=unfinished, runs=runs)
        if not dead:
            return None
    if unfinished - set(dead):
        return None  # something launchable remains
    return {
        "program_id": program_id,
        "dead_issue_ids": sorted(dead),
        "failed_blockers": sorted({b for bs in dead.values() for b in bs}),
        "blocked_by": {i: sorted(bs) for i, bs in sorted(dead.items())},
        "notice": (f"Program {program_id} cannot progress: {len(dead)} issue(s) are "
                   "blocked by a failed node that the machinery never re-admits. It is "
                   "HELD (typed reason) and no longer owns its deliverables. `resume` "
                   "acknowledges the halt but does not repair the blocker, so the next "
                   "tick holds it again — re-plan the program, or repair the blocker's "
                   "Plane state and re-open it."),
    }


DEAD_FAILED_HOLD_REASON = "dead_failed"


def _dead_failed(engine, program_id: str) -> tuple[dict | None, list[str]]:
    """PROGRAM_HOLD_DEAD_FAILED: (picture, requeueable) for a program the caller already
    proved all-terminal (_stall_terminal_ids). picture iff >=1 node is failed and NO failed
    node is one the reconciler will still requeue (executor._reconciler_owns — the ONE
    requeue rule, never restated); requeueable names the failed nodes that rule still owns
    (hold declined; the caller names them on the idle tick)."""
    with Session(engine) as session:
        failed = sorted(n.issue_id for n in list_program_nodes(session, program_id)
                        if n.status == RunStatus.failed.value)
    if not failed:
        return None, []
    requeueable = [i for i in failed if _reconciler_owns(engine, program_id, i)]
    if requeueable:
        return None, requeueable
    return {
        "program_id": program_id,
        "reason": DEAD_FAILED_HOLD_REASON,
        "failed_ids": failed,
        "notice": (f"Program {program_id} cannot progress: every node is terminal and "
                   f"failed node(s) {', '.join(failed)} will never be requeued. It is HELD "
                   "(typed reason) and skipped until `resume`; a resume re-evaluates it and "
                   "holds it again while the failure stands."),
    }, []


NO_LIVE_RUN_HOLD_REASON = "no_live_run"
# The tick's own "never launch this node" set minus the terminal statuses: in flight.
_IN_FLIGHT_NODE_STATUSES = _TICK_INFLIGHT_OR_TERMINAL - TERMINAL_NODE_STATUSES


def _no_live_run(engine, program_id: str) -> dict | None:
    """The picture iff the program has unfinished nodes, EVERY one reads in flight, and none
    has a run row in any status but cancelled. A live run owns its node; a done or failed run
    is still copied to the node by the mirror or the write-back; a failed node the requeue
    rule owns will run again: each of those is None. Call it under the program lease, where
    no driver can be between stamping a node running and creating its run row."""
    from loom.plan.persist import _runs_by_issue, program_issue_universe

    with Session(engine) as session:
        status_of = {n.issue_id: n.status for n in list_program_nodes(session, program_id)}
        unfinished = sorted(i for i in program_issue_universe(session, program_id)
                            if status_of.get(i) not in TERMINAL_NODE_STATUSES)
        if not unfinished or any(status_of.get(i) not in _IN_FLIGHT_NODE_STATUSES
                                 for i in unfinished):
            return None
        runs = _runs_by_issue(session, program_id)
        if any(r.status != RunStatus.cancelled for i in unfinished for r in runs.get(i, [])):
            return None
        nodes = {i: {"status": status_of[i],
                     "cancelled_run_ids": [r.run_id for r in runs.get(i, [])]}
                 for i in unfinished}
    if any(st == RunStatus.failed.value and _reconciler_owns(engine, program_id, i)
           for i, st in status_of.items()):
        return None
    return {
        "program_id": program_id,
        "reason": NO_LIVE_RUN_HOLD_REASON,
        "nodes": nodes,
        "notice": (f"Program {program_id} has no live run: unfinished node(s) "
                   f"{', '.join(unfinished)} read in flight, but no run is behind them. It is "
                   "HELD (typed reason) and skipped until `resume` or `release`; the next pass "
                   "then drives it, and holds it again while nothing has changed."),
    }


def _hold_no_live_run(engine, ledger, pid: str) -> bool:
    """Hold an un-held program that _no_live_run describes; one typed event per hold. The
    event is appended BEFORE the hold: a crash between the two costs one duplicate event,
    the reverse order costs the hold's only trace. False == drive on as today."""
    picture = _no_live_run(engine, pid)
    if picture is None:
        return False
    with Session(engine) as session:
        if get_hold(session, pid) is not None:
            return False
        ledger.append(kind=event_program_no_live_run_held, run_id=pid, plan_slug=pid,
                      detail=picture)
        set_hold(session, program_id=pid, reason=(
            f"{NO_LIVE_RUN_HOLD_REASON}: " + ", ".join(picture["nodes"]))[:_HOLD_REASON_MAX])
    return True


def _brief_note(ledger: EventLedger, program_id: str):
    """persist.source_brief's dict ledger seam, adapted to the durable EventLedger."""
    def _record(rec: dict) -> None:
        kind = rec.get("kind")
        if not kind:
            return
        ledger.append(kind=kind, run_id=program_id, plan_slug=program_id,
                      detail={k: v for k, v in rec.items() if k != "kind"})

    return _record


# program-advance-nonblocking-launch (DARK): program ids whose handed-off drive worker is
# still alive. The loop never dispatches a second worker for an in-flight program.
_HANDOFF_WORKER_PREFIX = "loom-program-advance-"
_HANDOFF_INFLIGHT: set[str] = set()
_HANDOFF_LOCK = threading.Lock()

# idle-pass-program-advance-failure-event: per-process {program_id: (exception_class, reason)}
# of the last RECORDED advance failure. Cleared on a successful advance; pruned each pass to
# the live program sources. Locked: handed-off workers write it off-loop.
_ADVANCE_FAILURE_SIG: dict[str, tuple[str, str]] = {}
_ADVANCE_FAILURE_LOCK = threading.Lock()
_ADVANCE_FAILURE_REASON_MAX = 500


def _note_advance_failure(ledger: EventLedger, pid: str, exc: BaseException) -> None:
    """One typed program_advance_failed per new failure signature of `pid`."""
    sig = (type(exc).__name__, str(exc)[:_ADVANCE_FAILURE_REASON_MAX])
    with _ADVANCE_FAILURE_LOCK:
        if _ADVANCE_FAILURE_SIG.get(pid) == sig:
            return
        _ADVANCE_FAILURE_SIG[pid] = sig
    ledger.append(kind=event_program_advance_failed, run_id=pid, plan_slug=pid,
                  detail={"program_id": pid, "exception_class": sig[0], "reason": sig[1]})


def _clear_advance_failure(pid: str) -> None:
    with _ADVANCE_FAILURE_LOCK:
        _ADVANCE_FAILURE_SIG.pop(pid, None)


def _default_spawn(name: str, fn: Callable[[], None]) -> None:
    threading.Thread(target=fn, name=name, daemon=True).start()


def _handoff_create_run(ledger: EventLedger, program_id: str, create_run=_create_run):
    """runner_launch's create_run seam on the handed-off path: create the run exactly as
    today, then emit the typed program_advance_handed_off naming the launched run."""
    def _create_and_note(engine, runner, **kw) -> str:
        run_id = create_run(engine, runner, **kw)
        ledger.append(kind=event_program_advance_handed_off, run_id=run_id, plan_slug=program_id,
                      detail={"program_id": program_id,
                              "issue_id": kw.get("plane_issue_id") or "",
                              "run_id": run_id, "handoff": "nonblocking"})
        return run_id
    return _create_and_note


def _drive_program(engine, plane, source, launch, *, ledger, completion_step) -> None:
    """One program's drive: lease + program_tick_drive + post-tick bookkeeping (moved
    verbatim out of advance_idle_programs; runs inline, or on a handed-off worker)."""
    pid = source.program_id
    try:
        with program_lease(pid, lease_dir=program_lease_dir()):
            result = program_tick_drive(engine, plane, pid, launch=launch, ledger=ledger)
            if (not result.halted and not result.launched and not result.paused
                    and _hold_no_live_run(engine, ledger, pid)):
                _clear_advance_failure(pid)
                return  # the typed hold is this pass's record; no idle tick follows it
    except AlreadyExecuting:
        ledger.append(kind=event_program_idle_tick, run_id=pid, plan_slug=pid,
                      detail={"program_id": pid, "reason": "lease-held", "launched": []})
        return
    except Exception as exc:
        logging.getLogger("loom.idle_advance").exception("idle-advance failed for %s", pid)
        _note_advance_failure(ledger, pid, exc)
        return
    _clear_advance_failure(pid)
    evidence = read_program_evidence(engine, pid)
    reason = "advanced"
    battery_reason = None
    requeueable: list[str] = []
    if (config().completion_battery_on_idle and not result.halted
            and not result.launched and not result.paused):
        # program-completion-battery-on-idle (DARK): one durable battery attempt
        # per finished program, dispatched off-loop so the pass stays fast. Decided
        # BEFORE the stall notice: a pass that dispatches the battery never also
        # announces it never ran, and a recorded result names the tick reason.
        (completion_step or maybe_dispatch_completion)(engine, source, ledger=ledger)
        battery_reason = _battery_attempt_reason(pid)
    if result.halted:
        # program-durable-halt: the tick consulted/recorded the halt under the
        # program lease (typed program_halted_skip) — nothing was admitted, and
        # a halted program is not a silent-limbo stall.
        reason = "halted"
    elif not result.launched and not result.paused:
        # program-durable-halt (knob on): dead-blocked is the more specific
        # picture (the unlaunched dependents have no node row, so "every row
        # terminal" would read as a stall). Knob off: the prior stall detector.
        dead = _dead_blocked(engine, pid) if config().program_durable_halt else None
        terminal_ids = None if dead is not None else _stall_terminal_ids(engine, pid, evidence)
        dead_failed = None
        if terminal_ids is not None and config().program_hold_dead_failed:
            dead_failed, requeueable = _dead_failed(engine, pid)
        red_att = (_battery_red_attempt(pid)
                   if dead is None and config().program_battery_red_hold else None)
        if dead is not None:
            reason = "dead_blocked"
            # A dead program is HELD (a stored stop, typed reason) — never a
            # zombie that re-derives its non-admission every tick forever (the
            # #384 class). `resume` acknowledges the halt but CANNOT repair the
            # failed blocker, so a resumed-but-still-dead program is held again
            # on the next tick — and the hold write that does it is always
            # announced (a re-hold after an operator resume is never silent).
            with Session(engine) as session:
                held = get_hold(session, pid) is not None
                if not held:
                    set_hold(session, program_id=pid,
                             reason=("dead-blocked: " + "; ".join(
                                 f"{i} blocked by {','.join(bs)}"
                                 for i, bs in dead["blocked_by"].items()))[:400])
            if not held or not _already_reported(ledger, event_program_dead_blocked, pid):
                ledger.append(kind=event_program_dead_blocked, run_id=pid, plan_slug=pid,
                              detail=dead)
        elif red_att is not None:
            # red-battery-program-hold (DARK): a finished program whose recorded completion
            # battery is RED is HELD with a typed reason (never a no-outcome limbo). A resume
            # clears the hold; the attempt stays RED, so this tick holds it again.
            reason = ("battery-red-held" if _hold_battery_red(engine, ledger, pid, red_att)
                      else (battery_reason or "battery-red"))
        elif battery_reason is not None:
            reason = battery_reason
        elif dead_failed is not None:
            reason = "dead_failed_held"
            # program-hold-dead-failed (DARK): the SAME hold writer dead-blocked uses; a
            # held program is skipped at program_advance_ready (before any board read).
            with Session(engine) as session:
                held = get_hold(session, pid) is not None
                if not held:
                    set_hold(session, program_id=pid, reason=(
                        f"{DEAD_FAILED_HOLD_REASON}: failed "
                        + ", ".join(dead_failed["failed_ids"]))[:_HOLD_REASON_MAX])
            if not held or not _already_reported(ledger, event_program_dead_failed_held, pid):
                ledger.append(kind=event_program_dead_failed_held, run_id=pid, plan_slug=pid,
                              detail=dead_failed)
        elif terminal_ids is not None:
            reason = "stalled"
            if not _already_stalled(ledger, pid):
                notice = (
                    f"Program {pid} has stalled: all {len(terminal_ids)} nodes "
                    f"reached a terminal state ({', '.join(terminal_ids)}) but the "
                    f"acceptance battery never ran and no completion proof exists — "
                    f"the program is neither complete nor failed."
                )
                ledger.append(
                    kind=event_program_stalled, run_id=pid, plan_slug=pid,
                    detail={
                        "program_id": pid,
                        "terminal_ids": terminal_ids,
                        "missing_proof_reason": "acceptance battery never ran / "
                        "no completion proof exists",
                        "notice": notice,
                    },
                )
    tick_detail = {"program_id": pid, "reason": reason, "launched": result.launched,
                   "battery": evidence.battery_summary, "proof": evidence.proof_summary}
    if requeueable:  # knob on: hold declined, a failure the requeue rule still owns
        tick_detail["hold_declined_requeueable"] = requeueable
    ledger.append(kind=event_program_idle_tick, run_id=pid, plan_slug=pid,
                  detail=tick_detail)


def _hand_off(engine, plane, source, launch, *, ledger, completion_step, spawn) -> None:
    """Dispatch _drive_program to an off-loop worker; the loop returns at once."""
    pid = source.program_id
    name = f"{_HANDOFF_WORKER_PREFIX}{pid}"

    def _worker() -> None:
        try:
            _drive_program(engine, plane, source, launch, ledger=ledger,
                           completion_step=completion_step)
        except Exception as exc:  # a worker failure is typed, never silent
            logging.getLogger("loom.idle_advance").exception("handed-off drive failed for %s", pid)
            ledger.append(kind=event_program_idle_tick, run_id=pid, plan_slug=pid,
                          detail={"program_id": pid, "reason": "handoff-worker-failed",
                                  "exc": type(exc).__name__, "launched": []})
        finally:
            with _HANDOFF_LOCK:
                _HANDOFF_INFLIGHT.discard(pid)

    with _HANDOFF_LOCK:
        _HANDOFF_INFLIGHT.add(pid)
    ledger.append(kind=event_program_advance_dispatched, run_id=pid, plan_slug=pid,
                  detail={"program_id": pid, "worker": name})
    try:
        spawn(name, _worker)
    except RuntimeError as exc:  # thread start refused: release the slot, typed reason
        with _HANDOFF_LOCK:
            _HANDOFF_INFLIGHT.discard(pid)
        ledger.append(kind=event_program_idle_tick, run_id=pid, plan_slug=pid,
                      detail={"program_id": pid, "reason": "handoff-spawn-failed",
                              "exc": type(exc).__name__, "launched": []})


def advance_idle_programs(engine, runner, plane, *, ledger=None, now=None, launch_factory=None,
                          restart_pending=None, completion_step=None, spawn=None,
                          read_main=None):
    _now = now or time.time
    if ledger is None:
        ledger = EventLedger(Path(config().graph_checkpoint_path).parent / "events.jsonl", now=_now)
    if restart_pending is None:
        _sd = Path(config().graph_checkpoint_path).parent
        def restart_pending():  # default seam: the real self-deploy restart-pending flag
            return is_restart_pending(_sd)
    nonblocking = config().program_advance_nonblocking
    _spawn = spawn or _default_spawn
    with Session(engine) as session:
        sources = list_program_sources(session)
    live_pids = {s.program_id for s in sources}
    with _ADVANCE_FAILURE_LOCK:
        for gone in [p for p in _ADVANCE_FAILURE_SIG if p not in live_pids]:
            del _ADVANCE_FAILURE_SIG[gone]
    skip_finished = config().program_skip_finished_green
    green_clear = (config().green_recheck_clears_under_finished_skip
                   and config().red_hold_recheck_on_main_move)
    for source in sources:
        pid = source.program_id
        if skip_finished:
            # program-skip-finished-green (DARK): a finished program with a green proof is
            # skipped before any Plane read, dispatch or per-pass event; the ONE typed
            # program_finished_green is its record. Stops qualifying -> driven as today.
            finished = _finished_green_proof(engine, pid)
            if finished is not None:
                if green_clear:
                    _clear_green_recheck_hold(engine, ledger, pid)
                if not _already_reported(ledger, event_program_finished_green, pid):
                    ledger.append(kind=event_program_finished_green, run_id=pid,
                                  plan_slug=pid, detail=finished)
                continue
        # local-board-program-missing-nodes-hold (DARK): the SAME guard tick/execute call;
        # a landed hold makes program_advance_ready False below. Knob off/plane: inert.
        hold_if_program_nodes_missing(engine, pid, path=PATH_IDLE_ADVANCE, ledger=ledger)
        with Session(engine) as session:
            ready = program_advance_ready(session, pid)
            hold = None if ready else get_hold(session, pid)
            held = (hold.held_at, hold.reason) if hold is not None else None
        if not ready:
            if held is not None and config().program_battery_red_hold:
                _note_battery_red_skip(ledger, pid, *held)
                notice = config().red_hold_main_moved_notice
                recheck = config().red_hold_recheck_on_main_move
                if notice or recheck:
                    moved = _red_epoch_main(engine, ledger, source, held[0],
                                            read_main=read_main)
                    if notice and moved is not None:
                        _note_main_moved(ledger, pid, held[0], *moved)
                    if recheck:
                        _recheck_red_hold(engine, ledger, source, held[0], moved,
                                          completion_step=completion_step)
            continue
        if restart_pending():
            # driver-refuse-submit-during-kickstart: a self-deploy restart is owed
            # (liveness.is_restart_pending) — this in-memory runner is about to be
            # killed and replaced. Refuse to submit; the DB row stays queued for the
            # successor/reconciler. Loud typed skip, never a silent return.
            ledger.append(kind=event_driver_submit_skipped_kickstart_pending,
                          run_id=pid, plan_slug=pid,
                          detail={"program_id": pid, "reason": "self-deploy-restart-pending"})
            continue
        if nonblocking:
            with _HANDOFF_LOCK:
                inflight = pid in _HANDOFF_INFLIGHT
            if inflight:
                ledger.append(kind=event_program_idle_tick, run_id=pid, plan_slug=pid,
                              detail={"program_id": pid, "reason": "handoff-inflight",
                                      "launched": []})
                continue
        ctx = _source_launch_ctx(source, ledger=_brief_note(ledger, pid))
        if ctx is None:
            reason = "no-repo" if not (source.repo or "").strip() else "unreadable-brief"
            ledger.append(kind=event_program_idle_tick, run_id=pid, plan_slug=pid,
                          detail={"program_id": pid, "reason": reason, "launched": []})
            continue
        repo_url, user_id, brief = ctx
        if launch_factory is not None:
            launch = launch_factory(pid, user_id, repo_url, brief)
        elif nonblocking:
            launch = runner_launch(engine, runner, user_id=user_id, repo_url=repo_url,
                                   now=_now, program_id=pid, run_brief=brief,
                                   create_run=_handoff_create_run(ledger, pid))
        else:
            launch = runner_launch(engine, runner, user_id=user_id, repo_url=repo_url,
                                   now=_now, program_id=pid, run_brief=brief)
        if nonblocking:
            _hand_off(engine, plane, source, launch, ledger=ledger,
                      completion_step=completion_step, spawn=_spawn)
            continue
        _drive_program(engine, plane, source, launch, ledger=ledger,
                       completion_step=completion_step)
