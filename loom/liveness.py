"""loom.liveness — B32 watchdog primitives (beat writer + pure decision).

The watchdog keeps the run engine alive across a restart/crash (SIMULATION R1):
a periodic beat writer stamps a liveness file, and a pure decision function
tells the shell watchdog whether to KICKSTART the engine, LOG_ONLY, or do
nothing.

Two seams, mirroring loom's canonical injectable-wait pattern (loom/core/ship.py,
loom/workspace/mirrors.py): the beat writer takes keyword-only ``sleep=`` (loop cadence) and stamps each beat with an injectable wall-clock ``clock=`` (``time.time``) defaulting to real time, so no bare wait is reachable from tests and a beat stays meaningful across a restart; the decision function is PURE — beat age and an active-runs flag in, a
verdict out — so the shell entrypoint calls it with no filesystem or DB access.
An "active run" is a loom.db run in ``running`` or ``resuming`` state
(storage.RunStatus, GRAPH-SPEC §5.1); resolving that flag belongs to the sibling
wiring plan, never to this module.
"""
from __future__ import annotations

import argparse
import fcntl
import os
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.request import URLError

if TYPE_CHECKING:
    from loom.core.events import EventLedger

# Default beat cadence and staleness window in seconds; overridable per call.
BEAT_INTERVAL_SEC = 30.0
STALE_THRESHOLD_SEC = 90.0  # three missed beats before the engine is deemed stale

# Beats are stamped under work/state/liveness/<name>.
LIVENESS_DIR = Path("work/state/liveness")

# Decision verdicts — exact string equality (determinism doctrine).
FRESH = "fresh"
KICKSTART = "kickstart"
LOG_ONLY = "log-only"


def beat_path(name: str, *, base_dir: Path | None = None) -> Path:
    """Path of the beat file for ``name`` under the liveness dir."""
    return (base_dir or LIVENESS_DIR) / name


