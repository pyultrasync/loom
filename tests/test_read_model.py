"""Unit tests for loom/programs/read_model.py.

SIMULATION matrix: read-model shared query layer — scenarios covering zero-run
programs, ghost (program_id=NULL) reruns, Plane degradation, missing battery
directory, and missing proof artifacts.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock

import httpx
import pytest
from sqlmodel import Session as DBSession

from loom.plan.edges import upsert_program_node
from loom.plane.schemas import PlaneAPIError
from loom.programs.read_model import (
    BatterySentinel,
    GhostRefireSentinel,
    PlaneSentinel,
    ProofSentinel,
    collect_ghost_reruns,
    get_plane_issue,
    get_program_nodes,
    read_battery_results,
    read_proof_artifacts,
)
from loom.storage import Run, RunStatus, init_db, make_engine

pytestmark = pytest.mark.unit


@pytest.fixture()
def engine(tmp_path):
    e = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(e)
    return e


# ── program with zero runs ─────────────────────────────────────────────────────

def test_get_program_nodes_zero_runs(engine):
    """SIMULATION: a program with no nodes returns an empty list."""
    with DBSession(engine) as s:
        result = get_program_nodes(s, "prog-no-runs")
    assert result == []


# ── ghost rerun (program_id IS NULL) ──────────────────────────────────────────

def test_null_program_id_returns_ghost_sentinel(engine):
    """SIMULATION: a run with program_id=NULL is returned as GhostRefireSentinel."""
    with DBSession(engine) as s:
        run = Run(user_id="u1", need="orphaned run", status=RunStatus.queued,
                  program_id=None)
        s.add(run)
        s.commit()
        rid = run.run_id

    with DBSession(engine) as s:
        ghosts = collect_ghost_reruns(s)

    assert len(ghosts) == 1
    g = ghosts[0]
    assert isinstance(g, GhostRefireSentinel)
    assert g.run_id == rid
    assert g.user_id == "u1"
    assert g.status == "queued"


def test_non_null_program_id_not_ghost(engine):
    """SIMULATION: runs with a program_id are excluded from ghost collection."""
    with DBSession(engine) as s:
        run = Run(user_id="u2", need="real run", status=RunStatus.done,
                  program_id="prog-1")
        s.add(run)
        s.commit()

    with DBSession(engine) as s:
        ghosts = collect_ghost_reruns(s)

    assert ghosts == []


# ── Plane degradation ─────────────────────────────────────────────────────────

def test_plane_connection_error_returns_sentinel():
    """SIMULATION: Plane unreachable (ConnectionError) → PlaneSentinel(status='unavailable')."""
    mock_client = MagicMock()
    mock_client.get_issue.side_effect = ConnectionError("refused")

    result = get_plane_issue(mock_client, "proj-1", "issue-1")

    assert isinstance(result, PlaneSentinel)
    assert result.status == "unavailable"


def test_plane_timeout_error_returns_sentinel():
    """SIMULATION: Plane times out (TimeoutError) → PlaneSentinel(status='unavailable')."""
    mock_client = MagicMock()
    mock_client.get_issue.side_effect = TimeoutError("timed out")

    result = get_plane_issue(mock_client, "proj-1", "issue-1")

    assert isinstance(result, PlaneSentinel)
    assert result.status == "unavailable"


def test_plane_httpx_connect_error_returns_sentinel():
    """SIMULATION: Plane raises httpx.ConnectError (not a builtin ConnectionError subclass) → PlaneSentinel."""
    mock_client = MagicMock()
    mock_client.get_issue.side_effect = httpx.ConnectError("connection refused")

    result = get_plane_issue(mock_client, "proj-1", "issue-1")

    assert isinstance(result, PlaneSentinel)
    assert result.status == "unavailable"


def test_plane_httpx_timeout_returns_sentinel():
    """SIMULATION: Plane raises httpx.ReadTimeout (not a builtin TimeoutError subclass) → PlaneSentinel."""
    mock_client = MagicMock()
    mock_client.get_issue.side_effect = httpx.ReadTimeout("timed out")

    result = get_plane_issue(mock_client, "proj-1", "issue-1")

    assert isinstance(result, PlaneSentinel)
    assert result.status == "unavailable"


def test_plane_api_error_503_returns_sentinel():
    """SIMULATION: Plane returns 503 (PlaneAPIError) → PlaneSentinel(status='unavailable')."""
    mock_client = MagicMock()
    mock_client.get_issue.side_effect = PlaneAPIError(503, "Service Unavailable")

    result = get_plane_issue(mock_client, "proj-1", "issue-1")

    assert isinstance(result, PlaneSentinel)
    assert result.status == "unavailable"


def test_plane_success_returns_value():
    """SIMULATION: Plane reachable → the raw PlaneIssue object is returned."""
    mock_client = MagicMock()
    fake_issue = object()
    mock_client.get_issue.return_value = fake_issue

    result = get_plane_issue(mock_client, "proj-1", "issue-1")

    assert result is fake_issue


# ── battery results ───────────────────────────────────────────────────────────

def test_missing_battery_directory_returns_sentinel(tmp_path):
    """SIMULATION: battery root doesn't exist → BatterySentinel(status='missing')."""
    result = read_battery_results(tmp_path / "no-such-battery", "prog-1")

    assert isinstance(result, BatterySentinel)
    assert result.status == "missing"


