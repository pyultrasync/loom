"""Tokens-per-shipped-PR line on `loom.plan status` — hermetic via injectable seams.

Pins: the exact per-PR figure (node-run output tokens // distinct non-empty
Run.delivery_ref), the explicit `not-available` marker when nothing shipped, the
honest-zero when a delivery exists with no ledger rows, and exclusion of rows from
other programs and orphan (planning-like) quota rows.
SIMULATION nearest matrix row: scenario 5 (program-planner substrate, read-only path).
"""

from __future__ import annotations

import pytest
from sqlmodel import Session

from loom.plan.__main__ import main
from loom.plan.edges import upsert_program_node
from loom.plan.status_cmd import ProgramTokensPerPR, tokens_per_shipped_pr
from loom.storage import Run, RunStatus, init_db, make_engine, record_quota

pytestmark = pytest.mark.unit


@pytest.fixture()
def engine(tmp_path):
    e = make_engine(f"sqlite:///{tmp_path}/t.db")
    init_db(e)
    return e


def _add_node(engine, program_id: str, issue_id: str) -> None:
    with Session(engine) as session:
        upsert_program_node(
            session,
            program_id=program_id,
            issue_id=issue_id,
            need="n",
            status="done",
            pr_url="",
        )


def _add_run(engine, run_id: str, program_id: str, delivery_ref: str) -> None:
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


def _spend(engine, run_id: str, out: int, inp: int = 999) -> None:
    with Session(engine) as session:
        record_quota(
            session,
            user_id="u1",
            run_id=run_id,
            input_tokens=inp,
            output_tokens=out,
            now=lambda: 0.0,
        )


class _FakePlaneClient:
    def get_issue(self, project_id: str, issue_id: str):
        return type("_I", (), {"state": "done"})()


def _p1_fixture(engine) -> None:
    """Program p1: one node, r1 shipped (300 out), r2 unshipped (200 out).
    Noise: r3 on program p2 shipped (5000 out) and an orphan quota row with no Run."""
    _add_node(engine, "p1", "i1")
    _add_run(engine, "r1", "p1", "owner/repo#7")
    _spend(engine, "r1", 300)
    _add_run(engine, "r2", "p1", "")
    _spend(engine, "r2", 200)
    _add_node(engine, "p2", "i2")
    _add_run(engine, "r3", "p2", "owner/repo#9")
    _spend(engine, "r3", 5000)
    _spend(engine, "plan-orphan", 7000)


def _status(engine, tmp_path, program_id: str) -> int:
    return main(
        ["status", "--program", program_id],
        engine=engine,
        plane_client=_FakePlaneClient(),
        battery_root=tmp_path,
        proof_dir=tmp_path,
    )


def test_status_prints_tokens_per_shipped_pr(engine, capsys, tmp_path):
    """Status prints node-run output tokens // distinct shipped refs for the program
    only; other programs' runs and orphan ledger rows are excluded.
    SIMULATION scenario 5 / uc-cli-twin."""
    _p1_fixture(engine)
    rc = _status(engine, tmp_path, "p1")
    assert rc == 0
    out = capsys.readouterr().out
    assert (
        "tokens_per_shipped_pr=500 node_run_output_tokens=500 shipped_prs=1"
        " (planning spend not included)"
    ) in out


def test_status_no_delivery_prints_not_available(engine, capsys, tmp_path):
    """Zero shipped deliveries renders the explicit not-available marker, never 0.
    SIMULATION scenario 5 / uc-degenerate-honesty."""
    _add_node(engine, "p3", "i3")
    _add_run(engine, "r4", "p3", "")
    _spend(engine, "r4", 400)
    rc = _status(engine, tmp_path, "p3")
    assert rc == 0
    out = capsys.readouterr().out
    assert "tokens_per_shipped_pr=not-available" in out
    assert "tokens_per_shipped_pr=0" not in out
    assert "planning spend not included" in out


def test_delivery_without_ledger_rows_is_zero(engine, capsys, tmp_path):
    """A shipped delivery with no ledger rows reports an honest 0, not not-available.
    SIMULATION scenario 5 / uc-degenerate-honesty."""
    _add_node(engine, "p4", "i4")
    _add_run(engine, "r5", "p4", "owner/repo#11")
    rc = _status(engine, tmp_path, "p4")
    assert rc == 0
    out = capsys.readouterr().out
    assert "tokens_per_shipped_pr=0 node_run_output_tokens=0 shipped_prs=1" in out


def test_tokens_per_shipped_pr_function_direct(engine):
    """Direct read-model call returns the typed figure; unknown program -> (0, 0, None).
    SIMULATION scenario 5 / uc-cli-twin."""
    _p1_fixture(engine)
    with Session(engine) as session:
        assert tokens_per_shipped_pr(session, "p1") == ProgramTokensPerPR(
            output_tokens=500, shipped_prs=1, per_pr=500
        )
        assert tokens_per_shipped_pr(session, "nope") == ProgramTokensPerPR(0, 0, None)
