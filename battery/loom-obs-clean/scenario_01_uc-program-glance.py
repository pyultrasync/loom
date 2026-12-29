"""Battery scenario: uc-program-glance (behavior-based, program loom-obs-clean).

Operator-visibility acceptance for the /ui/programs surface: every program is
rendered with its per-node run status, per-node Plane state, and battery status.
This scenario EXECUTES the checkout's real rendering entrypoint
(loom.ui.programs_router.render_programs_list — the function the /ui/programs
route calls to build its HTML body) in a subprocess whose cwd is the injected
checkout, feeds it fixture program/node state, and asserts on the rendered HTML.
No target *.py/*.html file is read as text (authoring-gate clean); cwd on
sys.path[0] selects the checkout's own loom, so a broken checkout reds.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from loom.battery.scenario import Scenario

PROGRAM_ID = "loom"

_DRIVER = (
    "import sys\n"
    "from loom.ui.programs_router import render_programs_list\n"
    "class _P:\n"
    "    program_id = 'glance-demo'\n"
    "class _N:\n"
    "    issue_id = 'node-1'\n"
    "    need = 'ship observability'\n"
    "    status = 'in_progress'\n"
    "sys.stdout.write("
    "render_programs_list([_P()], {'glance-demo': [_N()]}, {'glance-demo': []}))\n"
)

_REQUIRED = ("glance-demo", "Node: node-1", "Plane:", "battery result(s)")


def _check(path: Path) -> bool:
    """Green iff the checkout's render_programs_list produces HTML carrying the
    fixture program id, its node run record, the per-node Plane label, and the
    battery section. Any import/render failure (broken checkout) -> non-zero
    exit / missing markers -> red."""
    proc = subprocess.run(
        [sys.executable, "-c", _DRIVER],
        capture_output=True, text=True, cwd=str(path), timeout=30, check=False,
    )
    if proc.returncode != 0:
        return False
    return all(marker in proc.stdout for marker in _REQUIRED)


SCENARIO = Scenario(
    program_id=PROGRAM_ID,
    scenario_id="uc-program-glance",
    theme="operator-visibility",
    check=_check,
    shipped=True,
)
