"""Worktree lifecycle — one worktree per agent, own branch, leased and doctored.

A *lease* is the durable record that a workspace exists and who owns it
(S1-6/13, E4). Leases cover BOTH isolation modes (red-review #5): clone-mode
workspaces get a lease with ``mirror=""``/``mode="clone"`` so push, teardown
and the doctor treat the fallback identically. Leases live as fsynced atomic
JSON files under ``<home>/leases/`` (a DB-backed store adapts behind the same
functions when the server lands — docs/CHANGELOG.md).

Doctor doctrine (red-review #4a–#4d):
- a grace window on ``created_ts`` means a just-provisioned workspace can never
  be reaped before its run registers as alive;
- each lease is processed in its own fault boundary — one failure never
  abandons the rest (``failed`` in the report);
- unreadable lease files are quarantined loudly, never fatal;
- a reality→lease orphan sweep finds worktrees that exist on disk with no
  lease (the add/crash window) and removes them once past the grace age.
"""

from __future__ import annotations

import json
import os
import shutil
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

from loom.workspace.git import GitError, run_git
from loom.workspace.mirrors import mirror_lock


@dataclass
class Lease:
    repo_url: str
    mirror: str  # "" in clone mode
    user_id: str
    run_id: str
    slug: str
    path: str
    branch: str
    mode: str = "worktree"  # worktree | clone
    state: str = "leased"  # leased | closed
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    created_ts: float = 0.0


def _leases_dir(home: Path) -> Path:
    d = home / "leases"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _write_lease(home: Path, lease: Lease) -> None:
    """Atomic + durable: unique tmp, fsync, rename — a crash never leaves a
    torn lease, and concurrent writers never share a tmp path (#4d)."""
    dest = _leases_dir(home) / f"{lease.id}.json"
    tmp = dest.with_suffix(f".{uuid.uuid4().hex[:6]}.tmp")
    with open(tmp, "w") as f:
        f.write(json.dumps(asdict(lease), indent=2))
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, dest)


_LEASE_FIELDS = {f.name for f in fields(Lease)}


def _scan_leases(home: Path) -> tuple[list[Lease], list[Path]]:
    """All parseable leases + the paths of unreadable ones (quarantine, #4d).
    Unknown keys are dropped so schema drift degrades, never detonates."""
    good: list[Lease] = []
    bad: list[Path] = []
    for f in sorted(_leases_dir(home).glob("*.json")):
        try:
            data = json.loads(f.read_text())
            good.append(Lease(**{k: v for k, v in data.items() if k in _LEASE_FIELDS}))
        except (json.JSONDecodeError, TypeError, OSError):
            bad.append(f)
    return good, bad


def load_leases(home: Path) -> list[Lease]:
    return _scan_leases(home)[0]


def worktree_path(home: Path, user_id: str, run_id: str, slug: str) -> Path:
    return home / "work" / user_id / run_id / slug


def add_worktree(
    mirror: Path,
    repo_url: str,
    *,
    home: Path,
    user_id: str,
    run_id: str,
    slug: str,
    base_ref: str = "refs/remotes/origin/main",
    now: Callable[[], float] | None = None,
    sleep: Callable[[float], None] | None = None,
    monotonic: Callable[[], float] | None = None,
) -> Lease:
    """Create the agent's worktree on its own branch, under the mirror lock
    (C5: add never races fetch). Branch name is deterministic: impl/<slug>-<run>."""
    now = now or time.time
    path = worktree_path(home, user_id, run_id, slug)
    if path.exists():
        raise FileExistsError(f"worktree path already exists: {path}")
    branch = f"impl/{slug}-{run_id}"
    path.parent.mkdir(parents=True, exist_ok=True)
    with mirror_lock(mirror, sleep=sleep, monotonic=monotonic):
        run_git(["-C", str(mirror), "worktree", "add", "-b", branch, str(path), base_ref])
    # In a linked worktree, .git is a gitfile; git reads info/exclude only from
    # the common dir (mirror/.git), not the per-worktree gitdir.
    _gitfile = path / ".git"
    _per_wt_gitdir = Path(_gitfile.read_text().strip().split(": ", 1)[1])
    _commondir_rel = (_per_wt_gitdir / "commondir").read_text().strip()
    _common_gitdir = (_per_wt_gitdir / _commondir_rel).resolve()
    _exclude = _common_gitdir / "info" / "exclude"
    _exclude.parent.mkdir(parents=True, exist_ok=True)
    with open(_exclude, "a") as _ef:
        _ef.write("loom_injected_env.json\n")
        _ef.write("loom_injected_credentials.env\n")
        _ef.write("loom_injected_material/\n")
    lease = Lease(
        repo_url=repo_url, mirror=str(mirror), user_id=user_id, run_id=run_id,
        slug=slug, path=str(path), branch=branch, mode="worktree", created_ts=now(),
    )
    _write_lease(home, lease)
    return lease


