"""CLI status subcommand tests — hermetic via injectable seams.

Tests cover: zero runs, Plane unreachable, missing battery, missing proof,
status with proof (advances uc-completion-proof), and AST allowlist assertion.
SIMULATION nearest matrix row: scenario 5 (program-planner substrate, read-only path).
"""

from __future__ import annotations

import ast
import pathlib

import pytest
from sqlmodel import Session

from loom.plan.__main__ import main
from loom.plan.edges import upsert_program_node
from loom.programs.constants import READ_MODEL_ALLOWLIST
from loom.storage import init_db, make_engine

pytestmark = pytest.mark.unit

_STATUS_CMD_SRC = (
    pathlib.Path(__file__).parent.parent / "loom" / "plan" / "status_cmd.py"
).read_text(encoding="utf-8")


@pytest.fixture()
def engine(tmp_path):
    e = make_engine(f"sqlite:///{tmp_path}/status_test.db")
    init_db(e)
    return e


def _add_node(engine, *, program_id: str, issue_id: str, need: str = "do a thing", status: str = "pending"):
    with Session(engine) as session:
        upsert_program_node(
            session,
            program_id=program_id,
            issue_id=issue_id,
            need=need,
            status=status,
            pr_url="",
        )


class _UnreachablePlaneClient:
    def get_issue(self, project_id: str, issue_id: str):
        raise ConnectionError("simulated Plane outage")


class _FakePlaneClient:
    def __init__(self, state: str = "in_progress"):
        self._state = state

    def get_issue(self, project_id: str, issue_id: str):
        return type("_FakeIssue", (), {"state": self._state})()


def test_status_zero_runs(engine, capsys):
    """Exit 0 with labeled empty output when no nodes exist for the program.
    SIMULATION scenario 5 / uc-cli-twin / uc-degenerate-honesty."""
    rc = main(
        ["status", "--program", "prog-zero"],
        engine=engine,
        plane_client=_FakePlaneClient(),
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "no nodes" in out


def test_status_plane_unreachable(engine, capsys, tmp_path):
    """Exit 0 with 'unavailable' in stdout when Plane raises a connection error.
    SIMULATION scenario 5 / uc-cli-twin / uc-degenerate-honesty."""
    _add_node(engine, program_id="prog-unreach", issue_id="issue-1")
    rc = main(
        ["status", "--program", "prog-unreach"],
        engine=engine,
        plane_client=_UnreachablePlaneClient(),
        battery_root=tmp_path,
        proof_dir=tmp_path,
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "unavailable" in out


def test_status_missing_battery(engine, capsys, tmp_path):
    """Exit 0 with 'missing' in stdout when battery directory is absent.
    SIMULATION scenario 5 / uc-cli-twin / uc-degenerate-honesty."""
    _add_node(engine, program_id="prog-nobat", issue_id="issue-1")
    missing_battery = tmp_path / "no_such_battery_dir"
    rc = main(
        ["status", "--program", "prog-nobat"],
        engine=engine,
        plane_client=_FakePlaneClient(),
        battery_root=missing_battery,
        proof_dir=tmp_path,
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "missing" in out


def test_status_missing_proof(engine, capsys, tmp_path):
    """Exit 0 with 'absent' in stdout when no proof files match the program.
    SIMULATION scenario 5 / uc-cli-twin / uc-degenerate-honesty."""
    _add_node(engine, program_id="prog-noproof", issue_id="issue-1")
    # battery root exists but has no ledger for this program → 'missing'
    # proof_dir exists but no matching PROOF-* files → 'absent'
    rc = main(
        ["status", "--program", "prog-noproof"],
        engine=engine,
        plane_client=_FakePlaneClient(),
        battery_root=tmp_path,
        proof_dir=tmp_path,
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "absent" in out


def test_status_with_proof(engine, capsys, tmp_path):
    """Exit 0 and proof filename appears in stdout when a PROOF artifact exists.
    SIMULATION scenario 5 / uc-cli-twin / uc-degenerate-honesty / uc-completion-proof."""
    program_id = "prog-proof"
    _add_node(engine, program_id=program_id, issue_id="issue-1")

    # Write a matching proof file
    proof_file = tmp_path / f"PROOF-{program_id}-2026-08-18.md"
    proof_file.write_text("proof content")

    rc = main(
        ["status", "--program", program_id],
        engine=engine,
        plane_client=_FakePlaneClient(),
        battery_root=tmp_path,
        proof_dir=tmp_path,
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert proof_file.name in out


def test_read_model_imports_are_allowlisted():
    """AST gate: every name imported from loom.programs.read_model in status_cmd.py
    must be a member of READ_MODEL_ALLOWLIST.
    SIMULATION scenario 5 / uc-cli-twin (read-model-allowlist-contract-gate dependency)."""
    tree = ast.parse(_STATUS_CMD_SRC)
    imported: set[str] = {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module == "loom.programs.read_model"
        for alias in node.names
    }
    assert imported <= READ_MODEL_ALLOWLIST, (
        f"Disallowed imports from loom.programs.read_model: {imported - READ_MODEL_ALLOWLIST}"
    )
