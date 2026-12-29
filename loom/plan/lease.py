"""Single-flight program-execution lease (loom-program-execute-lease).

Exactly one executor may drive a program at a time. Both entry paths — the manual
`python -m loom.plan execute` and the B59 watchdog refire (which invokes that same
main()) — funnel through loom.plan.__main__._execute, which wraps execute_program in
this lease. A durable lockfile under work/state/leases carries {pid, ts}; a fresh,
live holder refuses a second acquirer with a typed AlreadyExecuting; a stale holder
(ts older than stale_after OR a dead pid) is expired and the new executor proceeds.
Single-host only (kin to the predecessor run_slots one-run-per-lane) — no distributed lock.
Mirrors the loom.liveness deploy-lock idiom: fcntl flock guards the read-decide-write
critical section; {pid, ts} content carries the held-state / stale verdict.
Wired by loom.plan.__main__._execute.
"""
from __future__ import annotations

import fcntl
import json
import os
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

# A held lease older than this (with a holder we cannot positively confirm dead via
# pid liveness) is stealable — the crash-recovery bound. In-module default; the
# stale_after seam is injectable per-call so tests never rely on wall-clock.
DEFAULT_STALE_AFTER_SEC = 3600


class AlreadyExecuting(RuntimeError):
    """A live, fresh executor already holds this program's lease. The loser raises this
    typed verdict and exits without launching a duplicate run — never a grepped string."""

    def __init__(self, program_id: str, holder_pid: int, holder_ts: float) -> None:
        self.program_id = program_id
        self.holder_pid = holder_pid
        self.holder_ts = holder_ts
        super().__init__(
            f"program {program_id!r} already executing: held by pid {holder_pid} "
            f"since ts {holder_ts}"
        )


def _pid_alive(pid: int) -> bool:
    """Portable liveness: os.kill(pid, 0). ProcessLookupError (ESRCH) -> gone;
    PermissionError (EPERM) -> exists but not ours -> alive."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def lease_path(lease_dir: Path, program_id: str) -> Path:
    return lease_dir / f"program-{program_id}.lease"


def program_lease_dir() -> Path:
    """The durable lease directory. LOOM_PROGRAM_LEASE_DIR overrides it (tests/operator);
    otherwise work/state/leases beside the graph checkpoint — mirrors
    liveness.deploy_lock_path's env-override precedent (the one lock-path idiom)."""
    override = os.environ.get("LOOM_PROGRAM_LEASE_DIR")
    if override:
        return Path(override)
    from loom.config import config
    return Path(config().graph_checkpoint_path).parent / "leases"


def _release(path: Path, pid: int) -> None:
    """Unlink ONLY our own lease — never a holder that already stole the slot back."""
    try:
        holder = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return
    if int(holder.get("pid", -1)) == pid:
        path.unlink(missing_ok=True)


@contextmanager
def program_lease(
    program_id: str,
    *,
    lease_dir: Path,
    now: Callable[[], float] = time.time,
    pid: int | None = None,
    stale_after: float = DEFAULT_STALE_AFTER_SEC,
    pid_alive: Callable[[int], bool] = _pid_alive,
) -> Iterator[None]:
    """Acquire the single-flight lease for program_id, yield, and release on ANY exit
    (normal or error). Raises AlreadyExecuting when a fresh, live holder owns it.
    Deterministic: clock (now), identity (pid), liveness (pid_alive) are injected seams;
    no bare time call is reachable from tests. flock guards the read-decide-write window;
    the {pid, ts} content is the held-state / stale marker."""
    pid = os.getpid() if pid is None else pid
    lease_dir.mkdir(parents=True, exist_ok=True)
    path = lease_path(lease_dir, program_id)
    fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        raw = os.pread(fd, 65536, 0).decode("utf-8").strip()
        if raw:
            holder = json.loads(raw)
            fresh = (now() - float(holder["ts"])) <= stale_after
            if fresh and pid_alive(int(holder["pid"])):
                raise AlreadyExecuting(program_id, int(holder["pid"]), float(holder["ts"]))
        payload = json.dumps({"pid": pid, "ts": now()}).encode("utf-8")
        os.ftruncate(fd, 0)
        os.pwrite(fd, payload, 0)
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    try:
        yield
    finally:
        _release(path, pid)
