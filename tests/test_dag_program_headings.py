"""Each program group on the task map (DAG) page carries its own name heading.
SIMULATION scenario 5 (wave/DAG composition -- operator view of program groups).
Hermetic: tmp SQLite, fixed clock, no network, no sleeps."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlmodel import Session

from loom.plan.edges import Edge, add_edge, upsert_program_node
from loom.plan.executor import RUNNING
from loom.storage import init_db, make_engine
from loom.ui.dag_panel import _node_view, read_dag, render_dag

pytestmark = pytest.mark.unit

_H = '<h3 class="dag-program__title">'


def _groups(html: str) -> list[str]:
    return html.split('<div class="dag-program" data-program="')[1:]


def test_each_program_group_has_its_name_heading(tmp_path):
    """SIMULATION 5: every program group renders exactly one heading naming it."""
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    with Session(engine) as s:
        add_edge(s, Edge(program_id="alpha", from_issue_id="A1", to_issue_id="A2"))
        add_edge(s, Edge(program_id="beta", from_issue_id="B1", to_issue_id="B2"))
        for pid, iid in (("alpha", "A1"), ("alpha", "A2"), ("beta", "B1"), ("beta", "B2")):
            upsert_program_node(
                s, program_id=pid, issue_id=iid, need=f"need-{iid}",
                status="done", pr_url="",
            )
        s.commit()
    html = render_dag(read_dag(engine, now=lambda: 1_800_000_000.0))

    groups = _groups(html)
    assert len(groups) == 2
    for pid in ("alpha", "beta"):
        matching = [g for g in groups if g.startswith(f'{pid}"')]
        assert len(matching) == 1
        assert f"{_H}{pid}</h3>" in matching[0]
    assert html.count(_H) == 2
    assert html.count(f"{_H}alpha</h3>") == 1
    assert html.count(f"{_H}beta</h3>") == 1


def test_program_heading_is_escaped():
    """SIMULATION 5: the program heading text is autoescaped, never raw markup."""
    node = _node_view("A", SimpleNamespace(need="n"), RUNNING, [], [])
    pid = "<i>p&q</i>"
    html = render_dag({
        "legend": [],
        "programs": [{"program_id": pid, "layers": [[node]], "nodes": {"A": node}}],
    })
    assert f"{_H}&lt;i&gt;p&amp;q&lt;/i&gt;</h3>" in html
    assert "<i>p&q</i>" not in html


def test_empty_state_has_no_program_heading():
    """SIMULATION 5: with no programs the empty state renders and no heading."""
    html = render_dag({"legend": [], "programs": []})
    assert _H not in html
    assert "No program DAG yet." in html
