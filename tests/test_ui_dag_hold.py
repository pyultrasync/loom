"""Hermetic tests: DAG panel renders held programs with the exact hold label,
not a stale failure repaint (dag-hold-aware-render). SIMULATION scenario 5."""
from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlmodel import Session as DBSession

from loom.plan.edges import Edge, add_edge, clear_hold, set_hold
from loom.plan.executor import FAILED
from loom.storage import Run, RunStatus, init_db, make_engine
from loom.ui.dag_panel import read_dag, refresh_program_nodes, render_dag

pytestmark = pytest.mark.unit

_TS = datetime(2026, 8, 17, 9, 50, tzinfo=UTC).timestamp()
_LABEL = "held — last run 2026-08-17 09:50"


def _engine(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    return engine


def _edge(frm, to, program="P"):
    return Edge(program_id=program, from_issue_id=frm, to_issue_id=to)


def _run(issue_id, status, *, program="P", ts=0.0):
    r = Run(user_id="u", need=f"need-{issue_id}", status=status,
            program_id=program, plane_issue_id=issue_id)
    r.created_ts = ts
    return r


def test_held_program_renders_exact_hold_label_not_failed(tmp_path):
    """Criterion 1: active hold + failed last run -> exact label, data-status not failed."""
    engine = _engine(tmp_path)
    with DBSession(engine) as s:
        add_edge(s, _edge("A", "B"))
        s.add(_run("A", RunStatus.failed, ts=_TS))
        set_hold(s, program_id="P", reason="paged twice on 092fd644")
        s.commit()
    refresh_program_nodes(engine)
    nodes = read_dag(engine)["programs"][0]["nodes"]
    assert nodes["A"]["program_held"] is True
    assert nodes["A"]["hold_label"] == _LABEL
    html = render_dag(read_dag(engine))
    assert f'data-hold="{_LABEL}"' in html
    assert 'data-status="held"' in html
    assert 'data-status="failed"' not in html
    assert "dag-node--program-held" in html


def test_held_program_zero_runs_degenerate_label(tmp_path):
    """Criterion 2a: hold present, zero runs -> pinned degenerate label, no fabricated time."""
    engine = _engine(tmp_path)
    with DBSession(engine) as s:
        add_edge(s, _edge("X", "Y"))
        set_hold(s, program_id="P", reason="held cold")
        s.commit()
    refresh_program_nodes(engine)
    nodes = read_dag(engine)["programs"][0]["nodes"]
    assert nodes["X"]["program_held"] is True
    assert nodes["X"]["hold_label"] == "held — last run unknown"
    assert 'data-hold="held — last run unknown"' in render_dag(read_dag(engine))


def test_hold_placed_midflight_renders_held(tmp_path):
    """Criterion 2b: hold placed after snapshot but before render -> held at render time."""
    engine = _engine(tmp_path)
    with DBSession(engine) as s:
        add_edge(s, _edge("A", "B"))
        s.add(_run("A", RunStatus.running, ts=_TS))
        s.commit()
    refresh_program_nodes(engine)
    assert read_dag(engine)["programs"][0]["nodes"]["A"]["program_held"] is False
    with DBSession(engine) as s:
        set_hold(s, program_id="P", reason="pause")
        s.commit()
    nodes = read_dag(engine)["programs"][0]["nodes"]
    assert nodes["A"]["program_held"] is True
    assert nodes["A"]["hold_label"] == _LABEL


def test_hold_released_between_snapshot_and_render_reverts(tmp_path):
    """Criterion 2c: hold released before render -> normal live status, no hold label."""
    engine = _engine(tmp_path)
    with DBSession(engine) as s:
        add_edge(s, _edge("A", "B"))
        s.add(_run("A", RunStatus.failed))
        set_hold(s, program_id="P", reason="h")
        s.commit()
    refresh_program_nodes(engine)
    with DBSession(engine) as s:
        clear_hold(s, "P")
        s.commit()
    nodes = read_dag(engine)["programs"][0]["nodes"]
    assert nodes["A"]["program_held"] is False
    assert nodes["A"]["status_class"] == FAILED
    html = render_dag(read_dag(engine))
    assert "data-hold=" not in html
    assert 'data-status="failed"' in html


def test_no_hold_renders_live_failure_unchanged(tmp_path):
    """Criterion 3: no hold -> failure rendering unchanged (regression guard)."""
    engine = _engine(tmp_path)
    with DBSession(engine) as s:
        add_edge(s, _edge("A", "B"))
        s.add(_run("A", RunStatus.failed))
        s.commit()
    refresh_program_nodes(engine)
    nodes = read_dag(engine)["programs"][0]["nodes"]
    assert nodes["A"]["program_held"] is False
    assert nodes["A"]["hold_label"] == ""
    assert nodes["A"]["status_class"] == FAILED
    html = render_dag(read_dag(engine))
    assert 'data-status="failed"' in html
    assert 'dag-node--program-held"' not in html
    assert "data-hold=" not in html
