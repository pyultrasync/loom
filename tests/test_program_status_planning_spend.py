"""Planning spend on the `loom.plan status` tokens line — hermetic via injectable seams.

Pins: program_planner + program_battery_author rows keyed by the stored brief's
config_answers['program'] are shown separately and added to the per-PR numerator;
other roles, role None and other names are excluded; a name shared by several
ProgramSources excludes planning with a labeled suffix; no brief / no planning rows /
unparseable brief render the byte-identical HEAD output.
SIMULATION nearest matrix row: scenario 5 (program-planner substrate, read-only path).
"""

from __future__ import annotations

import json
import pathlib

import pytest
from sqlmodel import Session

from loom.plan.contracts import ProgramBrief
from loom.plan.edges import set_program_source, upsert_program_node
from loom.plan.status_cmd import render_status
from loom.storage import (
    BATTERY_AUTHOR_ROLE,
    PROGRAM_PLANNER_ROLE,
    Run,
    RunStatus,
    init_db,
    make_engine,
    record_quota,
)

pytestmark = pytest.mark.unit

_FIXTURE = pathlib.Path(__file__).parent / "fixtures" / "status_planning_spend_head.json"


@pytest.fixture()
def engine(tmp_path):
    e = make_engine(f"sqlite:///{tmp_path}/t.db")
    init_db(e)
    return e


def _head() -> dict[str, str]:
    return json.loads(_FIXTURE.read_text())


def _node(engine, program_id: str, issue_id: str) -> None:
    with Session(engine) as session:
        upsert_program_node(
            session,
            program_id=program_id,
            issue_id=issue_id,
            need="n",
            status="done",
            pr_url="",
        )


def _run(engine, run_id: str, program_id: str, delivery_ref: str, out: int) -> None:
    with Session(engine) as session:
        session.add(
            Run(
                run_id=run_id,
                user_id="u1",
                program_id=program_id,
                delivery_ref=delivery_ref,
                status=RunStatus.done,
            )
        )
        session.commit()
    with Session(engine) as session:
        record_quota(
            session,
            user_id="u1",
            run_id=run_id,
            input_tokens=999,
            output_tokens=out,
            now=lambda: 0.0,
        )


def _row(engine, run_id: str, role: str | None, out: int) -> None:
    with Session(engine) as session:
        record_quota(
            session,
            user_id="u1",
            run_id=run_id,
            input_tokens=999,
            output_tokens=out,
            role=role,
            now=lambda: 0.0,
        )


def _source_json(engine, program_id: str, brief_json: str) -> None:
    with Session(engine) as session:
        set_program_source(
            session,
            program_id=program_id,
            repo="owner/repo",
            brief_json=brief_json,
            now=lambda: 0.0,
        )


def _source(engine, program_id: str, name: str) -> None:
    brief = ProgramBrief(goal="g", config_answers={"program": name})
    _source_json(engine, program_id, brief.model_dump_json())


class _FakePlaneClient:
    def get_issue(self, project_id: str, issue_id: str):
        return type("_I", (), {"state": "done"})()


def _render(engine, tmp_path, program_id: str) -> str:
    return render_status(
        program_id,
        engine=engine,
        plane_client=_FakePlaneClient(),
        battery_root=tmp_path,
        proof_dir=tmp_path,
    )


def _last_line(text: str) -> str:
    return text.splitlines()[-1]


def test_planning_spend_separate_and_in_total(engine, tmp_path):
    """Planner + battery-author rows under the brief name are shown separately and
    added to the per-PR numerator; other roles, role None and other names excluded.
    SIMULATION scenario 5."""
    _node(engine, "p-plan", "i5")
    _run(engine, "r5", "p-plan", "owner/repo#5", 300)
    _run(engine, "r6", "p-plan", "", 200)
    _source(engine, "p-plan", "gadget")
    _row(engine, "gadget", PROGRAM_PLANNER_ROLE, 1000)
    _row(engine, "gadget", BATTERY_AUTHOR_ROLE, 250)
    _row(engine, "gadget", "implementer", 9000)
    _row(engine, "gadget", None, 7000)
    _row(engine, "other-name", PROGRAM_PLANNER_ROLE, 4000)
    assert _last_line(_render(engine, tmp_path, "p-plan")) == (
        "tokens_per_shipped_pr=1750 node_run_output_tokens=500"
        " planning_output_tokens=1250 shipped_prs=1"
    )


