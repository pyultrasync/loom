"""Per-user bare mirrors — the object store one user's worktrees hang off.

Tenancy (red-review #6 + DESIGN principle 2): mirrors are keyed by USER as well
as repo. Users never share a git object store, a refs namespace, or a hooks
dir — the cross-tenant visibility/RCE channel does not exist structurally.
"Shared-mirror" sharing is between one user's parallel agents only.

Concurrency doctrine (DESIGN.md §4, enforced here):
- Every orchestrator-issued shared-ref op (create, fetch, worktree add/remove,
  push, maintenance) runs under the per-mirror flock. Acquisition has an
  injectable timeout/sleep/monotonic seam and FAILS LOUD on expiry (R3).
  The lock deadline exceeds run_git's own timeout (#1c) so a slow network op
  can never starve waiters into spurious timeouts.
- Mirrors are ``git init --bare`` + explicit origin refspec, deliberately NOT
  ``clone --mirror`` (mirror-mode makes a bare ``git push`` push ALL refs).
  ``push.default=nothing`` is pinned in the mirror config as belt-and-braces.
- Safety config is re-asserted UNCONDITIONALLY on every ensure (#2b): a crash
  between init and config can never leave a mirror permanently unguarded.
- ``gc.auto=0`` + ``maintenance.auto=false`` + ``maintenance.strategy=none``;
  repacking happens only via the explicit, lock-held ``maintenance()`` (C3 —
  note: in-flight worktree commits are lock-free by design; C3's residual
  safety during explicit maintenance rests on git's own pruneExpire grace).
"""

from __future__ import annotations

import fcntl
import logging
import re
import time
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path

from loom.workspace.git import run_git

_log = logging.getLogger("loom.workspace.mirrors")

_FETCH_REFSPEC = "+refs/heads/*:refs/remotes/origin/*"

# Re-asserted on EVERY ensure_mirror call — self-healing, not create-time-only.
_SAFETY_CONFIG = [
    ("gc.auto", "0"),
    ("maintenance.auto", "false"),
    ("maintenance.strategy", "none"),
    ("push.default", "nothing"),
]


def apply_safety_config(repo: Path) -> None:
    """Write the repo-level safety pins. Repo config beats the user's global
    config even for AGENT-issued git (red-review finding C) — so this must be
    applied to every workspace repo loom creates, clones included."""
    for key, value in _SAFETY_CONFIG:
        run_git(["-C", str(repo), "config", key, value])


class MirrorLockTimeout(TimeoutError):
    """Could not acquire the mirror flock within the deadline (R3). Fatal."""


def mirror_path(repo_url: str, user_id: str, home: Path) -> Path:
    """Deterministic per-user mirror location:
    mirrors/<user>/<host>/<owner>/<repo>.git.

    Accepts exactly three documented shapes — ssh (git@host:owner/repo.git),
    https (https://host/owner/repo), and absolute local paths (hermetic tests +
    on-host remotes) under <user>/local/. Pure string arithmetic; anything else
    fails loud."""
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", user_id):
        raise ValueError(f"unsafe user id for mirror path: {user_id!r}")
    base = home / "mirrors" / user_id
    if repo_url.startswith("/"):
        p = repo_url.rstrip("/").removesuffix(".git")
        return base / "local" / (p.lstrip("/") + ".git")
    m = re.match(r"^git@([^:]+):(.+?)(?:\.git)?$", repo_url)
    if not m:
        m = re.match(r"^https?://([^/]+)/(.+?)(?:\.git)?/?$", repo_url)
    if not m:
        raise ValueError(f"unrecognized repo url shape: {repo_url!r}")
    host, path = m.group(1), m.group(2)
    return base / host / f"{path}.git"


@contextmanager
def mirror_lock(
    mirror: Path,
    *,
    timeout_sec: float = 900.0,  # > run_git's 600s: a slow fetch can't starve waiters (#1c)
    poll_sec: float = 0.2,
    sleep: Callable[[float], None] | None = None,
    monotonic: Callable[[], float] | None = None,
):
    """Exclusive per-mirror flock (per open-file-description: correct across
    both threads and processes). Injectable waits — tests satisfy them instantly.

    Contract (SIMULATION R3): on deadline expiry this raises MirrorLockTimeout
    and NEVER proceeds lock-less. The lock itself does not retry — CALLERS own
    any retry policy, with their own backoff seams."""
    sleep = sleep or time.sleep
    monotonic = monotonic or time.monotonic
    lock_file = mirror.parent / (mirror.name + ".lock")
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_file, "w") as fd:
        deadline = monotonic() + timeout_sec
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if monotonic() >= deadline:
                    raise MirrorLockTimeout(
                        f"mirror lock not acquired within {timeout_sec}s: {lock_file}"
                    ) from None
                sleep(poll_sec)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)