def remove_workspace(
    lease: Lease,
    *,
    home: Path,
    force: bool = False,
    sleep: Callable[[float], None] | None = None,
    monotonic: Callable[[], float] | None = None,
) -> None:
    """Release a leased workspace of either mode; close the lease."""
    if lease.mode == "worktree":
        mirror = Path(lease.mirror)
        with mirror_lock(mirror, sleep=sleep, monotonic=monotonic):
            args = ["-C", str(mirror), "worktree", "remove"]
            if force:
                args.append("--force")
            args.append(lease.path)
            run_git(args)
            run_git(["-C", str(mirror), "worktree", "prune"])
    else:  # clone: private .git, plain delete
        shutil.rmtree(lease.path, ignore_errors=force)
    lease.state = "closed"
    _write_lease(home, lease)


def reset_worktree_path(
    mirror: Path,
    path: Path,
    branch: str,
    *,
    sleep: Callable[[float], None] | None = None,
    monotonic: Callable[[], float] | None = None,
) -> None:
    """Clear a leftover worktree so ``add_worktree`` can recreate it at the SAME
    path (B44 heal). A dead incarnation of this run left the directory and its
    ``impl/<slug>-<run>`` branch behind; remove both under the mirror lock
    (shared-ref surgery, C5). Fault-tolerant: a dir git no longer recognizes as
    a worktree falls back to ``rmtree``; an absent branch is a caught no-op. If
    the path still exists after both attempts the leftover is unclearable —
    raise GitError so the caller classifies it ENVIRONMENT (§6.1), never work."""
    with mirror_lock(mirror, sleep=sleep, monotonic=monotonic):
        try:
            run_git(["-C", str(mirror), "worktree", "remove", "--force", str(path)])
        except GitError:  # not a live worktree (half-created / corrupt) — plain delete
            shutil.rmtree(path, ignore_errors=True)
        run_git(["-C", str(mirror), "worktree", "prune"])
        try:
            run_git(["-C", str(mirror), "branch", "-D", branch])
        except GitError:  # branch absent (bare-dir leftover) — nothing to delete
            pass
    if path.exists():
        raise GitError(["worktree", "remove", "--force", str(path)], 1,
                       f"leftover worktree path could not be cleared: {path}")


class PushConfigRefused(RuntimeError):
    """The lease's effective local git config contains agent-writable entries
    that can divert or intercept a credentialed push (url.*.insteadOf rewrites
    EXPLICIT command-line URLs too — empirically reproduced in s2 red-review;
    http.proxy/http.sslVerify enable MITM; core.sshCommand is command
    execution if a rewrite lands on ssh). Enumerate-and-refuse, never silently
    scrub (determinism doctrine)."""


#: Exact key screens for the pre-push census. git lowercases keys in
#: `config --list`, so these are exact-prefix / exact-string matches.
#: include./includeif. are screened as belt even though the census now reads
#: the include-EXPANDED view (s2 red-review round 3: `--local --list` shows
#: the pre-include file view while the push honors the post-include view, so
#: an agent could smuggle url.*.insteadOf through include.path — reproduced).
_HOSTILE_KEY_PREFIXES = ("url.", "http.", "include.", "includeif.")
_HOSTILE_KEY_EXACT = frozenset({"core.sshcommand"})


def _audit_push_config(repo_path: str) -> None:
    """Refuse a credentialed URL push when the EFFECTIVE config carries any
    diversion-capable key. No `--local`: run_git pins GIT_CONFIG_GLOBAL and
    GIT_CONFIG_SYSTEM to /dev/null, so a plain `config --list` is exactly the
    local scope (worktree → the shared repo config an agent could write) WITH
    includes expanded — the same view the push itself resolves."""
    proc = run_git(["-C", repo_path, "config", "--list"])
    hostile: list[str] = []
    for line in proc.stdout.splitlines():
        key = line.split("=", 1)[0].strip()
        if (key.startswith(_HOSTILE_KEY_PREFIXES) or key in _HOSTILE_KEY_EXACT
                or (key.startswith("remote.") and key.endswith(".pushurl"))):
            hostile.append(key)
    if hostile:
        raise PushConfigRefused(
            f"refusing credentialed push: local git config carries "
            f"diversion-capable keys {sorted(set(hostile))} — remove them or "
            f"re-provision the workspace")


