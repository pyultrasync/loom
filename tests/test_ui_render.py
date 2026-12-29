"""Hermetic render tests for the signature dashboard partial layer.

Contract of record: docs/DASHBOARD-SPEC.md §2 (stable element ids run-{run_id}
and needs-me) and §3 (the 'what needs me?' triage surfaces approval + paused
first). The triage statuses under test are the SIMULATION.md domain outcomes
E10 (quota_paused), E13 (resource_paused), and the E11 approval gate
(awaiting_approval). Pure render+assert — no server, no browser, no network.
"""

import pytest

from loom.storage import RunStatus
from loom.ui import render

pytestmark = pytest.mark.unit


def _row(run_id, status, need="do the thing"):
    return {"run_id": run_id, "status": status, "need": need}


def test_run_card_carries_stable_element_id_and_status():
    html = render.render_run_card(_row("abc123", RunStatus.running))
    assert 'id="run-abc123"' in html
    assert "running" in html
    assert "RunStatus" not in html  # rendered as .value, never the enum repr


def test_run_card_accepts_string_status():
    html = render.render_run_card(_row("def456", "done"))
    assert 'id="run-def456"' in html
    assert "done" in html


def test_run_card_autoescapes_need():
    html = render.render_run_card(_row("x", RunStatus.running, need="<script>"))
    assert "<script>" not in html
    assert "&lt;script&gt;" in html


def test_needs_me_has_stable_element_id():
    assert 'id="needs-me"' in render.render_needs_me([])


def test_needs_me_empty_state_when_no_actionable_runs():
    # degenerate case: only non-actionable runs -> empty-state, no run entries
    html = render.render_needs_me([
        _row("r1", RunStatus.running),
        _row("r2", RunStatus.done),
    ])
    assert 'id="needs-me"' in html
    assert 'data-run="r1"' not in html
    assert 'data-run="r2"' not in html


def test_needs_me_includes_only_actionable_statuses():
    rows = [
        _row("run", RunStatus.running),
        _row("gate", RunStatus.awaiting_approval),
        _row("qp", RunStatus.quota_paused),
        _row("rp", RunStatus.resource_paused),
        _row("dn", RunStatus.done),
        _row("fl", RunStatus.failed),
    ]
    html = render.render_needs_me(rows)
    for rid in ("gate", "qp", "rp"):
        assert f'data-run="{rid}"' in html
    for rid in ("run", "dn", "fl"):
        assert f'data-run="{rid}"' not in html


def test_needs_me_surfaces_approval_and_paused_first():
    # input order deliberately scrambled: paused runs first, approval last
    rows = [
        _row("qp", RunStatus.quota_paused),
        _row("rp", RunStatus.resource_paused),
        _row("gate", RunStatus.awaiting_approval),
    ]
    html = render.render_needs_me(rows)
    pos = {rid: html.index(f'data-run="{rid}"') for rid in ("gate", "qp", "rp")}
    # awaiting_approval surfaces before either paused run, regardless of input order
    assert pos["gate"] < pos["qp"]
    assert pos["gate"] < pos["rp"]
