"""Run-status seven-lights map (loom/core/run_light.py) and its two surfaces.

Locks the shared status->light map: total over the canonical
loom.storage.RunStatus enum (iterated, never hand-copied), closed over the
seven lights, done/failed/cancelled distinct, unknown input -> "unknown"
without raising, and the run card + needs-me surfaces emitting the SAME
data-light for the same status.
"""

from __future__ import annotations

import ast
import pathlib

import pytest

import loom.core.run_light as run_light_module
from loom.core.run_light import LIGHT_FOR_STATUS, RunLight, run_light
from loom.storage import RunStatus
from loom.ui import render

pytestmark = pytest.mark.unit

_TERMINAL = (RunStatus.done, RunStatus.failed, RunStatus.cancelled)
_ACTIONABLE = (
    RunStatus.awaiting_approval,
    RunStatus.quota_paused,
    RunStatus.resource_paused,
)
_WEB_PREFIXES = ("loom.ui", "loom.server", "fastapi", "jinja2", "starlette")


def _row(s: RunStatus) -> dict:
    return {"run_id": s.value, "status": s, "need": "n"}


def test_map_total_over_canonical_statuses():
    """SIMULATION E1 (done), R2 (cancelled), E10/E13 (paused), E11 (approval):
    every canonical RunStatus has exactly one light, by enum or by value."""
    assert set(LIGHT_FOR_STATUS) == set(RunStatus)
    for s in RunStatus:
        assert run_light(s) is LIGHT_FOR_STATUS[s]
        assert run_light(s.value) is LIGHT_FOR_STATUS[s]


def test_lights_closed_set_of_seven():
    """SIMULATION E1/R2/E10/E13/E11: the light vocabulary is exactly seven."""
    assert {light.value for light in RunLight} == {
        "ok",
        "waiting",
        "failed",
        "running",
        "idle",
        "unknown",
        "not started",
    }
    assert len(RunLight) == 7
    assert all(isinstance(v, RunLight) for v in LIGHT_FOR_STATUS.values())


def test_done_failed_cancelled_pairwise_distinct():
    """SIMULATION E1 (done) and R2 (cancelled): terminal lights never merge."""
    assert (
        len(
            {
                run_light(RunStatus.done),
                run_light(RunStatus.failed),
                run_light(RunStatus.cancelled),
            }
        )
        == 3
    )


def test_unknown_or_missing_status_is_unknown():
    """SIMULATION E1: unknown/missing/non-str status -> unknown, never raises."""
    for bad in (None, "bogus", "", 3):
        assert run_light(bad) is RunLight.unknown


def test_run_card_terminal_statuses_render_distinct_lights():
    """SIMULATION E1 (done) and R2 (cancelled): the run card emits the exact
    data-light label, distinct across the three terminal statuses."""
    labels = set()
    for s in _TERMINAL:
        html = render.render_run_card(_row(s))
        label = run_light(s).value
        assert f'data-light="{label}"' in html
        labels.add(label)
    assert len(labels) == 3


def test_same_status_same_light_on_both_surfaces():
    """SIMULATION E10/E13 (paused) and E11 (approval): the run card and the
    needs-me block emit the same data-light for the same status."""
    for s in _ACTIONABLE:
        row = _row(s)
        attr = f'data-light="{run_light(s).value}"'
        assert attr in render.render_run_card(row)
        assert attr in render.render_needs_me([row])


def test_pure_module_imports_no_web_code():
    """SIMULATION E1: the light map is a pure core module with no web imports."""
    src = pathlib.Path(run_light_module.__file__).read_text(encoding="utf-8")
    names: list[str] = []
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.append(node.module)
    assert names, "expected run_light.py to import at least RunStatus"
    for name in names:
        assert not name.startswith(_WEB_PREFIXES), name
