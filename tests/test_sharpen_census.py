"""sharpen-census-discovery-constraint - the one-shot Plane issue sharpener patches
the census-bearing issue's description and is idempotent.

SIMULATION nearest matrix row: scenario 5 (program/wave composition) - the refire
reads issue.description_html (executor.execute_program), so sharpening that text is
what the next refire consumes. Hermetic: THE Plane fake, no live API.
SIMULATION E14: main() resolves BOARD_BACKEND through the one resolver - local
writes loom's own board and never builds a Plane client, blank defaults to Plane,
an unknown value is a typed refusal (exit 1), never a silent Plane fallback.
"""
from __future__ import annotations

import pytest

import loom.plan.sharpen_census as S
from loom.config import reset_config
from loom.core.events import (
    EventLedger,
    event_board_backend_refused,
    event_board_backend_resolved,
)
from loom.local_board import LocalBoard
from loom.plan.sharpen_census import (
    CENSUS_DISCOVERY_MARKER,
    main,
    sharpen_description,
    sharpen_issue,
)
from loom.plane.schemas import IssueCreate, ProjectCreate
from loom.storage import init_db, make_engine
from tests.fakes.plane import FakePlane

pytestmark = pytest.mark.unit


def _seed_issue(fake, body):
    project = fake.create_project(ProjectCreate(name="Sema Probe", identifier="SEMA"))
    issue = fake.create_issue(project.id, IssueCreate(name="issue-1", description_html=body))
    return project.id, issue.id


def test_sharpen_description_is_pure_and_idempotent():
    once = sharpen_description("<p>CALLER CENSUS: grep for compute_pl callers.</p>")
    assert CENSUS_DISCOVERY_MARKER in once
    assert sharpen_description(once) == once


def test_sharpen_issue_patches_then_noops():
    fake = FakePlane()
    project_id, issue_id = _seed_issue(fake, "<p>CALLER CENSUS: grep compute_pl.</p>")
    assert sharpen_issue(fake, project_id, issue_id) is True
    after = fake.get_issue(project_id, issue_id).description_html
    assert CENSUS_DISCOVERY_MARKER in after
    assert sharpen_issue(fake, project_id, issue_id) is False
    assert fake.get_issue(project_id, issue_id).description_html == after


def _env(monkeypatch, tmp_path, backend):
    monkeypatch.setattr(S, "load_env", lambda: None)
    monkeypatch.setenv("BOARD_BACKEND", backend)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'loom.db'}")
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "ck.sqlite"))
    reset_config()


def _tripwire(monkeypatch):
    calls = []

    def fn(*args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError("PlaneClient must not be constructed")

    monkeypatch.setattr(S, "PlaneClient", fn)
    return calls


def _kind(rows, kind):
    return [r for r in rows if r["kind"] == kind]


def test_main_local_board_never_builds_plane_client(monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path, "local")
    tripwire = _tripwire(monkeypatch)
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    board = LocalBoard(engine)
    project = board.create_project(ProjectCreate(name="Sema Probe", identifier="SEMA"))
    issue = board.create_issue(project.id, IssueCreate(
        name="issue-1", description_html="<p>CALLER CENSUS: grep compute_pl.</p>"))
    assert main(["--program", project.id, "--issue", issue.id]) == 0
    after = LocalBoard(engine).get_issue(project.id, issue.id).description_html
    assert CENSUS_DISCOVERY_MARKER in after
    assert tripwire == []
    resolved = _kind(EventLedger(tmp_path / "events.jsonl").read(),
                     event_board_backend_resolved)
    assert len(resolved) == 1
    assert resolved[0]["detail"]["value"] == "local"


def test_main_explicit_plane_board_uses_plane_client(monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path, "plane")
    fake = FakePlane()
    project_id, issue_id = _seed_issue(fake, "<p>CALLER CENSUS: grep compute_pl.</p>")
    built = []
    monkeypatch.setattr(S, "PlaneClient", lambda: built.append(1) or fake)
    assert main(["--program", project_id, "--issue", issue_id]) == 0
    assert built == [1]
    assert CENSUS_DISCOVERY_MARKER in fake.get_issue(project_id, issue_id).description_html
    resolved = _kind(EventLedger(tmp_path / "events.jsonl").read(),
                     event_board_backend_resolved)
    assert len(resolved) == 1
    assert resolved[0]["detail"] == {"value": "plane", "source": "operator"}
    assert not (tmp_path / "loom.db").exists()


def test_main_unknown_board_backend_refuses(monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path, "bogus")
    tripwire = _tripwire(monkeypatch)
    assert main(["--program", "p", "--issue", "i"]) == 1
    assert tripwire == []
    rows = EventLedger(tmp_path / "events.jsonl").read()
    assert len(_kind(rows, event_board_backend_refused)) == 1
    assert _kind(rows, event_board_backend_resolved) == []
