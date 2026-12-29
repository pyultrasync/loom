import dataclasses
import subprocess
from collections.abc import Callable
from functools import partial
from pathlib import Path

from loom.config import Config, config
from loom.core.check_sandbox import run_check
from loom.core.events import (
    event_checkout_lock_resync_failed,
    event_checkout_lock_resynced,
    event_checkout_sync_ff,
    event_checkout_sync_noop,
    event_checkout_sync_refused_dirty,
    event_checkout_sync_refused_diverged,
)
from loom.core.transports import _default_reply_emit, _probe_sandbox
from loom.workspace import env_provision

SYNCED = "synced"
ALREADY_CURRENT = "already_current"
REFUSED_DIRTY = "refused_dirty"
REFUSED_DIVERGED = "refused_diverged"
REFUSED_LOCK_RESYNC = "refused_lock_resync"
LOCKFILE = "uv.lock"
LOCK_RESYNC_LABEL = "lock_resync"


@dataclasses.dataclass(frozen=True)
class CheckoutSyncResult:
    outcome: str
    sha: str
    reason: str


def _run_git(checkout_path: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(checkout_path), *args],
        capture_output=True, text=True, check=False,
    )
    if proc.returncode != 0:
        raise ValueError(
            f"git {args[0]} failed (exit {proc.returncode}): {proc.stderr.strip()}"
        )
    return proc.stdout.strip()


def _default_emit(kind: str, detail: dict) -> None:
    pass


def _default_resync(checkout_path: Path, *, run: Callable = subprocess.run,
                    cfg: Config | None = None, emit: Callable | None = None) -> tuple[int, str]:
    """The checkout's OWN locked env: reuses env_provision's single installer seam
    (uv sync --frozen --project <checkout>, cwd=<checkout>, bounded timeout). With
    AGENT_SANDBOX on, the same call is first probed (missing runtime/image -> typed
    agent_sandbox_unavailable + AgentSandboxUnavailableError hold, never a host run) and
    then routed through check_sandbox.run_check (token-free per-call container, ONE
    sandboxed_check_ran per call). Off == the prior call byte-for-byte, no event."""
    cfg = cfg or config()
    if not cfg.agent_sandbox:
        return env_provision._default_install_locked_env(str(checkout_path), run=run)
    emit = emit or _default_reply_emit(cfg)
    _probe_sandbox(cfg, run, emit)
    return env_provision._default_install_locked_env(
        str(checkout_path),
        run=partial(run_check, checkout=checkout_path, label=LOCK_RESYNC_LABEL,
                    cfg=cfg, run=run, emit=emit))


def _resync_failure(checkout_path: Path, resync: Callable) -> dict | None:
    """None on success, else the typed ENVIRONMENT failure evidence."""
    try:
        code, output = resync(checkout_path)
    except FileNotFoundError as exc:
        return {"reason": env_provision.REASON_INSTALLER_ABSENT,
                "error_tail": str(exc)[-env_provision.OUTPUT_TAIL_CHARS:]}
    except subprocess.TimeoutExpired:
        return {"reason": env_provision.REASON_INSTALL_TIMEOUT,
                "timeout_sec": env_provision.INSTALL_TIMEOUT_SEC}
    if code != 0:
        return {"reason": env_provision.REASON_INSTALL_NONZERO, "exit_code": code,
                "output_tail": output[-env_provision.OUTPUT_TAIL_CHARS:]}
    return None


def sync_checkout_ff(
    checkout_path: Path,
    target_branch: str,
    *,
    remote: str = "origin",
    run_git: Callable = _run_git,
    emit: Callable = _default_emit,
    lock_resync: bool = False,
    resync: Callable | None = None,
) -> CheckoutSyncResult:
    # Step 1 — dirty check before fetch to avoid masking user changes
    status_out = run_git(checkout_path, "status", "--porcelain")
    if status_out:
        emit(event_checkout_sync_refused_dirty, {"reason": "dirty working tree"})
        return CheckoutSyncResult(REFUSED_DIRTY, sha="", reason="dirty working tree")

    # Step 2 — fetch
    run_git(checkout_path, "fetch", remote, target_branch)

    # Step 3 — divergence counts via rev-list --count (integer comparison)
    behind = int(run_git(checkout_path, "rev-list", "--count", f"HEAD..{remote}/{target_branch}"))
    local_only = int(run_git(checkout_path, "rev-list", "--count", f"{remote}/{target_branch}..HEAD"))

    # Step 4 — diverged (local_only checked first)
    if local_only > 0:
        emit(event_checkout_sync_refused_diverged, {"local_only": local_only})
        return CheckoutSyncResult(
            REFUSED_DIVERGED, sha="",
            reason=f"{local_only} local commit(s) not in {remote}/{target_branch}",
        )

    # Step 5 — already current
    if behind == 0:
        sha = run_git(checkout_path, "rev-parse", "HEAD")
        emit(event_checkout_sync_noop, {})
        return CheckoutSyncResult(ALREADY_CURRENT, sha=sha, reason="")

    # Step 6 — fast-forward (old HEAD read ONLY when lock_resync: off == identical git calls)
    old_sha = run_git(checkout_path, "rev-parse", "HEAD") if lock_resync else ""
    run_git(checkout_path, "merge", "--ff-only", f"{remote}/{target_branch}")
    sha = run_git(checkout_path, "rev-parse", "HEAD")
    emit(event_checkout_sync_ff, {"sha": sha})
    if lock_resync:
        # Step 7 — lockfile crossed? exact path-line equality on a git diff of the two SHAs
        changed = run_git(checkout_path, "diff", "--name-only", old_sha, sha, "--", LOCKFILE)
        if LOCKFILE in changed.splitlines():
            detail = {"old_sha": old_sha, "new_sha": sha, "lockfile": LOCKFILE}
            failure = _resync_failure(checkout_path, resync or partial(_default_resync, emit=emit))
            if failure is not None:
                emit(event_checkout_lock_resync_failed,
                     {**detail, "failure_class": "environment", **failure})
                return CheckoutSyncResult(
                    REFUSED_LOCK_RESYNC, sha=sha,
                    reason=f"locked env re-sync failed: {failure['reason']}")
            emit(event_checkout_lock_resynced, detail)
    return CheckoutSyncResult(SYNCED, sha=sha, reason="")