def push_branch(
    lease: Lease,
    *,
    sleep: Callable[[float], None] | None = None,
    monotonic: Callable[[], float] | None = None,
    extra_env: dict[str, str] | None = None,
    push_url: str | None = None,
) -> None:
    """Push the lease's branch — explicit refspec, never a bare ``git push``.
    Worktree mode holds the mirror lock (shared-ref op); clone mode pushes its
    private repo directly (#5 parity). extra_env flows to the ONE git push
    subprocess (ship-seam credentials, GRAPH-SPEC §4); this function's internal
    flock stays the only lock on the path.

    push_url (ship seam, red-review s2 F1): when set, the push target is this
    EXPLICIT validated URL — never the symbolic ``origin``, which resolves
    through repo-local config an implementer agent can rewrite
    (remote.origin.pushurl / insteadOf diversion) — and configured credential
    helpers are neutralized for this one invocation (``-c credential.helper=``)
    so a planted helper cannot observe the credential git would hand it on a
    successful auth."""
    refspec = f"{lease.branch}:refs/heads/{lease.branch}"
    if push_url is not None:
        _audit_push_config(lease.path)
        # Belt on top of the census: helpers cleared, proxy disabled, TLS
        # verification forced — all `-c` (read after file config).
        args = ["-c", "credential.helper=", "-c", "http.proxy=",
                "-c", "http.sslVerify=true",
                "-C", lease.path, "push", push_url, refspec]
    else:
        args = ["-C", lease.path, "push", "origin", refspec]
    if lease.mode == "worktree":
        with mirror_lock(Path(lease.mirror), sleep=sleep, monotonic=monotonic):
            run_git(args, extra_env=extra_env)
    else:
        run_git(args, extra_env=extra_env)


def doctor(
    home: Path,
    *,
    is_run_alive: Callable[[str], bool],
    grace_sec: float = 300.0,
    now: Callable[[], float] | None = None,
    sleep: Callable[[float], None] | None = None,
    monotonic: Callable[[], float] | None = None,
) -> dict[str, list[str]]:
    """Reconcile leases vs reality, both directions (E4, #4a–#4d).

    Contract: ``is_run_alive`` must not raise — a raising liveness oracle
    aborts the sweep by design (continuing without liveness answers is how
    live worktrees get mass-reaped).

    lease→reality: every *leased* lease whose run is dead AND older than the
    grace window is force-removed and closed. Never touches a live run, never
    reaps inside the grace window, and one failure never stops the sweep.

    reality→lease: worktree dirs under ``work/`` with no leased lease (the
    add/lease crash window) are removed once older than the grace age.
    """
    now_fn = now or time.time
    report: dict[str, list[str]] = {
        "pruned": [], "kept": [], "failed": [], "quarantined": [], "orphans_removed": [],
    }
    leases, bad_files = _scan_leases(home)
    report["quarantined"] = [f.name for f in bad_files]

    for lease in leases:
        if lease.state != "leased":
            continue
        try:
            if is_run_alive(lease.run_id):
                report["kept"].append(lease.id)
                continue
            if now_fn() - lease.created_ts < grace_sec:  # 4a: just-provisioned
                report["kept"].append(lease.id)
                continue
            if Path(lease.path).exists():
                remove_workspace(lease, home=home, force=True, sleep=sleep, monotonic=monotonic)
            else:  # dir already gone — prune bookkeeping + close
                if lease.mode == "worktree":
                    with mirror_lock(Path(lease.mirror), sleep=sleep, monotonic=monotonic):
                        run_git(["-C", lease.mirror, "worktree", "prune"])
                lease.state = "closed"
                _write_lease(home, lease)
            report["pruned"].append(lease.id)
        except (GitError, OSError) as e:  # 4c: fault boundary per lease
            report["failed"].append(f"{lease.id}: {e}")

    # reality→lease orphan sweep (4b). Review finding A: liveness gates this
    # direction too — the run id is the path's second component
    # (work/<user>/<run>/<slug>), and a LIVE run's worktree is never touched,
    # even when its lease file is torn/unreadable. mtime is a grace heuristic
    # only, never a liveness proxy.
    leased_paths = {lease.path for lease in leases if lease.state == "leased"}
    work = home / "work"
    if work.exists():
        for wt_dir in (p for p in work.glob("*/*/*") if p.is_dir()):
            if str(wt_dir) in leased_paths:
                continue
            if is_run_alive(wt_dir.parent.name):  # finding A: live run → hands off
                continue
            try:
                if now_fn() - wt_dir.stat().st_mtime < grace_sec:
                    continue
                try:
                    # finding B: --git-common-dir may be relative to wt_dir —
                    # ask for absolute so the lock/removal never resolves
                    # against the orchestrator's CWD
                    common = run_git(
                        ["-C", str(wt_dir), "rev-parse", "--path-format=absolute", "--git-common-dir"]
                    ).stdout.strip()
                    with mirror_lock(Path(common), sleep=sleep, monotonic=monotonic):
                        run_git(["-C", common, "worktree", "remove", "--force", str(wt_dir)])
                        run_git(["-C", common, "worktree", "prune"])
                except GitError:  # not a live worktree (clone remnant / corrupt) — plain delete
                    shutil.rmtree(wt_dir, ignore_errors=True)
                report["orphans_removed"].append(str(wt_dir))
            except OSError as e:
                report["failed"].append(f"orphan {wt_dir}: {e}")
    return report
