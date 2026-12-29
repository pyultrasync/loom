"""The ONE git seam — every git invocation in the workspace layer goes through
``run_git``. Nothing else in loom shells out to git (one seam per
external system). Success is exit-code + typed error, never output grepping.

Config hygiene (red-review finding #6): the host's system AND global gitconfig
are fully pinned out — a user's ``commit.gpgsign``, ``push.default``,
``core.hooksPath`` or ``includeIf`` must never alter orchestrator-issued git.
Hook execution is disabled per-invocation as defense in depth.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

# Prepended to every invocation — per-command config beats everything else.
# SCOPE (red-review residual): this seam covers ORCHESTRATOR-issued git only.
# Agent subprocesses run their own git; their env/config pinning is the
# runner's contract (Phase E1/W6) plus the repo-level safety config that
# mirrors.apply_safety_config() writes (which agent git DOES honor).
_HYGIENE = [
    "-c", "core.hooksPath=/dev/null",
    "-c", "commit.gpgsign=false",
    "-c", "tag.gpgsign=false",
]


#: loom's commit identity — the ONE definition. graph.py's own commit/rebase `-c` pins and
#: isolation.apply_commit_identity (workspace repo config, binds agent-issued git) both read it.
LOOM_COMMIT_NAME = "loom"
LOOM_COMMIT_EMAIL = "loom@local"


class GitError(RuntimeError):
    """A git command failed. Carries argv, exit code, and stderr — always loud."""

    def __init__(self, argv: list[str], returncode: int, stderr: str):
        self.argv = argv
        self.returncode = returncode
        self.stderr = stderr
        super().__init__(f"git {' '.join(argv)} → exit {returncode}: {stderr.strip()[:500]}")


def run_git(
    args: list[str],
    *,
    cwd: Path | None = None,
    timeout: int = 600,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run git with a fully pinned config environment. Raises GitError on nonzero.

    extra_env (GRAPH-SPEC §4): merged into THIS subprocess's env only — the ship
    seam passes GIT_ASKPASS + its token variable here so credentials never touch
    os.environ (no cross-tenant bleed), argv, or any agent env."""
    argv = ["git", *_HYGIENE, *args]
    env = _git_env()
    if extra_env:
        overlap = set(extra_env) & _PINNED_ENV_KEYS
        if overlap:
            raise ValueError(
                f"extra_env may not override pinned git hygiene keys: {sorted(overlap)}")
        env.update(extra_env)
    proc = subprocess.run(
        argv,
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
        check=False,  # deliberate: returncode → typed GitError below
    )
    if proc.returncode != 0:
        raise GitError(args, proc.returncode, proc.stderr)
    return proc


#: Keys _git_env pins for hygiene — extra_env may never override these (the
#: seam's "fully pinned config environment" contract stays true by construction).
_PINNED_ENV_KEYS = frozenset({
    "GIT_TERMINAL_PROMPT", "GIT_CONFIG_NOSYSTEM", "GIT_CONFIG_GLOBAL",
    "GIT_CONFIG_SYSTEM", "GIT_TEMPLATE_DIR",
})


def _git_env() -> dict[str, str]:
    env = dict(os.environ)
    env.update(
        GIT_TERMINAL_PROMPT="0",      # never hang on credential prompts
        GIT_CONFIG_NOSYSTEM="1",      # /etc/gitconfig cannot alter behavior
        GIT_CONFIG_GLOBAL="/dev/null",  # ~/.gitconfig cannot alter behavior (#6)
        GIT_CONFIG_SYSTEM="/dev/null",
        GIT_TEMPLATE_DIR="",          # no template-injected hooks
    )
    return env
