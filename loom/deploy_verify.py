"""loom.deploy_verify — B33 deploy verify/rollback outliving the deploy.

A self-deploy that never comes up healthy must not leave loom down until a human
notices. The deploying process writes a PENDING deploy record — {deployed_sha,
predecessor_sha, verify_by} — to work/state so it survives that process exiting or
crashing. A resolver run OUT-OF-PROCESS (a later watchdog tick, never the deployer's
own memory) reads the record, checks real health via the same /healthz seam
self_deploy_check uses (loom.liveness._http_ok), and transitions it: healthy ->
verified; deadline elapsed while still unverified -> restore the predecessor sha
(git reset --hard + guarded restart) and mark rolled-back, adding the non-verifying
sha to the shared bad-sha ledger (loom.liveness.append_bad_sha) so self_deploy_check
refuses to redeploy it (fix-forward-only). One typed event per transition; the
resolve path never returns bare/None (no-silent-seams). All fs/net/clock/subprocess
effects are injectable seams so tests drive it with zero real waits.

Wiring is a FOLLOW-UP slice (out of scope here): resolve_pending_deploy() will be
called from the watchdog tick after self_deploy_check; self_deploy_check will call
record_pending_deploy on a successful deploy.
"""
from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import BaseModel

if TYPE_CHECKING:
    from loom.core.events import EventLedger

# Pending-deploy record file, beside events.jsonl / the self-deploy state files.
PENDING_DEPLOY_FILE = "pending-deploy.json"

# Default verify-by window (wall-clock deadline, persisted in the record so it
# survives the deployer exiting). Overridable per call.
DEPLOY_VERIFY_BY_SEC = 300.0

# Record status — exact string equality (determinism doctrine).
STATUS_PENDING = "pending"
STATUS_VERIFIED = "verified"
STATUS_ROLLED_BACK = "rolled-back"

# Resolver verdict tokens — exact string equality.
DEPLOY_VERIFY_NO_PENDING = "no-pending"
DEPLOY_VERIFY_VERIFIED = "verified"
DEPLOY_VERIFY_HEALTH_MISS = "pending"      # unhealthy but deadline not yet passed
DEPLOY_VERIFY_ROLLED_BACK = "rolled-back"
DEPLOY_VERIFY_ROLLBACK_FAILED = "rollback-failed"
DEPLOY_VERIFY_ALREADY_RESOLVED = "already-resolved"

DEPLOY_VERIFY_RUN_ID = "loom-deploy-verify"  # synthetic run_id: infra event, never a run-path step


class PendingDeploy(BaseModel):
    """Typed pending-deploy record persisted for an out-of-process resolver."""

    deployed_sha: str
    predecessor_sha: str
    verify_by: float
    status: str = STATUS_PENDING


def pending_deploy_path(state_dir: Path) -> Path:
    """Path of the pending-deploy record under ``state_dir``."""
    return state_dir / PENDING_DEPLOY_FILE


