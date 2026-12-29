"""B28: plan-end import-smoke gate — a GraphDeps injectable seam.

After the implementer runs and before head_sha capture in ``wave_execute``,
subprocess-import every diff-touched ``*.py`` module with the WORKSPACE's own
interpreter. A broken import is a WORK-class failure (``graph_main`` records
``failure_class='work'`` for any unhandled exception) carrying the verbatim tail
of the subprocess traceback — never shipped, never blamed on the environment.
Behind a seam like ``head_sha``/``run_lint`` so no bare subprocess is reachable
from a graph node and tests inject a fake.

The workspace interpreter is its ``.venv/bin/python`` — and ONLY that. With no
workspace venv the gate SKIPS (fail-soft, like the undeclared-linter skip):
falling back to ambient ``python3`` would resolve through the orchestrator's
PATH and judge imports against OUR site-packages, not the target repo's
(red-review F-B28-2 — the fallback was the norm, not the edge, because loom
worktrees provision no venv).

Touched files are the union of ``git diff`` against the pre-agent baseline AND
untracked files from ``git status --porcelain``: the agent never commits and
the orchestrator commits AFTER this gate, so every file the agent CREATED is
untracked at smoke time and invisible to diff alone (red-review F-B28-1 — the
flagship broken-new-module case shipped unsmoked).
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from loom.workspace.env_provision import ENV_DIR, env_present

# Lines of the failing import's stderr traceback carried into the failure message.
TRACEBACK_TAIL_LINES = 25


class ImportSmokeError(RuntimeError):
    """A diff-touched module failed to import under the workspace interpreter.
    Its message carries the verbatim tail of the subprocess traceback; raised as
    a plain exception so the existing failure machinery classes it WORK."""


def _interpreter(ws_path: str, *, sandboxed: bool = False) -> str | None:
    """The workspace's OWN interpreter, ``.venv/bin/python``, when
    ``env_provision.env_present`` recognises the workspace env, else ``None`` (the caller
    skips). ``sandboxed`` True means the import runs in the check container, so a
    container-built env (a ``bin/python`` link that dangles on the host, plus pyvenv.cfg)
    also counts. False means exactly ``is_file()``, as before. Ambient ``python3`` is never
    used: through PATH it IS the orchestrator's environment (F-B28-2)."""
    env = Path(ws_path) / ENV_DIR
    return str(env / "bin" / "python") if env_present(env, sandboxed=sandboxed) else None


def _module_name(rel_path: str) -> str | None:
    """Map a repo-relative path to an importable dotted module, or None to skip.
    Non-``*.py`` → None; ``pkg/__init__.py`` → ``pkg``; ``pkg/mod.py`` →
    ``pkg.mod``; ``mod.py`` → ``mod``. A bare ``__init__.py`` (no package dir) or
    any path segment that is not a valid identifier (e.g. ``my-script.py``, not
    importable) → None."""
    if not rel_path.endswith(".py"):
        return None
    parts = list(Path(rel_path).parts)
    if parts[-1] == "__init__.py":
        parts = parts[:-1]
    else:
        parts[-1] = parts[-1][: -len(".py")]
    if not parts or not all(p.isidentifier() for p in parts):
        return None
    return ".".join(parts)


def _default_import_smoke(ws_path: str, base_sha: str, *, run=subprocess.run,
                          env: dict[str, str] | None = None, import_run=None) -> None:
    """List touched ``*.py`` files — ``git diff`` against the pre-agent baseline
    (deletions excluded via ``--diff-filter=ACMR``) UNIONED with untracked files
    from ``git status --porcelain --untracked-files=all`` (F-B28-1: created
    files are untracked at smoke time) — map each to a module, and import it in
    a fresh subprocess under the workspace venv interpreter. No workspace venv →
    skip (F-B28-2: never ambient python3). The first failing import raises
    :class:`ImportSmokeError` with the traceback tail. Every subprocess goes
    through the injected ``run`` so tests fake ONE seam (no real git, no real
    interpreter). Not a git workspace (no ``.git``) or an unreadable diff →
    no-op, fail-soft like the undeclared-linter skip — crucially this never
    raises GitError on a non-git fixture dir. ``env`` (check-commands-withheld-env)
    - when not None it is passed as ``env=`` to the per-module import subprocess
    ONLY (the work-repo code); the git diff/status calls never get it. None ==
    byte-identical run() calls. ``import_run`` (sandboxed-env-install-and-import-check)
    - when not None it replaces ``run`` for the per-module import subprocess ONLY; the
    git diff/status reads keep ``run``. None == byte-identical."""
    if not (Path(ws_path) / ".git").exists():
        return
    diff = run(
        ["git", "-C", ws_path, "diff", "--name-only", "--diff-filter=ACMR", base_sha],
        capture_output=True, text=True,
    )
    if diff.returncode != 0:
        return
    files = [line.strip() for line in diff.stdout.splitlines() if line.strip()]
    status = run(
        ["git", "-C", ws_path, "status", "--porcelain", "--untracked-files=all"],
        capture_output=True, text=True,
    )
    if status.returncode == 0:
        # Captured shape: '?? loose.py' — exactly two chars + space + path.
        files += [line[3:] for line in status.stdout.splitlines()
                  if line.startswith("?? ") and line[3:] not in files]
    modules = [m for m in (_module_name(f) for f in files) if m]
    if not modules:
        return
    python = _interpreter(ws_path, sandboxed=import_run is not None)
    if python is None:
        return  # no workspace venv: any other interpreter would be ours, not theirs
    env_kw = {} if env is None else {"env": env}
    for module in modules:
        proc = (import_run or run)(
            [python, "-c", f"import {module}"],
            cwd=ws_path, capture_output=True, text=True, **env_kw,
        )
        if proc.returncode != 0:
            tail = "\n".join(proc.stderr.strip().splitlines()[-TRACEBACK_TAIL_LINES:])
            raise ImportSmokeError(
                f"import smoke failed for {module!r} under {python}:\n{tail}")
