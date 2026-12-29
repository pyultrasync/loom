"""Isolation dispatch — ``ISOLATION=worktree`` (default) | ``clone`` (fallback).

Both modes yield the same shape AND the same lifecycle records (red-review #5):
a checked-out directory on its own deterministic branch, plus a lease — so
push, teardown, and the doctor treat the V2-style clone fallback identically.
One env flip, zero divergence above this seam.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from loom.workspace import worktrees
from loom.workspace.git import LOOM_COMMIT_EMAIL, LOOM_COMMIT_NAME, run_git
from loom.workspace.mirrors import apply_safety_config, ensure_mirror
from loom.workspace.worktrees import Lease, _write_lease


@dataclass
class Workspace:
    """What the runner hands an agent: a directory + branch, mode-agnostic."""

    path: Path
    branch: str
    mode: str  # worktree | clone
    lease_id: str


#: Python bytecode hidden from the untracked census (workspace-hides-python-bytecode).
#: Exact patterns only: an untracked .env or source file stays visible and refused.
BYTECODE_EXCLUDE_LINES = ("__pycache__/", "*.pyc", "*.pyo")


def exclude_bytecode(ws_path: Path) -> Path:
    """Append each BYTECODE_EXCLUDE_LINES entry once to the exclude file git
    resolves for the workspace (the shared common dir for a linked worktree,
    .git/info/exclude for a clone): the same info/exclude mechanism that hides
    loom's injected files, so every `git status`-based census and `git add -A`
    ignore test-run bytecode. GitError/OSError propagate: _provision_ws types
    them ProvisioningStageError (environment), never a silent skip."""
    raw = run_git(["-C", str(ws_path), "rev-parse", "--git-path", "info/exclude"]).stdout.strip()
    p = Path(raw)
    if not p.is_absolute():
        p = Path(ws_path) / p
    p.parent.mkdir(parents=True, exist_ok=True)
    current = p.read_text() if p.is_file() else ""
    existing = current.splitlines()
    missing = [ln for ln in BYTECODE_EXCLUDE_LINES if ln not in existing]
    if missing:
        prefix = "\n" if current and not current.endswith("\n") else ""
        with p.open("a") as fh:
            fh.write(prefix + "".join(f"{ln}\n" for ln in missing))
    return p


def apply_commit_identity(ws_path: Path) -> None:
    """Write loom's commit identity into the workspace's repo-level git config so
    AGENT-issued git (which reads the host HOME's ~/.gitconfig, i.e. the owner) authors
    and commits as loom; repo config beats global. Linked worktree: lands in the shared
    config of the loom-owned per-user bare mirror (never a human checkout; every sibling
    worktree is a loom workspace with the same identity). Clone: its private .git/config.
    GitError propagates: _provision_ws types it ProvisioningStageError (environment)."""
    run_git(["-C", str(ws_path), "config", "user.name", LOOM_COMMIT_NAME])
    run_git(["-C", str(ws_path), "config", "user.email", LOOM_COMMIT_EMAIL])


def provision(
    repo_url: str,
    *,
    home: Path,
    user_id: str,
    run_id: str,
    slug: str,
    isolation: str = "worktree",
    base_branch: str = "main",
    auth_env: dict[str, str] | None = None,
    now: Callable[[], float] | None = None,
    sleep: Callable[[float], None] | None = None,
    monotonic: Callable[[], float] | None = None,
) -> Workspace:
    """Provision an isolated working directory for one agent.

    Accepted mode divergence (documented, red-review #5): worktree mode
    branches from ``refs/remotes/origin/<base>`` as of the mirror's last
    fetch; clone mode fetches origin's live tip at provision time. Same-run
    agents should therefore use ONE mode (the runner enforces this)."""
    if isolation == "worktree":
        mirror = ensure_mirror(repo_url, user_id, home, auth_env=auth_env,
                               sleep=sleep, monotonic=monotonic)
        path = worktrees.worktree_path(home, user_id, run_id, slug)
        if path.exists():
            # B44 resume-idempotency: provision is replaying over a leftover
            # from this run's OWN dead incarnation. Reuse when a leased lease
            # still claims this exact path for the same run_id+slug; otherwise
            # heal — remove the leftover worktree + branch and recreate.
            # 'worktree path already exists' is thereby never terminal.
            match = next(
                (ls for ls in worktrees.load_leases(home)
                 if ls.state == "leased" and ls.path == str(path)
                 and ls.user_id == user_id and ls.run_id == run_id
                 and ls.slug == slug),
                None,
            )
            if match is not None:
                exclude_bytecode(Path(match.path))
                apply_commit_identity(Path(match.path))
                return Workspace(path=Path(match.path), branch=match.branch,
                                 mode=match.mode, lease_id=match.id)
            worktrees.reset_worktree_path(
                mirror, path, f"impl/{slug}-{run_id}",
                sleep=sleep, monotonic=monotonic)
        lease = worktrees.add_worktree(
            mirror, repo_url, home=home, user_id=user_id, run_id=run_id, slug=slug,
            base_ref=f"refs/remotes/origin/{base_branch}",
            now=now, sleep=sleep, monotonic=monotonic,
        )
        exclude_bytecode(Path(lease.path))
        apply_commit_identity(Path(lease.path))
        return Workspace(path=Path(lease.path), branch=lease.branch, mode="worktree", lease_id=lease.id)
    if isolation == "clone":
        now_fn = now or time.time
        path = worktrees.worktree_path(home, user_id, run_id, slug)
        if path.exists():
            raise FileExistsError(f"clone path already exists: {path}")
        path.parent.mkdir(parents=True, exist_ok=True)
        branch = f"impl/{slug}-{run_id}"
        run_git(["clone", "--branch", base_branch, repo_url, str(path)],
                extra_env=auth_env)
        run_git(["-C", str(path), "switch", "-c", branch])
        # finding C: repo-level safety pins reach AGENT-issued git too — a
        # bare `git push` in a clone must die, same as in a worktree
        apply_safety_config(path)
        exclude_bytecode(path)
        apply_commit_identity(path)
        lease = Lease(
            repo_url=repo_url, mirror="", user_id=user_id, run_id=run_id, slug=slug,
            path=str(path), branch=branch, mode="clone", created_ts=now_fn(),
        )
        _write_lease(home, lease)
        return Workspace(path=path, branch=branch, mode="clone", lease_id=lease.id)
    raise ValueError(f"unknown ISOLATION mode: {isolation!r} (worktree | clone)")


def teardown(
    ws: Workspace,
    *,
    home: Path,
    force: bool = False,
    sleep: Callable[[float], None] | None = None,
    monotonic: Callable[[], float] | None = None,
) -> None:
    """Release a workspace of either mode via its lease."""
    for lease in worktrees.load_leases(home):
        if lease.id == ws.lease_id:
            worktrees.remove_workspace(lease, home=home, force=force, sleep=sleep, monotonic=monotonic)
            return
    raise LookupError(f"no lease found for workspace {ws.lease_id}")