def ensure_mirror(
    repo_url: str,
    user_id: str,
    home: Path,
    *,
    fetch_on_create: bool = True,
    auth_env: dict[str, str] | None = None,
    sleep: Callable[[float], None] | None = None,
    monotonic: Callable[[], float] | None = None,
) -> Path:
    """Create the user's bare mirror if absent (E3); idempotent AND self-healing:
    origin URL + all safety config are re-asserted on every call (#2b), so a
    crash mid-creation can never leave a permanently unguarded mirror."""
    mirror = mirror_path(repo_url, user_id, home)
    with mirror_lock(mirror, sleep=sleep, monotonic=monotonic):
        created = not (mirror / "HEAD").exists()
        if created:
            mirror.mkdir(parents=True, exist_ok=True)
            run_git(["init", "--bare", "--initial-branch=main", str(mirror)])
        # unconditional re-assertion — the self-healing half of idempotence
        run_git(["-C", str(mirror), "config", "remote.origin.url", repo_url])
        run_git(["-C", str(mirror), "config", "remote.origin.fetch", _FETCH_REFSPEC])
        apply_safety_config(mirror)
        # heal refs too, not just config: a crash between init and first fetch
        # must not leave origin/* unresolvable forever (review 2b residual)
        # Fetch on EVERY ensure, not just create/heal: a worktree must fork
        # from origin's live tip, not the mirror's last-fetch snapshot. Soak
        # run 30f9504 forked at a stale base and its integrate push was
        # rejected non-ff — freshness parity with clone mode (§4).
        if fetch_on_create:
            _fetch_locked(mirror, auth_env=auth_env)
    return mirror


def fetch(
    mirror: Path,
    *,
    auth_env: dict[str, str] | None = None,
    sleep: Callable[[float], None] | None = None,
    monotonic: Callable[[], float] | None = None,
) -> None:
    """Fetch origin under the mirror lock."""
    with mirror_lock(mirror, sleep=sleep, monotonic=monotonic):
        _fetch_locked(mirror, auth_env=auth_env)


def _fetch_locked(mirror: Path, auth_env: dict[str, str] | None = None) -> None:
    # auth_env: the ship seam's askpass env for PRIVATE https origins — the
    # READ path needs the same credential the push path has (battle-test run
    # 829b1548: a private repo could not even provision; 'could not read
    # Username' at first fetch). None -> anonymous (public/local origins).
    run_git(["-C", str(mirror), "fetch", "--prune", "origin"], extra_env=auth_env)


def maintenance(
    mirror: Path,
    *,
    sleep: Callable[[float], None] | None = None,
    monotonic: Callable[[], float] | None = None,
) -> None:
    """Explicit repack/gc — the ONLY sanctioned gc path, always lock-held (C3)."""
    with mirror_lock(mirror, sleep=sleep, monotonic=monotonic):
        run_git(["-C", str(mirror), "gc", "--quiet"])


def sweep_stale_mirror_locks(home: Path) -> list[Path]:
    """B60 boot/GC sweep of STALE mirror flock files.

    A mirror lock is ``<mirror>.git.lock`` beside the bare mirror ``<mirror>.git``
    (mirror_lock writes it as ``mirror.name + ".lock"``). The file records NO
    owner pid — it is an OFD flock, so a crashed holder's lock is released by the
    OS and *acquiring the flock non-blocking IS the live-process check*: success
    ⇒ no live holder ⇒ stale ⇒ remove; ``BlockingIOError`` ⇒ a live process holds
    it ⇒ keep. Removal happens only while WE hold the exclusive flock, so no live
    holder can exist at the delete instant — age is never the criterion.

    Scoped to the mirror-store lock layout ONLY: candidates are ``*.git.lock``
    files under ``home/"mirrors"`` whose sibling ``<name>.git`` is an existing
    directory; git-internal ``*.lock`` files and anything outside the store are
    never touched. One failure never aborts the sweep (doctor fault boundary).
    Returns the swept paths."""
    swept: list[Path] = []
    root = home / "mirrors"
    if not root.is_dir():
        return swept
    for lock_file in sorted(root.rglob("*.git.lock")):
        mirror = lock_file.parent / lock_file.name[: -len(".lock")]
        if not mirror.is_dir():
            continue  # not a mirror lock (git-internal / orphan) — leave it
        try:
            with open(lock_file, "a") as fd:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue  # live holder — never sweep
                lock_file.unlink()  # deleted under the held flock: no live holder
            swept.append(lock_file)
        except OSError:
            _log.exception("mirror lock sweep: could not sweep %s", lock_file)
    return swept
