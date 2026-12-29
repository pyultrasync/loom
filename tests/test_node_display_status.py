"""Display-only node status on the task map and programs pages (SIMULATION scenario 5).

A node saved as running/queued is shown as such only while a bound run is live
(executor LIVE_RUN_STATUSES); a cancelled-only node shows the no-run default and
the saved program_nodes.status is never rewritten.
"""

from __future__ import annotations

import pytest
from sqlmodel import Session

from loom.plan.edges import Edge, add_edge, list_program_nodes, upsert_program_node
from loom.plan.executor import RUNNING
from loom.programs.node_display import NO_RUN_DISPLAY, display_node_status
from loom.storage import Run, RunStatus, init_db, make_engine
from loom.ui.dag_panel import read_dag, read_node_detail, render_dag
from loom.ui.programs_router import read_program_detail, read_programs_list

pytestmark = pytest.mark.unit

_R = RunStatus


def _run(status, issue_id="I1"):
    return Run(user_id="u", need="n", status=status, program_id="P", plane_issue_id=issue_id)


@pytest.mark.parametrize(
    ("saved", "run_statuses", "shown"),
    [
        ("running", [], NO_RUN_DISPLAY),
        ("queued", [], NO_RUN_DISPLAY),
        ("running", [_R.cancelled], NO_RUN_DISPLAY),
        ("queued", [_R.cancelled], NO_RUN_DISPLAY),
        ("running", [_R.cancelled, _R.done], "done"),
        ("running", [_R.failed], "failed"),
        ("running", [_R.running], "running"),
        ("queued", [_R.queued], "queued"),
        ("running", [_R.cancelled, _R.resuming], "running"),
        ("done", [], "done"),
        ("failed", [_R.cancelled], "failed"),
    ],
)
def test_display_node_status_matrix(saved, run_statuses, shown):
    """SIMULATION scenario 5: derivation matrix — a live claim stands only with a
    live run; cancelled runs are never evidence; terminal statuses pass through."""
    runs = [_run(s) for s in run_statuses]
    assert display_node_status(saved, runs) == shown


def _seed(tmp_path, run_status):
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    with Session(engine) as session:
        add_edge(session, Edge(program_id="P", from_issue_id="I1", to_issue_id="I2"))
        upsert_program_node(
            session, program_id="P", issue_id="I1", need="n", status="running", pr_url=""
        )
        session.add(_run(run_status))
        session.commit()
    return engine


def _saved(engine):
    with Session(engine) as session:
        return {n.issue_id: n.status for n in list_program_nodes(session, "P")}["I1"]


def test_task_map_cancelled_only_node_not_running(tmp_path):
    """SIMULATION scenario 5: a cancelled-only node saved running is not shown
    running on /ui/dag or its node detail; the saved status is untouched."""
    engine = _seed(tmp_path, RunStatus.cancelled)
    nodes = read_dag(engine)["programs"][0]["nodes"]
    assert nodes["I1"]["status"] != RUNNING
    assert 'data-status="running"' not in render_dag(read_dag(engine))
    assert read_node_detail(engine, "I1")["status"] not in {"running", "queued"}
    assert _saved(engine) == "running"


def test_task_map_live_run_still_running(tmp_path):
    """SIMULATION scenario 5: a node with a live run still shows running."""
    engine = _seed(tmp_path, RunStatus.running)
    nodes = read_dag(engine)["programs"][0]["nodes"]
    assert nodes["I1"]["status"] == RUNNING


def test_programs_pages_cancelled_only_node_not_running(tmp_path):
    """SIMULATION scenario 5: the programs list and detail pages never show a
    cancelled-only node as running/queued; the saved status is untouched."""
    engine = _seed(tmp_path, RunStatus.cancelled)
    detail = read_program_detail(engine, "P")
    for html in (read_programs_list(engine), detail):
        for text in ("Status: running", "Status: queued", "Plane: running", "Plane: queued"):
            assert text not in html
    assert "Status: in progress" in detail
    assert _saved(engine) == "running"


def test_programs_pages_live_run_still_running(tmp_path):
    """SIMULATION scenario 5: a node with a live run still shows running."""
    engine = _seed(tmp_path, RunStatus.running)
    assert "Status: running" in read_program_detail(engine, "P")