def record_pending_deploy(deployed_sha: str, predecessor_sha: str, *,
                          verify_by_sec: float = DEPLOY_VERIFY_BY_SEC,
                          state_dir: Path | None = None,
                          now: Callable[[], float] = time.time,
                          ledger: EventLedger | None = None) -> PendingDeploy:
    """Persist a PENDING deploy record with an absolute verify-by deadline and emit
    one typed event. Called by the deployer on a successful deploy (wired in a
    follow-up slice)."""
    from loom import liveness
    from loom.core.events import event_deploy_verify_pending_recorded
    if state_dir is None:
        state_dir = liveness._state_dir()
    if ledger is None:
        ledger = liveness._events_ledger()
    record = PendingDeploy(deployed_sha=deployed_sha, predecessor_sha=predecessor_sha,
                           verify_by=now() + verify_by_sec, status=STATUS_PENDING)
    path = pending_deploy_path(state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(record.model_dump_json() + "\n", encoding="utf-8")
    ledger.append(kind=event_deploy_verify_pending_recorded, run_id=DEPLOY_VERIFY_RUN_ID,
                  detail={"deployed_sha": deployed_sha, "predecessor_sha": predecessor_sha,
                          "verify_by": record.verify_by})
    return record


def read_pending_deploy(state_dir: Path) -> PendingDeploy | None:
    """The persisted record, or None when absent/empty. A malformed record fails LOUD
    (pydantic ValidationError) — never silently repaired (typed-contracts doctrine)."""
    try:
        raw = pending_deploy_path(state_dir).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    if not raw.strip():
        return None
    return PendingDeploy.model_validate_json(raw)


def clear_pending_deploy(state_dir: Path) -> None:
    """Remove the pending-deploy record (no-op when absent)."""
    pending_deploy_path(state_dir).unlink(missing_ok=True)


def _write_status(state_dir: Path, record: PendingDeploy, status: str) -> None:
    record.status = status
    pending_deploy_path(state_dir).write_text(record.model_dump_json() + "\n", encoding="utf-8")


def resolve_pending_deploy(*, http_ok: Callable[[], bool] | None = None,
                           run: Callable[[list[str]], tuple[int, str]] | None = None,
                           state_dir: Path | None = None,
                           now: Callable[[], float] = time.time,
                           ledger: EventLedger | None = None) -> str:
    """OUT-OF-PROCESS resolver over the persisted pending-deploy record. Reads the
    record, checks real health (the shared /healthz seam), and transitions it:
    healthy -> verified; deadline elapsed still-unhealthy -> restore predecessor
    (git reset --hard + make deploy-restart) + rolled-back + bad-sha ledger; unhealthy
    before the deadline -> stays pending. One typed event per outcome; no bare
    return/None. Every side effect is an injectable seam."""
    from loom import liveness
    from loom.core import events
    if state_dir is None:
        state_dir = liveness._state_dir()
    if http_ok is None:
        http_ok = liveness._http_ok
    if run is None:
        run = liveness._run_cmd
    if ledger is None:
        ledger = liveness._events_ledger()

    record = read_pending_deploy(state_dir)
    if record is None:
        ledger.append(kind=events.event_deploy_verify_no_pending,
                      run_id=DEPLOY_VERIFY_RUN_ID, detail={})
        return DEPLOY_VERIFY_NO_PENDING
    if record.status != STATUS_PENDING:
        return DEPLOY_VERIFY_ALREADY_RESOLVED

    if http_ok():
        _write_status(state_dir, record, STATUS_VERIFIED)
        ledger.append(kind=events.event_deploy_verify_verified, run_id=DEPLOY_VERIFY_RUN_ID,
                      detail={"deployed_sha": record.deployed_sha})
        return DEPLOY_VERIFY_VERIFIED

    if now() < record.verify_by:
        ledger.append(kind=events.event_deploy_verify_health_miss, run_id=DEPLOY_VERIFY_RUN_ID,
                      detail={"deployed_sha": record.deployed_sha, "verify_by": record.verify_by})
        return DEPLOY_VERIFY_HEALTH_MISS

    # Deadline elapsed, still unhealthy -> restore the predecessor sha.
    code, out = run(["git", "reset", "--hard", record.predecessor_sha])
    if code != 0:
        ledger.append(kind=events.event_deploy_verify_rollback_failed, run_id=DEPLOY_VERIFY_RUN_ID,
                      detail={"step": "reset", "returncode": code, "output": out[:500],
                              "predecessor_sha": record.predecessor_sha})
        return DEPLOY_VERIFY_ROLLBACK_FAILED
    code, out = run(["make", "deploy-restart"])
    if code != 0:
        ledger.append(kind=events.event_deploy_verify_rollback_failed, run_id=DEPLOY_VERIFY_RUN_ID,
                      detail={"step": "restart", "returncode": code, "output": out[:500]})
        return DEPLOY_VERIFY_ROLLBACK_FAILED
    liveness.append_bad_sha(state_dir, record.deployed_sha, now=now)
    _write_status(state_dir, record, STATUS_ROLLED_BACK)
    ledger.append(kind=events.event_deploy_verify_rolled_back, run_id=DEPLOY_VERIFY_RUN_ID,
                  detail={"rolled_back_sha": record.deployed_sha,
                          "restored_sha": record.predecessor_sha})
    return DEPLOY_VERIFY_ROLLED_BACK