def write_beat(name: str, *, base_dir: Path | None = None,
               clock: Callable[[], float] | None = None) -> Path:
    """Stamp the beat file for ``name`` with the current wall-clock time.

    One stamp — the periodic loop is ``run_beat_loop``. The directory is created
    on demand; the tick is written as plain text so a shell watchdog can read it
    without a parser.
    """
    clock = clock or time.time
    path = beat_path(name, base_dir=base_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{clock():.6f}\n")
    return path


def read_beat_age(name: str, *, base_dir: Path | None = None,
                  clock: Callable[[], float] | None = None) -> float | None:
    """Seconds since the beat file was last stamped, or None if it is missing or
    unreadable (the degenerate case the watchdog treats as stale)."""
    clock = clock or time.time
    path = beat_path(name, base_dir=base_dir)
    try:
        stamped = float(path.read_text().strip())
    except (FileNotFoundError, ValueError):
        return None
    return clock() - stamped


def run_beat_loop(name: str, *, interval_sec: float = BEAT_INTERVAL_SEC,
                  base_dir: Path | None = None,
                  sleep: Callable[[float], None] | None = None,
                  clock: Callable[[], float] | None = None,
                  iterations: int | None = None) -> int:
    """Stamp the beat file every ``interval_sec`` seconds.

    Injectable ``sleep``/``clock`` (canonical loom seam) let tests drive the
    loop with zero real waits. ``iterations`` bounds the loop for tests and
    one-shot callers; production leaves it None for an unbounded daemon loop.
    Returns the number of beats written.
    """
    sleep = sleep or time.sleep
    clock = clock or time.time
    count = 0
    while iterations is None or count < iterations:
        write_beat(name, base_dir=base_dir, clock=clock)
        count += 1
        sleep(interval_sec)
    return count


ENDPOINT_DOWN = "endpoint-down"  # /healthz not answering - the server-beat path owns a full outage


def decide_heartbeat(beat_age_sec: float | None, stale_threshold_sec: float,
                     healthz_ok: bool, has_active_runs: bool) -> str:
    """Pure verdict for the reconciler-LOOP heartbeat (the false-healthy gap): the
    background loop can wedge while the asyncio server beat and /healthz stay live,
    so a stale LOOP heartbeat WHILE /healthz answers 200 is the signal a health-only
    (or server-beat-only) watchdog misses.

    - loop beat fresh (age within threshold)          -> FRESH
    - loop beat stale AND /healthz down               -> ENDPOINT_DOWN (server-beat/
      self-deploy path already owns a full outage; defer so we never double-kickstart)
    - loop beat stale, /healthz 200, active runs       -> LOG_ONLY (safe-restart
      doctrine: never kill the server under running/resuming runs)
    - loop beat stale, /healthz 200, no active runs    -> KICKSTART

    A None/negative age (missing beat or clock step-back) is stale, mirroring decide().
    """
    stale = beat_age_sec is None or beat_age_sec < 0 or beat_age_sec > stale_threshold_sec
    if not stale:
        return FRESH
    if not healthz_ok:
        return ENDPOINT_DOWN
    return LOG_ONLY if has_active_runs else KICKSTART


def decide(beat_age_sec: float | None, stale_threshold_sec: float,
           has_active_runs: bool) -> str:
    """Pure watchdog verdict over a beat age and an active-runs flag.

    - beat fresh (age within threshold)              -> FRESH     (no action)
    - beat stale (age past threshold, or missing)
        with active runs (running/resuming)          -> LOG_ONLY  (never kill)
        with no active runs                          -> KICKSTART (engine down)

    A None ``beat_age_sec`` — no beat file — and any NEGATIVE age (a clock step-back / post-reboot regression, when the stamp reads later than now) are both treated as stale, never fresh.
    """
    stale = beat_age_sec is None or beat_age_sec < 0 or beat_age_sec > stale_threshold_sec
    if not stale:
        return FRESH
    return LOG_ONLY if has_active_runs else KICKSTART


# --- Supervised-log truncate-rotation (B32): pure size predicate + in-place act ---
ROTATE_MAX_BYTES = 50 * 1024 * 1024  # rotate a supervised log once it passes 50 MB


def should_rotate(size_bytes: int, max_bytes: int = ROTATE_MAX_BYTES) -> bool:
    """Pure predicate: True when a log at ``size_bytes`` has grown past ``max_bytes``
    (strict ``>`` — a file exactly at the cap is left alone)."""
    return size_bytes > max_bytes


def rotate_log(path: Path, *, max_bytes: int = ROTATE_MAX_BYTES) -> bool:
    """Truncate-rotate ``path`` when it exceeds ``max_bytes``: copy its bytes to a
    single ``<path>.1`` (replacing any prior copy), then truncate ``path`` to empty
    IN PLACE so a supervised writer's already-open FD keeps appending to the same
    inode. Returns True when a rotation happened; a missing or under-cap file is a
    no-op returning False."""
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        return False
    if not should_rotate(size, max_bytes):
        return False
    path.with_name(path.name + ".1").write_bytes(path.read_bytes())
    with path.open("r+b") as fh:
        fh.truncate(0)
    return True


def _stale_default() -> float:
    """WATCHDOG_STALE_SEC env override for the staleness window; default 900s."""
    return float(os.environ.get("WATCHDOG_STALE_SEC", "900"))


def _heartbeat_stale_default() -> float:
    """WATCHDOG_HEARTBEAT_STALE_SEC env override for the reconciler-loop heartbeat
    staleness window; default 900s. Read directly off os.environ exactly like
    _stale_default (this watchdog process is config-light by design)."""
    return float(os.environ.get("WATCHDOG_HEARTBEAT_STALE_SEC", "900"))


# --- Shared deploy lock (serializes check+kickstart across `make deploy-restart`
#     and the watchdog). ONE defining site for the lock PATH; both consumers reach
#     it only through `python -m loom.liveness deploy-lock -- <cmd>`, so neither the
#     Makefile nor the shell watchdog hardcodes the path (no drift). fcntl flock is
#     portable to macOS (where launchctl runs) and auto-releases if a holder dies.
DEPLOY_LOCK_PATH = Path("work/state/deploy.lock")  # the single lock-path defining site
DEPLOY_LOCK_BUSY_CODE = 75  # EX_TEMPFAIL: another deployer holds the lock (skip this tick)


def deploy_lock_path() -> Path:
    """The one shared deploy-lock file. LOOM_DEPLOY_LOCK overrides it (tests/operator);
    otherwise the single DEPLOY_LOCK_PATH literal — no second hardcoded copy anywhere."""
    override = os.environ.get("LOOM_DEPLOY_LOCK")
    return Path(override) if override else DEPLOY_LOCK_PATH


def acquire_deploy_lock(path: Path) -> int | None:
    """Non-blocking exclusive flock on ``path`` (created on demand). Returns the held
    fd on success (caller closes it to release), or None when another holder owns the
    lock — fcntl makes the refusal immediate and deterministic, no wait/poll."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd


def _run_argv(argv: list[str]) -> int:
    """Real runner seam for the wrapped command: inherit stdio so the child's logs
    flow through, return its exit code."""
    return subprocess.run(argv, check=False).returncode


def run_under_deploy_lock(argv: list[str], *, path: Path | None = None,
                          run: Callable[[list[str]], int] | None = None,
                          log: Callable[[str], None] | None = None) -> int:
    """Run ``argv`` while holding the shared deploy lock (non-blocking policy). On
    contention the wrapped command is NOT run — log a skip and return
    DEPLOY_LOCK_BUSY_CODE so the caller self-heals next tick; otherwise run under the
    lock and return the command's code, always releasing the lock."""
    path = path or deploy_lock_path()
    run = run or _run_argv
    log = log or (lambda m: print(m, file=sys.stderr))
    fd = acquire_deploy_lock(path)
    if fd is None:
        log("loom deploy-lock: another deployer holds the lock - skipping (self-heals next tick).")
        return DEPLOY_LOCK_BUSY_CODE
    try:
        return run(argv)
    finally:
        os.close(fd)



# --- B51 self-deploy currency check: merged-means-running for the loom server ---
# The launchd watchdog tick (scripts/loom-watchdog.sh) invokes this AFTER its
# stale/decide duties. When origin/main has advanced past local HEAD AND loom is
# idle (no running/resuming run) it fast-forwards, calls the guarded
# `make deploy-restart`, and verifies the server answers on port 5757 within a
# bounded wait. Every step is behind an injectable seam so tests never touch git,
# the DB, the network, or a real clock; every failure emits a distinct loud ledger
# event; a verify-timeout additionally remembers the non-verifying sha (bad-sha
# ledger, fix-forward-only) and a failed/refused restart or verify-timeout persists a
# restart-pending flag so a later tick retries the guarded restart (no rollback).
SERVER_PORT = 5757  # env-registry SERVER_PORT default; the self-deploy HTTP verify target
DEPLOY_VERIFY_TIMEOUT_SEC = 60.0   # bounded wait for the restarted server to answer
DEPLOY_VERIFY_INTERVAL_SEC = 1.0   # poll cadence during the verify wait (1s)
SELF_DEPLOY_RUN_ID = "loom-self-deploy"  # synthetic run_id for the infra ledger events

# Self-deploy verdict tokens — exact string equality (determinism doctrine).
SELF_DEPLOY_DISABLED = "disabled"
SELF_DEPLOY_CURRENT = "current"
SELF_DEPLOY_ACTIVE = "active-runs"
SELF_DEPLOY_FETCH_FAILED = "fetch-failed"
SELF_DEPLOY_COMPARE_FAILED = "compare-failed"
SELF_DEPLOY_DB_UNREADABLE = "db-unreadable"
SELF_DEPLOY_PULL_FAILED = "pull-failed"
SELF_DEPLOY_RESTART_FAILED = "restart-failed"
SELF_DEPLOY_VERIFY_TIMEOUT = "verify-timeout"
SELF_DEPLOY_DEPLOYED = "verified"
SELF_DEPLOY_BAD_SHA = "bad-sha-refused"  # refuse to (re)start onto a known-bad sha

# Failure-aware self-deploy state files under work/state/ (beside events.jsonl).
BAD_SHAS_FILE = "self-deploy-bad-shas"                # append-only '<sha>\t<timestamp>' ledger
RESTART_PENDING_FILE = "self-deploy-restart-pending"  # flag: a guarded restart is owed
RUNNING_SHA_FILE = "self-deploy-running-sha"          # frozen boot sha of the running server


def _self_deploy_enabled() -> bool:
    """LOOM_SELF_DEPLOY env gate (default on) for the B51 currency check. Off only
    for an explicit falsey token; read directly off os.environ exactly like
    _stale_default (this watchdog process is config-light by design)."""
    return os.environ.get("LOOM_SELF_DEPLOY", "1").strip().lower() not in {
        "0", "false", "no", "off", ""}


def _verify_timeout_default() -> float:
    """WATCHDOG_VERIFY_SEC env override for the post-self-deploy HTTP verify window;
    default 60s. Read directly off os.environ exactly like _stale_default (this
    watchdog process is config-light by design)."""
    return float(os.environ.get("WATCHDOG_VERIFY_SEC", "60"))


def _run_cmd(cmd: list[str]) -> tuple[int, str]:
    """Real subprocess seam: run ``cmd``, return (returncode, combined out+err)."""
    p = subprocess.run(cmd, capture_output=True, text=True, check=False)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def _active_runs() -> int | None:
    """Count loom.db runs in running/resuming state (the exact states the Makefile
    deploy-restart guard and the shell watchdog key on). Returns None — treated as
    fail-safe 'do not deploy' — when loom.db is absent or the query cannot run, so
    self-deploy never acts against an unreadable substrate (risk-note directive)."""
    db = Path("loom.db")
    if not db.exists():
        return None
    try:
        con = sqlite3.connect(str(db))
        try:
            row = con.execute(
                "SELECT count(*) FROM runs WHERE status IN ('running','resuming')"
            ).fetchone()
        finally:
            con.close()
        return int(row[0])
    except (sqlite3.DatabaseError, ValueError, OSError):
        return None


def _http_ok(port: int = SERVER_PORT) -> bool:
    """True when the loom server answers 200 on /healthz ({\\\"status\\\":\\\"ok\\\"}); any
    connection error (connection-refused mid-restart is the expected transient the
    bounded wait absorbs) or non-200 is False."""
    from urllib.request import urlopen

    try:
        with urlopen(f"http://127.0.0.1:{port}/healthz", timeout=5) as resp:
            return resp.status == 200
    except (URLError, OSError, TimeoutError):
        return False


def _events_ledger() -> EventLedger:
    """The append-only JSONL ledger the server/reconciler already write to
    (work/state/events.jsonl) — so self-deploy failures land in the established
    channel, not a hand-rolled log line."""
    from loom.config import config
    from loom.core.events import EventLedger

    return EventLedger(Path(config().graph_checkpoint_path).parent / "events.jsonl")


# --- Failure-aware self-deploy state: bad-sha memory + restart-pending flag ---
def _state_dir() -> Path:
    """The shared work/state dir (parent of the graph checkpoint / events ledger);
    self-deploy state lives beside events.jsonl, not in a new location."""
    from loom.config import config

    return Path(config().graph_checkpoint_path).parent


def read_bad_shas(state_dir: Path) -> set[str]:
    """Set of origin/main shas a prior self-deploy left non-verifying (verify-timeout).
    Each line is '<sha>\\t<timestamp>', keyed on the leading sha; missing file -> empty."""
    try:
        lines = (state_dir / BAD_SHAS_FILE).read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return set()
    return {ln.split("\t", 1)[0] for ln in lines if ln.strip()}


def append_bad_sha(state_dir: Path, sha: str, *,
                   now: Callable[[], float] = time.time) -> None:
    """Append '<sha>\\t<timestamp>' to the append-only bad-sha ledger (created on demand);
    read_bad_shas dedups on the sha, so a repeat append is harmless."""
    path = state_dir / BAD_SHAS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(f"{sha}\t{now()}\n")


def is_restart_pending(state_dir: Path) -> bool:
    """True when a guarded deploy-restart is owed (pull landed but the restart
    failed/was refused, or verify timed out) — existence of the flag file."""
    return (state_dir / RESTART_PENDING_FILE).exists()


def set_restart_pending(state_dir: Path) -> None:
    """Persist the restart-owed flag (created on demand)."""
    path = state_dir / RESTART_PENDING_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("1\n", encoding="utf-8")


def clear_restart_pending(state_dir: Path) -> None:
    """Clear the restart-owed flag — only a verified restart calls this."""
    (state_dir / RESTART_PENDING_FILE).unlink(missing_ok=True)


def read_running_sha(state_dir: Path) -> str | None:
    """The git sha the running server FROZE at process start (write_running_sha),
    or None when the file is absent/empty. The currency check reads THIS frozen stamp
    — never a live git call — so a pulled-but-unrestarted checkout is seen as drift."""
    try:
        sha = (state_dir / RUNNING_SHA_FILE).read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None
    return sha or None


def write_running_sha(state_dir: Path, sha: str) -> None:
    """Stamp the sha the server process started from (overwrite, single line)."""
    path = state_dir / RUNNING_SHA_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{sha}\n", encoding="utf-8")


def record_startup_sha(*, run: Callable[[list[str]], tuple[int, str]] | None = None,
                       state_dir: Path | None = None) -> str | None:
    """Called ONCE at server process start (app_from_config): read the on-disk HEAD —
    the sha the process is launching from — and freeze it to RUNNING_SHA_FILE so the
    currency check can later see a pulled-but-unrestarted checkout as drift. Fail-open:
    an unresolvable or absent git HEAD writes nothing and returns None; boot never
    crashes on this best-effort stamp."""
    run = run or _run_cmd
    if state_dir is None:
        state_dir = _state_dir()
    try:
        code, out = run(["git", "rev-parse", "HEAD"])
    except OSError:
        return None
    if code != 0:
        return None
    sha = out.strip()
    if sha:
        write_running_sha(state_dir, sha)
    return sha or None


def head_is_bad(*, run: Callable[[list[str]], tuple[int, str]] | None = None,
                state_dir: Path | None = None) -> bool:
    """True when current HEAD is a sha recorded in the bad-sha ledger — the guard the
    shell watchdog consults before kickstarting (never restart the server onto a sha
    whose deploy already failed verification). Fail-open: an unresolvable HEAD returns
    False so a genuine outage still recovers."""
    run = run or _run_cmd
    if state_dir is None:
        state_dir = _state_dir()
    code, out = run(["git", "rev-parse", "HEAD"])
    if code != 0:
        return False
    return out.strip() in read_bad_shas(state_dir)


WATCHDOG_HEARTBEAT_RUN_ID = "loom-watchdog"  # synthetic run_id: an infra event, never a run-path step


def heartbeat_check(
    *,
    name: str = "reconciler",
    stale_threshold_sec: float,
    has_active_runs: bool,
    base_dir: Path | None = None,
    read_age: Callable[..., float | None] | None = None,
    http_ok: Callable[[], bool] | None = None,
    ledger: EventLedger | None = None,
    clock: Callable[[], float] | None = None,
) -> str:
    """Resolve the reconciler-LOOP heartbeat verdict and emit the typed event.

    Reads the LOOP beat file (default 'reconciler', written once per reconciler pass
    by loom.server.app._loop) with an injectable clock, checks /healthz, and delegates
    to the pure decide_heartbeat. When the loop is stale WHILE /healthz answers 200
    (verdict kickstart or log-only) it appends ONE typed
    watchdog_heartbeat_stale_kickstart event under a synthetic run_id (infra, never a
    run-path step) so the restart is attributable and never silent. Returns the verdict
    token; the shell branches on it and reuses the SAME guarded kickstart path. Every
    side effect is an injectable seam so tests drive it with zero fs/net/clock.
    """
    read_age = read_age or read_beat_age
    http_ok = http_ok or _http_ok
    if ledger is None:
        ledger = _events_ledger()
    age = read_age(name, base_dir=base_dir, clock=clock)
    healthz_ok = http_ok()
    verdict = decide_heartbeat(age, stale_threshold_sec, healthz_ok, has_active_runs)
    if verdict in (KICKSTART, LOG_ONLY):
        from loom.core.events import event_watchdog_heartbeat_stale_kickstart
        ledger.append(kind=event_watchdog_heartbeat_stale_kickstart,
                      run_id=WATCHDOG_HEARTBEAT_RUN_ID,
                      detail={"verdict": verdict, "beat_age_sec": age,
                              "stale_threshold_sec": stale_threshold_sec,
                              "healthz_ok": healthz_ok,
                              "has_active_runs": has_active_runs})
    return verdict


# --- completion-attempt-blocks-self-deploy (COMPLETION_ATTEMPT_BLOCKS_RESTART, dark) ---
# ONE rule for both the self-deploy idle check and the guarded `make deploy-restart`
# (via the `completion-guard` CLI). Mirrors completion_on_idle's marker literals without
# importing it (that import chain is heavy for the watchdog); a test locks the two equal.
COMPLETION_ATTEMPTS_DIR = "completion_attempts"
COMPLETION_ATTEMPT_DISPATCHED = "dispatched"
COMPLETION_GUARD_IDLE = "idle"


def completion_attempt_blocks(state_dir: Path, *, now: Callable[[], float] = time.time,
                              enabled: bool | None = None,
                              window_sec: float | None = None) -> list[dict]:
    """Completion attempts that count as active work: marker outcome == 'dispatched' and
    0 <= now() - ts < window_sec. Knob off -> [] without reading any marker. Unreadable or
    ts-less markers never count (no ts = no bound on staleness)."""
    import json

    from loom.config import config

    cfg = config()
    if enabled is None:
        enabled = cfg.completion_attempt_blocks_restart
    if not enabled:
        return []
    if window_sec is None:
        window_sec = cfg.completion_attempt_active_window_sec
    t = now()
    active: list[dict] = []
    for path in sorted((Path(state_dir) / COMPLETION_ATTEMPTS_DIR).glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict) or data.get("outcome") != COMPLETION_ATTEMPT_DISPATCHED:
            continue
        ts = data.get("ts")
        if isinstance(ts, bool) or not isinstance(ts, (int, float)):
            continue
        age = t - float(ts)
        if 0 <= age < window_sec:
            active.append({"program_id": str(data.get("program_id") or path.stem),
                           "age_sec": round(age, 1)})
    return active


def completion_guard_check(*, state_dir: Path | None = None, ledger: EventLedger | None = None,
                           now: Callable[[], float] = time.time) -> str:
    """Guarded-restart side of the rule: 'idle', or a one-line refusal reason naming each
    blocking attempt plus ONE typed deploy_restart_refused_completion_attempt event."""
    if state_dir is None:
        state_dir = _state_dir()
    blocking = completion_attempt_blocks(state_dir, now=now)
    if not blocking:
        return COMPLETION_GUARD_IDLE
    if ledger is None:
        ledger = _events_ledger()
    from loom.core.events import event_deploy_restart_refused_completion_attempt
    ledger.append(kind=event_deploy_restart_refused_completion_attempt,
                  run_id=SELF_DEPLOY_RUN_ID, detail={"attempts": blocking})
    names = ", ".join(f"{a['program_id']} ({a['age_sec']}s ago)" for a in blocking)
    return f"completion attempt(s) in flight: {names}"


def self_deploy_check(
    *,
    run: Callable[[list[str]], tuple[int, str]] | None = None,
    active_runs: Callable[[], int | None] | None = None,
    http_ok: Callable[[], bool] | None = None,
    ledger: EventLedger | None = None,
    enabled: bool | None = None,
    sleep: Callable[[float], None] | None = None,
    monotonic: Callable[[], float] | None = None,
    verify_timeout_sec: float = DEPLOY_VERIFY_TIMEOUT_SEC,
    verify_interval_sec: float = DEPLOY_VERIFY_INTERVAL_SEC,
    state_dir: Path | None = None,
    now: Callable[[], float] = time.time,
    verify_rollback: bool | None = None,
) -> str:
    """B51 currency check, failure-aware. Returns one verdict token; on any failure
    appends a distinct loud ledger event and never leaves a half-deploy.

    Sequence (each step gated on the prior succeeding):
      fetch origin main -> compare HEAD..origin/main -> rev-parse origin/main ->
      bad-sha refusal -> active-runs guard -> (behind?) pull --ff-only ->
      make deploy-restart -> bounded HTTP verify on port 5757.

    Failure memory (replaces the old behind==0 'leave-as-was'): a verify-timeout
    appends the non-verifying sha to the bad-sha ledger — the only exit is a newer
    origin/main commit (fix-forward) — and a failed/refused restart OR a verify
    timeout persists a restart-pending flag so a later tick RETRIES the guarded
    restart even at behind==0, clearing it only on a verified restart. Every side
    effect is an injectable seam so tests drive it with zero git/DB/net/wait.
    """
    if enabled is None:
        enabled = _self_deploy_enabled()
    if not enabled:
        return SELF_DEPLOY_DISABLED
    run = run or _run_cmd
    active_runs = active_runs or _active_runs
    http_ok = http_ok or _http_ok
    sleep = sleep or time.sleep
    monotonic = monotonic or time.monotonic
    if ledger is None:
        ledger = _events_ledger()
    if state_dir is None:
        state_dir = _state_dir()
    if verify_rollback is None:
        from loom.config import config
        verify_rollback = config().deploy_verify_rollback

    code, out = run(["git", "fetch", "origin", "main"])
    if code != 0:
        ledger.append(kind="self_deploy_fetch_failed", run_id=SELF_DEPLOY_RUN_ID,
                      detail={"returncode": code, "output": out[:500]})
        return SELF_DEPLOY_FETCH_FAILED

    code, out = run(["git", "rev-list", "--count", "HEAD..origin/main"])
    if code != 0:
        ledger.append(kind="self_deploy_compare_failed", run_id=SELF_DEPLOY_RUN_ID,
                      detail={"returncode": code, "output": out[:500]})
        return SELF_DEPLOY_COMPARE_FAILED
    try:
        behind = int(out.strip())
    except ValueError:
        ledger.append(kind="self_deploy_compare_failed", run_id=SELF_DEPLOY_RUN_ID,
                      detail={"output": out[:500]})
        return SELF_DEPLOY_COMPARE_FAILED
    pending = is_restart_pending(state_dir)
    # Running-sha currency: the live process executes the sha it BOOTED from, frozen at
    # startup (read_running_sha), NOT whatever the checkout was later pulled to. A frozen
    # stamp differing from the live on-disk HEAD is drift (pulled-but-unrestarted) that
    # must restart even at behind==0. A non-empty HEAD is required — an unresolvable HEAD
    # is fail-open, never spurious drift; when no stamp exists (recorded is None) no extra
    # git call runs, preserving the prior behaviour exactly.
    running_drift = False
    recorded = read_running_sha(state_dir)
    if recorded is not None:
        code, head_out = run(["git", "rev-parse", "HEAD"])
        head = head_out.strip() if code == 0 else ""
        if head and head != recorded:
            from loom.core.events import event_self_deploy_running_sha_drift
            running_drift = True
            ledger.append(kind=event_self_deploy_running_sha_drift,
                          run_id=SELF_DEPLOY_RUN_ID,
                          detail={"running_sha": recorded, "head_sha": head})
    if behind == 0 and not pending and not running_drift:
        return SELF_DEPLOY_CURRENT

    # Resolve the tip we would (re)start onto; refuse it if a prior deploy of this
    # exact sha timed out verification (bad-sha memory — fix-forward is the only exit).
    code, out = run(["git", "rev-parse", "origin/main"])
    if code != 0:
        ledger.append(kind="self_deploy_compare_failed", run_id=SELF_DEPLOY_RUN_ID,
                      detail={"returncode": code, "output": out[:500]})
        return SELF_DEPLOY_COMPARE_FAILED
    target = out.strip()
    if target in read_bad_shas(state_dir):
        ledger.append(kind="self_deploy_bad_sha_refused", run_id=SELF_DEPLOY_RUN_ID,
                      detail={"sha": target, "behind": behind})
        return SELF_DEPLOY_BAD_SHA

    n = active_runs()
    if n is None:
        ledger.append(kind="self_deploy_db_unreadable", run_id=SELF_DEPLOY_RUN_ID,
                      detail={"behind": behind})
        return SELF_DEPLOY_DB_UNREADABLE
    if n != 0:
        return SELF_DEPLOY_ACTIVE
    blocking = completion_attempt_blocks(state_dir, now=now)
    if blocking:
        from loom.core.events import event_self_deploy_completion_attempt_active
        ledger.append(kind=event_self_deploy_completion_attempt_active,
                      run_id=SELF_DEPLOY_RUN_ID,
                      detail={"behind": behind, "attempts": blocking})
        return SELF_DEPLOY_ACTIVE

    # wire-deploy-verify-rollback-dark: the pre-pull HEAD is the rollback target (knob on only).
    predecessor = ""
    if verify_rollback:
        code, out = run(["git", "rev-parse", "HEAD"])
        predecessor = out.strip() if code == 0 else ""

    if behind > 0:
        code, out = run(["git", "pull", "--ff-only", "origin", "main"])
        if code != 0:
            ledger.append(kind="self_deploy_pull_failed", run_id=SELF_DEPLOY_RUN_ID,
                          detail={"returncode": code, "output": out[:500]})
            return SELF_DEPLOY_PULL_FAILED

    code, out = run(["make", "deploy-restart"])
    if code != 0:
        set_restart_pending(state_dir)
        ledger.append(kind="self_deploy_restart_failed", run_id=SELF_DEPLOY_RUN_ID,
                      detail={"returncode": code, "output": out[:500]})
        return SELF_DEPLOY_RESTART_FAILED

    deadline = monotonic() + verify_timeout_sec
    while True:
        if http_ok():
            clear_restart_pending(state_dir)
            ledger.append(kind="self_deploy_deployed", run_id=SELF_DEPLOY_RUN_ID,
                          detail={"behind": behind})
            if verify_rollback:
                _record_deploy_for_verify(target, predecessor, state_dir=state_dir,
                                          now=now, ledger=ledger)
            from loom.integration_run import run_post_deploy_probes
            run_post_deploy_probes(run=run, ledger=ledger, old_sha=recorded, new_sha=target)
            return SELF_DEPLOY_DEPLOYED
        if monotonic() >= deadline:
            append_bad_sha(state_dir, target, now=now)
            set_restart_pending(state_dir)
            ledger.append(kind="self_deploy_verify_timeout", run_id=SELF_DEPLOY_RUN_ID,
                          detail={"timeout_sec": verify_timeout_sec, "sha": target})
            return f"{SELF_DEPLOY_VERIFY_TIMEOUT} (server still down after {int(verify_timeout_sec)}s)"
        sleep(verify_interval_sec)


DEPLOY_VERIFY_PASS_DISABLED = "disabled"
DEPLOY_VERIFY_PASS_ERROR = "resolve-error"


def _record_deploy_for_verify(target: str, predecessor: str, *, state_dir: Path,
                              now: Callable[[], float], ledger: EventLedger) -> None:
    """Record the B33 pending-deploy entry for a verified self-deploy, or emit a typed
    deploy_verify_record_skipped carrying why it could not (no silent seam)."""
    from loom import deploy_verify
    from loom.core.events import event_deploy_verify_record_skipped
    if not predecessor:
        reason = "predecessor_unresolved"
    elif predecessor == target:
        reason = "predecessor_equals_target"
    else:
        deploy_verify.record_pending_deploy(target, predecessor, state_dir=state_dir,
                                            now=now, ledger=ledger)
        return
    ledger.append(kind=event_deploy_verify_record_skipped, run_id=SELF_DEPLOY_RUN_ID,
                  detail={"reason": reason, "deployed_sha": target,
                          "predecessor_sha": predecessor})


def deploy_verify_pass(*, enabled: bool | None = None,
                       http_ok: Callable[[], bool] | None = None,
                       run: Callable[[list[str]], tuple[int, str]] | None = None,
                       state_dir: Path | None = None,
                       now: Callable[[], float] = time.time,
                       ledger: EventLedger | None = None) -> str:
    """Watchdog-tick pass (separate process from the deploy) that resolves the pending-deploy
    record through loom.deploy_verify.resolve_pending_deploy. Off -> typed skip, nothing else.
    A resolved record (verified / rolled-back / already-resolved) is cleared with a typed
    event. A resolve error (malformed record, OSError) is a typed skip that leaves the record."""
    from loom import deploy_verify
    from loom.core.events import (
        event_deploy_verify_pass_skipped,
        event_deploy_verify_pending_cleared,
    )
    if enabled is None:
        from loom.config import config
        enabled = config().deploy_verify_rollback
    if ledger is None:
        ledger = _events_ledger()
    if not enabled:
        ledger.append(kind=event_deploy_verify_pass_skipped,
                      run_id=deploy_verify.DEPLOY_VERIFY_RUN_ID, detail={"reason": "disabled"})
        return DEPLOY_VERIFY_PASS_DISABLED
    if state_dir is None:
        state_dir = _state_dir()
    try:
        verdict = deploy_verify.resolve_pending_deploy(http_ok=http_ok, run=run,
                                                       state_dir=state_dir, now=now,
                                                       ledger=ledger)
    except (ValueError, OSError) as exc:  # pydantic ValidationError is a ValueError
        ledger.append(kind=event_deploy_verify_pass_skipped,
                      run_id=deploy_verify.DEPLOY_VERIFY_RUN_ID,
                      detail={"reason": "resolve_error",
                              "error": f"{type(exc).__name__}: {exc}"[:500]})
        return DEPLOY_VERIFY_PASS_ERROR
    if verdict in (deploy_verify.DEPLOY_VERIFY_VERIFIED, deploy_verify.DEPLOY_VERIFY_ROLLED_BACK,
                   deploy_verify.DEPLOY_VERIFY_ALREADY_RESOLVED):
        deploy_verify.clear_pending_deploy(state_dir)
        ledger.append(kind=event_deploy_verify_pending_cleared,
                      run_id=deploy_verify.DEPLOY_VERIFY_RUN_ID, detail={"verdict": verdict})
    return verdict


def main(argv: list[str] | None = None) -> int:
    """Thin watchdog CLI with NO decision logic of its own. ``decide`` reads a beat
    age off the filesystem and delegates the verdict to the pure :func:`decide`; the
    loom.db active-runs flag is supplied by the shell caller (``--active``/``--idle``)
    so this module stays DB-free (module docstring contract). ``rotate`` applies the
    pure size predicate. Prints one lowercase token/word to stdout; the shell branches
    on it via exact-string ``case``."""
    from loom.config import load_env

    load_env()  # entrypoint-only .env load, before the argparse defaults read os.environ
    parser = argparse.ArgumentParser(prog="loom.liveness")
    sub = parser.add_subparsers(dest="cmd", required=True)

    d = sub.add_parser("decide")
    d.add_argument("--name", default="server")
    d.add_argument("--stale-sec", type=float, default=_stale_default())
    d.add_argument("--base-dir", default=None)
    g = d.add_mutually_exclusive_group(required=True)
    g.add_argument("--active", dest="active", action="store_true")
    g.add_argument("--idle", dest="active", action="store_false")

    r = sub.add_parser("rotate")
    r.add_argument("path")
    r.add_argument("--max-bytes", type=int, default=ROTATE_MAX_BYTES)

    sub.add_parser("self-deploy")  # B51 currency check; env-gated, takes no args
    sub.add_parser("deploy-verify")  # B33 pending-deploy resolution pass; DEPLOY_VERIFY_ROLLBACK-gated
    sub.add_parser("kickstart-guard")  # bad-sha refusal for the shell kickstart branch
    sub.add_parser("completion-guard")  # completion-attempt rule for make deploy-restart
    sub.add_parser("doctor")  # operator doctor: agent sandbox image + egress proxy lines

    h = sub.add_parser("heartbeat-check")  # false-healthy loop-wedge check (reconciler beat + /healthz)
    h.add_argument("--name", default="reconciler")
    h.add_argument("--stale-sec", type=float, default=_heartbeat_stale_default())
    h.add_argument("--base-dir", default=None)
    hg = h.add_mutually_exclusive_group(required=True)
    hg.add_argument("--active", dest="active", action="store_true")
    hg.add_argument("--idle", dest="active", action="store_false")

    dl = sub.add_parser("deploy-lock")  # run a wrapped command under the shared deploy lock
    dl.add_argument("command", nargs=argparse.REMAINDER)

    args = parser.parse_args(argv)
    if args.cmd == "decide":
        base = Path(args.base_dir) if args.base_dir else None
        age = read_beat_age(args.name, base_dir=base)
        print(decide(age, args.stale_sec, args.active))
    elif args.cmd == "self-deploy":
        print(self_deploy_check(verify_timeout_sec=_verify_timeout_default()))
    elif args.cmd == "deploy-verify":
        print(deploy_verify_pass())
    elif args.cmd == "kickstart-guard":
        print("refuse" if head_is_bad() else "ok")
    elif args.cmd == "completion-guard":
        print(completion_guard_check())
    elif args.cmd == "doctor":
        from loom.config import config
        from loom.core.agent_sandbox import sandbox_image_line
        from loom.egress_proxy import egress_proxy_line

        print(sandbox_image_line(config()))
        print(egress_proxy_line(config().agent_sandbox_proxy))
    elif args.cmd == "heartbeat-check":
        base = Path(args.base_dir) if args.base_dir else None
        print(heartbeat_check(name=args.name, stale_threshold_sec=args.stale_sec,
                              base_dir=base, has_active_runs=args.active))
    elif args.cmd == "deploy-lock":
        cmd = args.command[1:] if args.command and args.command[0] == "--" else args.command
        return run_under_deploy_lock(cmd)
    else:
        print("rotated" if rotate_log(Path(args.path), max_bytes=args.max_bytes) else "kept")
    return 0


if __name__ == "__main__":  # pragma: no cover - process entrypoint
    sys.exit(main())
