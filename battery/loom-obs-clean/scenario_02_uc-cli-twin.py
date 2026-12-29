"""Battery scenario: uc-cli-twin (behavior-based, program loom-obs-clean).

CLI-parity acceptance: `python -m loom.plan status` is the terminal twin of the
/ui/programs surface. This scenario EXECUTES the checkout's real CLI as a
subprocess (cwd = injected checkout, so cwd on sys.path[0] selects the checkout's
own loom) and asserts on stdout AND exit code across three gates: the status
subcommand is advertised, it takes --program, and for a probe id it emits the
real degenerate 'no nodes' picture at exit 0. No target source is read as text
(authoring-gate clean). A broken checkout fails the subcommand -> red.
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

from loom.battery.scenario import Scenario

PROGRAM_ID = "loom"
_PROBE_ID = "_battery_probe_"


def _run(path: Path, *args: str, env: dict) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "loom.plan", *args],
        capture_output=True, text=True, cwd=str(path), timeout=30, env=env,
        check=False,
    )


def _check(path: Path) -> bool:
    """Green iff the checkout's `loom.plan status` CLI advertises the subcommand +
    --program flag and emits the real 'no nodes' picture (exit 0) for a probe id.
    DATABASE_URL is redirected to a throwaway sqlite file so the probe touches no
    real ledger. Any missing subcommand / non-zero exit -> red."""
    env = dict(os.environ)
    env["DATABASE_URL"] = "sqlite:///" + str(
        Path(tempfile.mkdtemp(prefix="loom-battery-")) / "probe.db"
    )
    top = _run(path, "--help", env=env)
    if top.returncode != 0 or "status" not in top.stdout:
        return False
    sub = _run(path, "status", "--help", env=env)
    if sub.returncode != 0 or "--program" not in sub.stdout:
        return False
    probe = _run(path, "status", "--program", _PROBE_ID, env=env)
    return probe.returncode == 0 and "no nodes" in probe.stdout


SCENARIO = Scenario(
    program_id=PROGRAM_ID,
    scenario_id="uc-cli-twin",
    theme="cli-parity",
    check=_check,
    shipped=True,
)
