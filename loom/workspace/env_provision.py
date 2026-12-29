"""Workspace locked-env provisioning — workspace-locked-env-provision (always on).

Installs a Python target repo's LOCKED env into ``<ws>/.venv``, the exact path
loom's lint (``graph._discover_lint_cmd`` ``.venv/bin/ruff``), full gate
(``graph._discover_full_gate_cmds`` ``.venv/bin/pytest``) and import smoke
(``import_smoke._interpreter`` ``.venv/bin/python``) already resolve. The env dir
is excluded by construction before install; an install failure is ENVIRONMENT
class, never work (SIMULATION E14).
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from pathlib import Path

from loom.config import config
from loom.core import events
from loom.workspace.git import GitError, run_git

ENV_DIR = ".venv"
ENV_EXCLUDE_LINE = f"{ENV_DIR}/"
LOCK_MARKERS = ("pyproject.toml", "uv.lock")
INSTALL_CMD = ("uv", "sync", "--frozen")
INSTALL_TIMEOUT_SEC = 900
OUTPUT_TAIL_CHARS = 4000

REASON_NO_LOCKED_ENV = "no_locked_env"
REASON_EXCLUDE_UNWRITABLE = "exclude_unwritable"
REASON_INSTALLER_ABSENT = "installer_absent"
REASON_INSTALL_TIMEOUT = "install_timeout"
REASON_INSTALL_NONZERO = "install_nonzero_exit"
REASON_ENV_ABSENT_AFTER_INSTALL = "env_absent_after_install"

ENV_CONFIG_FILE = "pyvenv.cfg"


def env_present(env_path: Path, *, sandboxed: bool | None = None) -> bool:
    """Host-side presence of an installed env at ``env_path``. A host-built env's
    ``bin/python`` resolves, so ``is_file()`` decides exactly as before. AGENT_SANDBOX on
    (``sandboxed`` None -> config().agent_sandbox) also accepts a container-built env: its
    ``bin/python`` is a link to a container-only path that dangles on the host, so presence
    is the link itself (lstat, never followed) plus the env config file. Recognition only."""
    python = env_path / "bin" / "python"
    if python.is_file():
        return True
    if sandboxed is None:
        sandboxed = config().agent_sandbox
    return sandboxed and python.is_symlink() and (env_path / ENV_CONFIG_FILE).is_file()


def missing_lock_markers(ws_path: str) -> list[str]:
    """Lock markers absent from the workspace; empty == declares a locked Python env."""
    return [m for m in LOCK_MARKERS if not (Path(ws_path) / m).is_file()]


def _default_install_locked_env(ws_path: str, *, run=subprocess.run) -> tuple[int, str]:
    """Run ``uv sync --frozen`` for the workspace. FileNotFoundError and
    subprocess.TimeoutExpired propagate to the caller, which types them."""
    proc = run(
        [*INSTALL_CMD, "--project", ws_path],
        cwd=ws_path,
        check=False,
        capture_output=True,
        text=True,
        timeout=INSTALL_TIMEOUT_SEC,
    )
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def exclude_env_dir(ws_path: str) -> Path:
    """Append ENV_EXCLUDE_LINE once to the exclude file git resolves for the
    workspace (the common dir for linked worktrees, .git/info/exclude for clones)."""
    raw = run_git(["-C", ws_path, "rev-parse", "--git-path", "info/exclude"]).stdout.strip()
    p = Path(raw)
    if not p.is_absolute():
        p = Path(ws_path) / p
    p.parent.mkdir(parents=True, exist_ok=True)
    existing = p.read_text().splitlines() if p.is_file() else []
    if ENV_EXCLUDE_LINE not in existing:
        current = p.read_text() if p.is_file() else ""
        prefix = "\n" if current and not current.endswith("\n") else ""
        with p.open("a") as fh:
            fh.write(prefix + ENV_EXCLUDE_LINE + "\n")
    return p


def provision_locked_env(
    ws_path: str,
    *,
    install: Callable[[str], tuple[int, str]],
    ledger,
    run_id: str,
    plan_slug: str | None,
) -> str | None:
    """Install the workspace's locked env; returns the env path or None.

    Never raises for install/exclude failures: each is a typed
    environment-class event and the checks keep their fail-soft skip."""
    def _emit(kind: str, detail: dict) -> None:
        if ledger is not None:
            ledger.append(kind=kind, run_id=run_id, plan_slug=plan_slug, detail=detail)

    def _fail(reason: str, **extra) -> None:
        detail = {"reason": reason, "failure_class": "environment", "workspace": ws_path, **extra}
        _emit(events.event_workspace_env_provision_failed, detail)
        if ledger is not None:
            ledger.record_failure(
                failure_class="environment", run_id=run_id, plan_slug=plan_slug,
                detail={"error": reason, **extra},
                classifying_rule="workspace-env-provision")

    missing = missing_lock_markers(ws_path)
    if missing:
        _emit(events.event_workspace_env_provision_skipped,
              {"reason": REASON_NO_LOCKED_ENV, "missing": missing, "workspace": ws_path})
        return None

    try:
        exclude_env_dir(ws_path)
    except (GitError, OSError) as exc:
        # never install a diff-visible env
        return _fail(REASON_EXCLUDE_UNWRITABLE, error_tail=str(exc)[-OUTPUT_TAIL_CHARS:])

    try:
        code, output = install(ws_path)
    except FileNotFoundError as exc:
        return _fail(REASON_INSTALLER_ABSENT, installer=INSTALL_CMD[0],
                     error_tail=str(exc)[-OUTPUT_TAIL_CHARS:])
    except subprocess.TimeoutExpired:
        return _fail(REASON_INSTALL_TIMEOUT, timeout_sec=INSTALL_TIMEOUT_SEC)

    if code != 0:
        return _fail(REASON_INSTALL_NONZERO, exit_code=code,
                     output_tail=output[-OUTPUT_TAIL_CHARS:])

    env_path = Path(ws_path) / ENV_DIR
    if not env_present(env_path):
        return _fail(REASON_ENV_ABSENT_AFTER_INSTALL, env_path=str(env_path))

    _emit(events.event_workspace_env_provisioned,
          {"env_path": str(env_path), "installer": " ".join(INSTALL_CMD),
           "exclude_line": ENV_EXCLUDE_LINE})
    return str(env_path)
