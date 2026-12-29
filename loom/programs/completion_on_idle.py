"""program-completion-battery-on-idle (DARK, COMPLETION_BATTERY_ON_IDLE): one durable
acceptance-battery attempt per finished program, made from the idle tick.

A program whose every node is done gets its declared battery run ONCE on an off-loop
worker against a fresh checkout of its target repo's origin/main (park_checkout's
resolved_checkout — never a live checkout). All green writes the completion proof;
otherwise a typed red / run_failed / no_battery outcome is recorded. The attempt is a
marker file at <state>/completion_attempts/<program>.json written BEFORE the worker
spawns, so it survives restart and events-ledger GC and is never re-run. One typed event
per outcome, never per tick.

SIMULATION program-execution matrix: P-EXEC (finished program -> battery -> proof).
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from datetime import UTC, datetime
from functools import partial
from pathlib import Path

from sqlmodel import Session

from loom.battery.__main__ import run_program
from loom.battery.scenario import AttributedCheckout, BatteryCommandContext
from loom.config import config
from loom.core.agent_sandbox import AgentSandboxConfigError, AgentSandboxUnavailableError
from loom.core.check_sandbox import run_check
from loom.core.events import (
    event_battery_env_install_env_withheld,
    event_battery_env_provision_failed,
    event_battery_env_provision_skipped,
    event_battery_env_provisioned,
    event_battery_library_outcome_classified,
    event_program_completion_attempt_redispatch_skipped,
    event_program_completion_attempt_redispatched,
    event_program_completion_battery_dispatched,
    event_program_completion_battery_failed,
    event_program_completion_battery_no_battery,
    event_program_completion_battery_red,
    event_program_completion_battery_skipped,
    event_program_completion_proof_attempt_listed,
    event_program_completion_proof_written,
)
from loom.core.transports import _probe_sandbox, build_withheld_env
from loom.park_checkout import ParkCheckoutTransportError, resolved_checkout
from loom.plan.edges import list_program_nodes, list_program_sources
from loom.plan.program_run import delivery_refs
from loom.plan.proof import AttemptRecord, CompletionProof, ProofScenarioRow, write_proof
from loom.programs.program_evidence import (
    declared_battery_name,
    default_battery_root,
    default_proof_dir,
)
from loom.programs.read_model import read_proof_artifacts
from loom.storage import RunStatus
from loom.workspace import env_provision
from loom.workspace.git import GitError, run_git

DISPATCHED = "dispatched"
PROOF_WRITTEN = "proof_written"
RED = "red"
RUN_FAILED = "run_failed"
NO_BATTERY = "no_battery"
SKIPPED = "skipped"
SANDBOX_INSTALL_LABEL = "battery_env_install"

_log = logging.getLogger("loom.completion_on_idle")


def attempt_path(state_dir: Path, program_id: str) -> Path:
    return Path(state_dir) / "completion_attempts" / f"{program_id}.json"


def read_attempt(state_dir: Path, program_id: str) -> dict | None:
    """The recorded attempt, or None. An unreadable marker still blocks a re-run."""
    path = attempt_path(state_dir, program_id)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {"outcome": "unreadable"}
    return data if isinstance(data, dict) else {"outcome": "unreadable"}


def _write_attempt(state_dir: Path, program_id: str, outcome: str, **detail) -> None:
    path = attempt_path(state_dir, program_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"program_id": program_id, "outcome": outcome, "ts": time.time(), **detail}
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def all_nodes_done(engine, program_id: str) -> bool:
    with Session(engine) as session:
        nodes = list_program_nodes(session, program_id)
    return bool(nodes) and all(n.status == RunStatus.done.value for n in nodes)


def _default_spawn(name: str, fn: Callable[[], None]) -> None:
    threading.Thread(target=fn, name=name, daemon=True).start()


def _default_head_sha(path: Path) -> str:
    return run_git(["-C", str(path), "rev-parse", "HEAD"]).stdout.strip()


@contextmanager
def _default_checkout(engine, repo_url: str, user_id: str):
    """A fresh origin/main checkout: fetch the user's mirror (when present) with the
    vault ship token, then a detached temp worktree off it (or an authenticated clone)."""
    from loom.workspace.mirrors import fetch, mirror_path

    cfg = config()
    auth_env = None
    if not repo_url.startswith("/"):
        from loom.auth.vault import get_secret
        from loom.core import ship
        from loom.core.preflight import SHIP_TOKEN_SECRET_NAME

        token = get_secret(engine, user_id, SHIP_TOKEN_SECRET_NAME,
                           secret_key=cfg.loom_secret_key) or ""
        if token:
            auth_env = ship.askpass_env(token)
    home = Path(cfg.loom_home)
    mirror = mirror_path(repo_url, user_id, home)
    if (mirror / "HEAD").exists():
        try:
            fetch(mirror, auth_env=auth_env)
        except GitError as exc:
            raise ParkCheckoutTransportError(str(exc)) from exc
    with resolved_checkout(repo_url, user_id, home, auth_env=auth_env) as co:
        yield co.path


def _emit(ledger, kind: str, pid: str, detail: dict) -> None:
    ledger.append(kind=kind, run_id=pid, plan_slug=pid, detail=detail)


def _fail(ledger, state_dir, pid: str, stage: str, failure_class: str, reason: str,
          **extra) -> str:
    _write_attempt(state_dir, pid, RUN_FAILED, stage=stage, failure_class=failure_class,
                   reason=reason, **extra)
    _emit(ledger, event_program_completion_battery_failed, pid,
          {"program_id": pid, "stage": stage, "failure_class": failure_class,
           "reason": reason, **extra})
    return RUN_FAILED


def _red_command_evidence(results) -> dict[str, dict]:
    """{scenario_id: {exit_code, output}} for RED rows that carry command evidence;
    empty when none do (the red event then keeps its exact prior shape). A classified row
    (LIBRARY_RED_OUTCOME_CLASS) always carries an entry with its additive outcome_class."""
    return {r.scenario_id: {"exit_code": r.exit_code, "output": r.output,
                            **({"outcome_class": r.outcome_class}
                               if r.outcome_class is not None else {})}
            for r in results
            if r.status == "red" and (r.exit_code is not None or r.output != ""
                                      or r.outcome_class is not None)}


class _BatteryEnvProvisionError(Exception):
    """The locked install failed on the battery checkout; no scenario
    runs and the attempt is recorded environment-class (never red, never work)."""

    def __init__(self, reason: str, evidence: dict) -> None:
        super().__init__(reason)
        self.reason = reason
        self.evidence = evidence


def _provision_checkout(ledger, pid: str, path: Path, install) -> None:
    """battery-checkout-locked-env-provision: the build workspace's locked-install rule
    (env_provision.missing_lock_markers, exclude_env_dir, the installer seam) on the battery
    checkout before any scenario. Exactly one typed event per outcome; failure raises."""
    ws = str(path)
    tail = env_provision.OUTPUT_TAIL_CHARS
    missing = env_provision.missing_lock_markers(ws)
    if missing:
        _emit(ledger, event_battery_env_provision_skipped, pid,
              {"program_id": pid, "reason": env_provision.REASON_NO_LOCKED_ENV,
               "missing": missing, "checkout": ws})
        return
    reason, evidence = None, {}
    try:
        env_provision.exclude_env_dir(ws)
    except (GitError, OSError) as exc:  # never install a diff-visible env
        reason = env_provision.REASON_EXCLUDE_UNWRITABLE
        evidence = {"error_tail": str(exc)[-tail:]}
    if reason is None:
        try:
            code, output = install(ws)
        except FileNotFoundError as exc:
            reason = env_provision.REASON_INSTALLER_ABSENT
            evidence = {"installer": env_provision.INSTALL_CMD[0],
                        "error_tail": str(exc)[-tail:]}
        except subprocess.TimeoutExpired:
            reason = env_provision.REASON_INSTALL_TIMEOUT
            evidence = {"timeout_sec": env_provision.INSTALL_TIMEOUT_SEC}
        else:
            env_path = path / env_provision.ENV_DIR
            if code != 0:
                reason = env_provision.REASON_INSTALL_NONZERO
                evidence = {"exit_code": code, "output_tail": output[-tail:]}
            elif not env_provision.env_present(env_path):
                reason = env_provision.REASON_ENV_ABSENT_AFTER_INSTALL
                evidence = {"env_path": str(env_path)}
            else:
                _emit(ledger, event_battery_env_provisioned, pid,
                      {"program_id": pid, "checkout": ws, "env_path": str(env_path),
                       "installer": " ".join(env_provision.INSTALL_CMD)})
                return
    _emit(ledger, event_battery_env_provision_failed, pid,
          {"program_id": pid, "reason": reason, "failure_class": "environment",
           "checkout": ws, **evidence})
    raise _BatteryEnvProvisionError(reason, evidence)


def _battery_installer(ledger, pid: str, *, run: Callable = subprocess.run
                       ) -> Callable[[str], tuple[int, str]]:
    """battery-installer-withheld-env: the default battery-checkout installer. Switch off ->
    env_provision._default_install_locked_env(ws, run=run), byte-identical to today. On ->
    the same installer with run bound to env=build_withheld_env() (the ONE allowlist agents
    and check commands use) and one typed battery_env_install_env_withheld per install.
    AGENT_SANDBOX on -> probe, then the same installer argv through check_sandbox.run_check."""
    cfg = config()
    if cfg.agent_sandbox:
        withheld = cfg.battery_declared_command_withheld_env

        def _sandbox_emit(kind: str, detail: dict) -> None:
            _emit(ledger, kind, pid, detail)

        def _sandboxed(ws: str) -> tuple[int, str]:
            env_kw: dict = {}
            if withheld:
                env_kw["env"] = build_withheld_env()
                _emit(ledger, event_battery_env_install_env_withheld, pid,
                      {"program_id": pid, "checkout": ws, "kept": sorted(env_kw["env"])})
            _probe_sandbox(cfg, run, _sandbox_emit)
            return env_provision._default_install_locked_env(ws, run=partial(
                run_check, checkout=ws, label=SANDBOX_INSTALL_LABEL, cfg=cfg, run=run,
                emit=_sandbox_emit, **env_kw))
        return _sandboxed
    if not config().battery_declared_command_withheld_env:
        return partial(env_provision._default_install_locked_env, run=run)

    def _install(ws: str) -> tuple[int, str]:
        env = build_withheld_env()
        _emit(ledger, event_battery_env_install_env_withheld, pid,
              {"program_id": pid, "checkout": ws, "kept": sorted(env)})
        return env_provision._default_install_locked_env(ws, run=partial(run, env=env))
    return _install


def maybe_dispatch_completion(engine, source, *, ledger, state_dir=None, proof_dir=None,
                              battery_root=None, spawn=_default_spawn, checkout=None,
                              run_battery=run_program, head_sha=_default_head_sha,
                              now=time.time, install_env=None) -> str | None:
    """Dispatch the one completion-battery attempt for a finished program. Returns the
    outcome token recorded this tick, or None (not finished / already attempted).
    NEVER raises: an unexpected error is a typed dispatch failure."""
    pid = source.program_id
    try:
        cfg = config()
        state_dir = Path(state_dir) if state_dir is not None else (
            Path(cfg.graph_checkpoint_path).parent)
        proof_dir = Path(proof_dir) if proof_dir is not None else default_proof_dir()
        battery_root = Path(battery_root) if battery_root is not None else (
            default_battery_root())
        if not all_nodes_done(engine, pid):
            return None
        if read_attempt(state_dir, pid) is not None:
            return None  # outcome already announced once; no per-tick event
        skip = None
        if cfg.probe_program_id.strip() and pid == cfg.probe_program_id:
            skip = "probe-program-owned"
        else:
            proofs = read_proof_artifacts(proof_dir, pid)
            if isinstance(proofs, list) and proofs:
                skip = "proof-exists"
        if skip is not None:
            _write_attempt(state_dir, pid, SKIPPED, reason=skip)
            _emit(ledger, event_program_completion_battery_skipped, pid,
                  {"program_id": pid, "reason": skip})
            return SKIPPED
        from loom.plan.persist import source_brief  # lazy: persist imports the plan package

        brief = source_brief(source)
        declared = [u.id for u in brief.use_cases]
        name, why = declared_battery_name(engine, pid)
        if name is not None and not sorted((battery_root / name).glob("scenario_*.py")):
            why = "no-scenarios"
        if name is None or why == "no-scenarios":
            _write_attempt(state_dir, pid, NO_BATTERY, battery=name, reason=why)
            _emit(ledger, event_program_completion_battery_no_battery, pid,
                  {"program_id": pid, "battery": name, "reason": why,
                   "declared_use_cases": declared})
            return NO_BATTERY
        user_id = str(brief.config_answers.get("user_id") or "")
        repo_url = (source.repo or "").strip()
        if not repo_url:
            return _fail(ledger, state_dir, pid, "resolve", "environment", "no-repo")
        _write_attempt(state_dir, pid, DISPATCHED, battery=name, repo=repo_url)
        _emit(ledger, event_program_completion_battery_dispatched, pid,
              {"program_id": pid, "battery": name, "repo": repo_url})
        worker = partial(
            _run_worker, ledger=ledger, pid=pid, name=name, repo_url=repo_url,
            user_id=user_id, declared=declared, state_dir=state_dir, proof_dir=proof_dir,
            battery_root=battery_root,
            checkout=checkout or partial(_default_checkout, engine),
            run_battery=run_battery, head_sha=head_sha, now=now, install_env=install_env,
            library_bound=brief.library_deliverable,
            merged_pull_requests=delivery_refs(engine, pid))
        spawn(f"loom-completion-{pid}", worker)
        return DISPATCHED
    except Exception as exc:  # noqa: BLE001 — never raises out of the idle pass
        _log.exception("completion-battery dispatch failed for %s", pid)
        try:
            _emit(ledger, event_program_completion_battery_failed, pid,
                  {"program_id": pid, "stage": "dispatch", "failure_class": "work",
                   "reason": str(exc)[:500]})
        except Exception:  # noqa: BLE001 — the ledger itself failed; logged loud
            _log.exception("completion-battery failure event lost for %s", pid)
        return None


REDISPATCH_REASON = "stale-dispatched-marker-after-restart"


def _redispatch_skip(ledger, pid: str, reason: str, age: float) -> None:
    _emit(ledger, event_program_completion_attempt_redispatch_skipped, pid,
          {"program_id": pid, "attempt_id": pid, "marker_age_sec": round(age, 1),
           "reason": reason})


def redispatch_stale_attempts(engine, *, ledger, state_dir=None, proof_dir=None,
                              battery_root=None, spawn=_default_spawn, checkout=None,
                              run_battery=run_program, head_sha=_default_head_sha,
                              now=time.time, install_env=None) -> list[str]:
    """stale-dispatch-marker-redispatch (DARK, COMPLETION_ATTEMPT_REDISPATCH_STALE): called ONCE
    per process start. A marker with outcome 'dispatched', a numeric ts with
    now() - ts >= COMPLETION_ATTEMPT_ACTIVE_WINDOW_SEC and no redispatched=True gets ONE
    re-dispatch: marker rewritten FIRST (redispatched=True, redispatched_from_ts, ts=now()), then one
    typed event, then the worker spawn. Knob off -> [] without reading any marker. Never raises."""
    cfg = config()
    if not cfg.completion_attempt_redispatch_stale:
        return []
    window_sec = cfg.completion_attempt_active_window_sec
    state_dir = Path(state_dir) if state_dir is not None else (
        Path(cfg.graph_checkpoint_path).parent)
    proof_dir = Path(proof_dir) if proof_dir is not None else default_proof_dir()
    battery_root = Path(battery_root) if battery_root is not None else default_battery_root()
    with Session(engine) as session:
        sources = list_program_sources(session)
    t = now()
    redispatched: list[str] = []
    for source in sources:
        pid = source.program_id
        att = read_attempt(state_dir, pid)
        if att is None or att.get("outcome") != DISPATCHED or att.get("redispatched") is True:
            continue
        ts = att.get("ts")
        if isinstance(ts, bool) or not isinstance(ts, (int, float)):
            _redispatch_skip(ledger, pid, "marker-ts-unreadable", 0.0)
            continue
        age = t - float(ts)
        if age < window_sec:
            continue  # inside the restart guard's active window: worker may be alive
        name, repo_url = att.get("battery"), att.get("repo")
        if not name or not repo_url:
            _redispatch_skip(ledger, pid, "marker-missing-battery-or-repo", age)
            continue
        try:
            from loom.plan.persist import source_brief  # lazy: persist imports the plan package

            brief = source_brief(source)
            _write_attempt(state_dir, pid, DISPATCHED, battery=name, repo=repo_url,
                           redispatched=True, redispatched_from_ts=float(ts), ts=t)
            _emit(ledger, event_program_completion_attempt_redispatched, pid,
                  {"program_id": pid, "attempt_id": pid, "marker_age_sec": round(age, 1),
                   "window_sec": window_sec, "reason": REDISPATCH_REASON, "battery": name})
            worker = partial(
                _run_worker, ledger=ledger, pid=pid, name=name, repo_url=repo_url,
                user_id=str(brief.config_answers.get("user_id") or ""),
                declared=[u.id for u in brief.use_cases], state_dir=state_dir,
                proof_dir=proof_dir, battery_root=battery_root,
                checkout=checkout or partial(_default_checkout, engine),
                run_battery=run_battery, head_sha=head_sha, now=now, install_env=install_env,
                library_bound=brief.library_deliverable,
                merged_pull_requests=delivery_refs(engine, pid))
            spawn(f"loom-completion-{pid}", worker)
            redispatched.append(pid)
        except Exception as exc:  # noqa: BLE001 — one bad marker never kills the startup pass
            _log.exception("stale completion re-dispatch failed for %s", pid)
            _redispatch_skip(ledger, pid, f"error: {str(exc)[:300]}", age)
    return redispatched


def _run_worker(*, ledger, pid, name, repo_url, user_id, declared, state_dir, proof_dir,
                battery_root, checkout, run_battery, head_sha, now,
                install_env=None, library_bound=False, merged_pull_requests=()) -> str:
    """The off-loop attempt: checkout -> battery -> one typed outcome (never raises)."""
    cfg = config()
    classify = (bool(library_bound) and cfg.battery_library_test_binding
                and cfg.library_red_outcome_class)
    try:
        with checkout(repo_url, user_id) as path:
            sha = head_sha(path)
            _provision_checkout(ledger, pid, Path(path),
                                install_env or _battery_installer(ledger, pid))
            context = BatteryCommandContext(program_id=pid, program_slug=name,
                                            library_bound=classify)
            results = run_battery(name, AttributedCheckout(path, context=context),
                                  battery_root=battery_root)
    except ParkCheckoutTransportError as exc:
        return _fail(ledger, state_dir, pid, "checkout", "environment", str(exc)[:500])
    except _BatteryEnvProvisionError as exc:
        return _fail(ledger, state_dir, pid, "provision", "environment", exc.reason,
                     **exc.evidence)
    except AgentSandboxUnavailableError as exc:  # missing runtime/image: environment hold
        return _fail(ledger, state_dir, pid, "sandbox", "environment", exc.reason,
                     pending_gate=exc.pending_gate)
    except AgentSandboxConfigError as exc:  # unusable sandbox setting: environment
        return _fail(ledger, state_dir, pid, "sandbox", "environment",
                     f"config:{exc.setting}", detail=exc.detail)
    except Exception as exc:  # noqa: BLE001 — any battery error is a typed work outcome
        _log.exception("completion battery failed for %s", pid)
        return _fail(ledger, state_dir, pid, "battery", "work", str(exc)[:500])
    try:
        if not results:
            _write_attempt(state_dir, pid, NO_BATTERY, battery=name, reason="no-scenarios-ran")
            _emit(ledger, event_program_completion_battery_no_battery, pid,
                  {"program_id": pid, "battery": name, "reason": "no-scenarios-ran",
                   "declared_use_cases": declared})
            return NO_BATTERY
        total = len(results)
        reds = [r.scenario_id for r in results if r.status == "red"]
        green = total - len(reds)
        if reds:
            evidence = _red_command_evidence(results)
            # PROGRAM_BATTERY_RED_HOLD only: persist the (already COMMAND_OUTPUT_MAX-bounded)
            # red command evidence in the durable marker so the hold reason can carry it.
            held_evidence = ({"evidence": evidence}
                             if evidence and config().program_battery_red_hold else {})
            _write_attempt(state_dir, pid, RED, battery=name, sha=sha, red=reds,
                           green=green, total=total, **held_evidence)
            red_detail = {"program_id": pid, "battery": name, "sha": sha, "red": reds,
                          "green": green, "total": total}
            if evidence:
                red_detail["evidence"] = evidence
            _emit(ledger, event_program_completion_battery_red, pid, red_detail)
            classes = {r.scenario_id: {"outcome_class": r.outcome_class,
                                       "exit_code": r.exit_code}
                       for r in results if r.status == "red" and r.outcome_class is not None}
            if classes:
                _emit(ledger, event_battery_library_outcome_classified, pid,
                      {"program_id": pid, "battery": name, "sha": sha, "classes": classes})
            return RED
        stamp = datetime.fromtimestamp(now(), UTC)
        proof = CompletionProof(
            program_id=pid, date=stamp.strftime("%Y-%m-%d"),
            probe_id="completion-battery-on-idle", sha=sha, timestamp=stamp.isoformat(),
            outcome_ref="SUCCESS", declared_use_cases=declared,
            attempts=[AttemptRecord(attempt=1, sha=sha, outcome=PROOF_WRITTEN)],
            merged_pull_requests=list(merged_pull_requests),
            scenario_rows=[ProofScenarioRow(scenario_id=r.scenario_id, status=r.status,
                                            detail=r.theme, commands=r.commands)
                           for r in results])
        written = write_proof(proof, proof_dir)
        if written is None:
            return _fail(ledger, state_dir, pid, "write", "work", "proof-write-held")
        _write_attempt(state_dir, pid, PROOF_WRITTEN, battery=name, proof=written.name,
                       sha=sha, green=green, total=total)
        _emit(ledger, event_program_completion_proof_written, pid,
              {"program_id": pid, "battery": name, "proof": written.name, "sha": sha,
               "green": green, "total": total})
        _emit(ledger, event_program_completion_proof_attempt_listed, pid,
              {"program_id": pid, "sha": sha})
        return PROOF_WRITTEN
    except Exception as exc:  # noqa: BLE001 — any write error is a typed work outcome
        _log.exception("completion proof write failed for %s", pid)
        return _fail(ledger, state_dir, pid, "write", "work", str(exc)[:500])
