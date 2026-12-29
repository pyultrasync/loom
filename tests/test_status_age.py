"""Status age on every node of the task map (DAG) and programs pages, from the ONE pure
formatter under an injected fixed clock. SIMULATION scenario 5 (wave/DAG composition --
operator view of program nodes). Hermetic: tmp SQLite, no network, no sleeps."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlmodel import Session

from loom.plan.edges import Edge, add_edge, upsert_program_node
from loom.storage import Run, RunStatus, init_db, make_engine
from loom.ui.dag_panel import read_dag, render_dag
from loom.ui.programs_router import (
    read_program_detail,
    read_programs_list,
    render_programs_list,
)
from loom.ui.status_age import STATUS_AGE_JUST_NOW, STATUS_AGE_UNKNOWN, format_status_age

pytestmark = pytest.mark.unit

_NOW = 1_800_000_000.0
_SAVED = {"I1": (_NOW - 180, "3m ago"), "I2": (_NOW - 2 * 3600, "2h ago")}


@pytest.mark.parametrize(
    ("saved_ts", "expected"),
    [
        (None, STATUS_AGE_UNKNOWN),
        (0.0, STATUS_AGE_UNKNOWN),
        (_NOW, STATUS_AGE_JUST_NOW),
        (_NOW - 59, STATUS_AGE_JUST_NOW),
        (_NOW + 30, STATUS_AGE_JUST_NOW),
        (_NOW - 60, "1m ago"),
        (_NOW - 3599, "59m ago"),
        (_NOW - 3600, "1h ago"),
        (_NOW - 86399, "23h ago"),
        (_NOW - 86400, "1d ago"),
        (_NOW - 3 * 86400, "3d ago"),
    ],
)
def test_format_status_age_matrix(saved_ts, expected):
    """SIMULATION scenario 5: the pure formatter's every branch, clock passed in."""
    assert format_status_age(saved_ts, _NOW) == expected


def _engine(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    with Session(engine) as s:
        add_edge(s, Edge(program_id="P", from_issue_id="I1", to_issue_id="I2"))
        add_edge(s, Edge(program_id="P", from_issue_id="I2", to_issue_id="I3"))
        for iid, (ts, _age) in _SAVED.items():
            upsert_program_node(s, program_id="P", issue_id=iid, need=f"need-{iid}",
                                status="done", pr_url="", now=lambda ts=ts: ts)
        s.add(Run(user_id="u", need="n", status=RunStatus.done, program_id="P",
                  plane_issue_id="I1"))
        s.commit()
    return engine


def test_task_map_every_node_shows_status_age(tmp_path):
    """SIMULATION scenario 5: fixed clock -> every task-map node (including the
    edge-only I3 with no saved status) renders its expected age next to it."""
    engine = _engine(tmp_path)
    dag = read_dag(engine, now=lambda: _NOW)
    expected = {iid: age for iid, (_ts, age) in _SAVED.items()} | {"I3": STATUS_AGE_UNKNOWN}
    nodes = dag["programs"][0]["nodes"]
    assert {iid: v["status_age"] for iid, v in nodes.items()} == expected
    cells = render_dag(dag).split('<div class="dag-cell">')[1:]
    assert len(cells) == len(expected)
    for iid, age in expected.items():
        (cell,) = [c for c in cells if f'href="/ui/dag/node/{iid}"' in c]
        assert f'<span class="dag-node__age">{age}</span>' in cell


@pytest.mark.parametrize("page", ["list", "detail"])
def test_programs_pages_every_node_shows_status_age(tmp_path, page):
    """SIMULATION scenario 5: fixed clock -> every node row on the programs list and
    detail pages carries its expected age next to its status."""
    engine = _engine(tmp_path)
    html = (read_programs_list(engine, now=lambda: _NOW) if page == "list"
            else read_program_detail(engine, "P", now=lambda: _NOW))
    rows = html.split("<div data-node='")[1:]
    assert len(rows) == len(_SAVED)
    for iid, (_ts, age) in _SAVED.items():
        (row,) = [r for r in rows if r.startswith(f"{iid}'")]
        assert f"<span class='status-age'>({age})</span>" in row


def test_programs_list_node_without_saved_ts_labels_unknown():
    """SIMULATION scenario 5 degenerate: a node object lacking updated_ts (the B60
    uc-program-glance driver shape) renders the visible unknown label, never errors."""
    node = SimpleNamespace(issue_id="node-1", need="n", status="done")
    html = render_programs_list([SimpleNamespace(program_id="g")], {"g": [node]}, {"g": []},
                                now=lambda: _NOW)
    assert f"<span class='status-age'>({STATUS_AGE_UNKNOWN})</span>" in html