def test_planning_spend_not_available_when_nothing_shipped(engine, tmp_path):
    """Zero shipped keeps the not-available marker while still showing planning spend.
    SIMULATION scenario 5."""
    _node(engine, "p-ns", "i6")
    _run(engine, "r7", "p-ns", "", 200)
    _source(engine, "p-ns", "gizmo")
    _row(engine, "gizmo", PROGRAM_PLANNER_ROLE, 1000)
    _row(engine, "gizmo", BATTERY_AUTHOR_ROLE, 250)
    assert _last_line(_render(engine, tmp_path, "p-ns")) == (
        "tokens_per_shipped_pr=not-available node_run_output_tokens=200"
        " planning_output_tokens=1250 shipped_prs=0"
    )


def test_no_brief_byte_identical_to_head(engine, tmp_path):
    """No stored brief -> output byte-identical to HEAD, even with a planner row keyed
    by the program_id (never used as a name fallback). SIMULATION scenario 5."""
    _node(engine, "p-nobrief", "i1")
    _run(engine, "r1", "p-nobrief", "owner/repo#7", 300)
    _run(engine, "r2", "p-nobrief", "", 200)
    _row(engine, "p-nobrief", PROGRAM_PLANNER_ROLE, 1000)
    assert _render(engine, tmp_path, "p-nobrief") == _head()["no_brief"]


def test_brief_without_planning_rows_byte_identical_to_head(engine, tmp_path):
    """Brief present but only non-planning rows under its name -> byte-identical HEAD.
    SIMULATION scenario 5."""
    _node(engine, "p-noplan", "i2")
    _run(engine, "r3", "p-noplan", "owner/repo#8", 300)
    _run(engine, "r4", "p-noplan", "", 200)
    _source(engine, "p-noplan", "widget")
    _row(engine, "widget", "implementer", 9000)
    assert _render(engine, tmp_path, "p-noplan") == _head()["brief_no_planning_rows"]


def test_shared_program_name_excludes_planning_labeled(engine, tmp_path):
    """A brief name shared by two ProgramSources cannot be attributed: planning is
    excluded and the line says so. SIMULATION scenario 5."""
    _node(engine, "p-a", "ia")
    _node(engine, "p-b", "ib")
    _run(engine, "ra", "p-a", "owner/repo#1", 300)
    _source(engine, "p-a", "dup")
    _source(engine, "p-b", "dup")
    _row(engine, "dup", PROGRAM_PLANNER_ROLE, 1000)
    assert _last_line(_render(engine, tmp_path, "p-a")) == (
        "tokens_per_shipped_pr=300 node_run_output_tokens=300 shipped_prs=1"
        " (planning spend not included: program name shared by 2 programs)"
    )


def test_unparseable_brief_falls_back(engine, tmp_path):
    """An unparseable stored brief falls back to today's line without raising.
    SIMULATION scenario 5."""
    _node(engine, "p-bad", "ic")
    _run(engine, "rb", "p-bad", "owner/repo#2", 300)
    _source_json(engine, "p-bad", '{"goal": "g", "bogus": 1}')
    _row(engine, "p-bad", PROGRAM_PLANNER_ROLE, 1000)
    assert _last_line(_render(engine, tmp_path, "p-bad")) == (
        "tokens_per_shipped_pr=300 node_run_output_tokens=300 shipped_prs=1"
        " (planning spend not included)"
    )