def test_missing_battery_ledger_returns_sentinel(tmp_path):
    """SIMULATION: battery dir exists but ledger file absent → BatterySentinel."""
    battery_root = tmp_path / "battery"
    (battery_root / "prog-1").mkdir(parents=True)

    result = read_battery_results(battery_root, "prog-1")

    assert isinstance(result, BatterySentinel)
    assert result.status == "missing"


def test_battery_results_parsed(tmp_path):
    """SIMULATION: valid red_status.jsonl entries are returned as BatteryResultRow list."""
    battery_root = tmp_path / "battery"
    prog_dir = battery_root / "prog-1"
    prog_dir.mkdir(parents=True)
    ledger = prog_dir / "red_status.jsonl"
    row = {"program_id": "prog-1", "scenario_id": "s1", "theme": "t1", "status": "green"}
    ledger.write_text(json.dumps(row) + "\n", encoding="utf-8")

    result = read_battery_results(battery_root, "prog-1")

    assert isinstance(result, list)
    assert len(result) == 1
    assert result[0].scenario_id == "s1"
    assert result[0].status == "green"


# ── proof artifacts ───────────────────────────────────────────────────────────

def test_missing_proof_directory_returns_sentinel(tmp_path):
    """SIMULATION: proof dir absent → ProofSentinel(status='absent')."""
    result = read_proof_artifacts(tmp_path / "no-such-proofs", "prog-1")

    assert isinstance(result, ProofSentinel)
    assert result.status == "absent"


def test_no_proof_files_returns_sentinel(tmp_path):
    """SIMULATION: proof dir exists but no matching PROOF-*.md files → ProofSentinel."""
    proof_dir = tmp_path / "integration"
    proof_dir.mkdir()

    result = read_proof_artifacts(proof_dir, "prog-1")

    assert isinstance(result, ProofSentinel)
    assert result.status == "absent"


def test_proof_artifacts_read(tmp_path):
    """SIMULATION: matching PROOF-<prog>-<date>.md files are returned as ProofArtifact list."""
    proof_dir = tmp_path / "integration"
    proof_dir.mkdir()
    f = proof_dir / "PROOF-prog-1-2026-08-13.md"
    f.write_text("# P49\n", encoding="utf-8")

    result = read_proof_artifacts(proof_dir, "prog-1")

    assert isinstance(result, list)
    assert len(result) == 1
    assert result[0].filename == "PROOF-prog-1-2026-08-13.md"
    assert "P49" in result[0].content


# ── program_nodes round-trip ──────────────────────────────────────────────────

def test_get_program_nodes_returns_rows(engine):
    """SIMULATION: upserted program nodes are readable via get_program_nodes."""
    with DBSession(engine) as s:
        upsert_program_node(
            s,
            program_id="prog-2",
            issue_id="issue-A",
            need="build feature",
            status="done",
            pr_url="https://github.com/x/y/pull/1",
        )

    with DBSession(engine) as s:
        rows = get_program_nodes(s, "prog-2")

    assert len(rows) == 1
    assert rows[0].issue_id == "issue-A"
    assert rows[0].status == "done"
