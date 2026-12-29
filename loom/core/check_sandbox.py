"""gate-check-sandbox-runner (DARK, AGENT_SANDBOX): the ONE shared route the gates use for
target-repo check commands.

With the mode off, the call passes through byte-identical and emits no event. With the mode
on, it runs a token-free per-call container (agent_sandbox.build_check_command), kills the
container by name on timeout through the same run seam (transports._kill_sandbox), and emits
exactly one typed sandboxed_check_ran.
"""
from __future__ import annotations

import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from loom.config import Config
from loom.config import config as _config
from loom.core import events
from loom.core.agent_sandbox import build_check_command
from loom.core.transports import _default_reply_emit, _kill_sandbox, build_withheld_env


def run_check(argv: list[str], checkout: Path | str, *, label: str,
              cfg: Config | None = None,
              run: Callable[..., subprocess.CompletedProcess[str]] | None = None,
              emit: Callable[[str, dict[str, Any]], None] | None = None,
              monotonic: Callable[[], float] | None = None,
              **kwargs: Any) -> subprocess.CompletedProcess[str]:
    """Run one target-repo check ``argv``. On the mode-on path env=None becomes
    build_withheld_env(), so the runtime client never inherits the server env; the check
    outcome is set by exact ``returncode == 0``; output is never parsed."""
    cfg = cfg or _config()
    run = run or subprocess.run
    if not cfg.agent_sandbox:
        return run(argv, **kwargs)
    monotonic = monotonic or time.monotonic
    emit = emit or _default_reply_emit(cfg)
    env = kwargs.pop("env", None)
    sc = build_check_command(argv, checkout, cfg,
                             base_env=build_withheld_env() if env is None else env)
    detail: dict[str, Any] = {"label": label, "container": sc.name,
                              "runtime": cfg.agent_sandbox_runtime,
                              "image": cfg.agent_sandbox_image}
    start = monotonic()
    try:
        proc = run(sc.argv, env=sc.env, **kwargs)
    except subprocess.TimeoutExpired:
        _kill_sandbox(sc, cfg, run, emit)
        emit(events.event_sandboxed_check_ran, {**detail, "outcome": "timed_out",
             "elapsed_sec": round(monotonic() - start, 3)})
        raise
    except (subprocess.SubprocessError, OSError) as exc:
        emit(events.event_sandboxed_check_ran, {**detail, "outcome": "error",
             "elapsed_sec": round(monotonic() - start, 3),
             "error": f"{type(exc).__name__}: {exc}"[:300]})
        raise
    emit(events.event_sandboxed_check_ran, {
        **detail, "outcome": "passed" if proc.returncode == 0 else "failed",
        "elapsed_sec": round(monotonic() - start, 3), "returncode": proc.returncode})
    return proc
