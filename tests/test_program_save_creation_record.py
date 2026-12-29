"""program-save-durable-creation-record — persist_plan always
writes persist-record-<slug>.json (atomic tmp + os.replace) naming the board project id as
soon as it exists, then each issue id keyed by its plan index as soon as it is created, so a
save that fails part way leaves exactly what was made.
Hermetic: THE FakePlane + the real LocalBoard over in-tmpdir SQLite, zero network.
SIMULATION nearest matrix row: scenario 5 (wave/DAG composition — the program-planner
substrate).
"""

from __future__ import annotations

import json

import pytest

from loom import config as config_mod
from loom.core.events import (
    event_program_save_record_write_failed,
    event_program_save_record_written,
)
from loom.local_board import LocalBoard
from loom.plan import persist
from loom.plan.contracts import IssueSpec, ProgramBrief, ProgramPlan
from loom.plan.persist import creation_record_path, persist_plan
from loom.plane.schemas import PlaneAPIError
from loom.storage import init_db, make_engine
from tests.fakes.plane import FakePlane

pytestmark = pytest.mark.unit

_SLUG = "rec-prog"
_REPO = "https://example.com/o/r"


@pytest.fixture(autouse=True)
def _knobs(tmp_path, monkeypatch):
    for name in ("PROGRAM_SINGLE_OWNER", "PROGRAM_IDENTIFIER_UNIQUE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "checkpoints.sqlite"))
    config_mod.reset_config()
    yield
    config_mod.reset_config()


def _engine(path):
    eng = make_engine(f"sqlite:///{path}")
    init_db(eng)
    return eng


@pytest.fixture
def engine(tmp_path):
    return _engine(tmp_path / "p.db")


def _issue(title: str) -> IssueSpec:
    return IssueSpec(
        title=title, need="need text", complexity="standard", model_hint="opus",
        priority="high", labels=[], acceptance=["a1"], estimate_pts=1, scope_tag="s",
    )


def _plan(m: int) -> ProgramPlan:
    brief = ProgramBrief(goal="Record the save",
                         config_answers={"program": _SLUG, "repo": _REPO})
    return ProgramPlan(brief=brief, issues=[_issue(f"issue-{i}") for i in range(m)],
                       edges=[(0, 1)])


class _SpyMixin:
    """Counts create_issue calls, records every returned id and the created project id,
    and raises PlaneAPIError(500) on call number fail_at+1 (None = never)."""

    def _spy_init(self, fail_at: int | None) -> None:
        self.fail_at = fail_at
        self.calls = 0
        self.returned: list[str] = []
        self.project_ids: list[str] = []

    def create_project(self, payload):
        project = super().create_project(payload)
        self.project_ids.append(project.id)
        return project

    def create_issue(self, project_id, payload):
        self.calls += 1
        if self.fail_at is not None and self.calls == self.fail_at + 1:
            raise PlaneAPIError(500, json.dumps({"error": "boom"}))
        created = super().create_issue(project_id, payload)
        self.returned.append(created.id)
        return created


class _FailingPlane(_SpyMixin, FakePlane):
    def __init__(self, fail_at: int | None = None) -> None:
        super().__init__()
        self._spy_init(fail_at)


class _FailingLocal(_SpyMixin, LocalBoard):
    def __init__(self, engine, fail_at: int | None = None) -> None:
        super().__init__(engine)
        self._spy_init(fail_at)


def _of(recs: list[dict], kind: str) -> list[dict]:
    return [r for r in recs if r.get("kind") == kind]


def _read_record() -> dict:
    return json.loads(creation_record_path(_SLUG).read_text())


def _assert_partial_record(board, recs: list[dict]) -> None:
    rec = _read_record()
    assert rec["program_id"] == board.project_ids[0]
    assert rec["planned_issues"] == 4
    assert set(rec["issues"]) == {"0", "1"}
    assert [rec["issues"][k]["issue_id"] for k in ("0", "1")] == board.returned
    assert rec["issues"]["0"]["title"] == "issue-0"
    written = _of(recs, event_program_save_record_written)
    assert len(written) == 3
    assert [w["stage"] for w in written] == ["project", "issue", "issue"]
    assert _of(recs, event_program_save_record_write_failed) == []


def test_partial_failure_plane_record_names_created(engine):
    """SIMULATION 5: a FakePlane save failing at issue 3 of 4 leaves a record naming the
    project and exactly the two issues that were created."""
    board = _FailingPlane(fail_at=2)
    recs: list[dict] = []
    with pytest.raises(PlaneAPIError):
        persist_plan(_plan(4), board, engine, ledger=recs.append)
    _assert_partial_record(board, recs)


def test_partial_failure_local_board_record_names_created(engine):
    """SIMULATION 5: the same N-of-M record on the real LocalBoard backend."""
    board = _FailingLocal(engine, fail_at=2)
    recs: list[dict] = []
    with pytest.raises(PlaneAPIError):
        persist_plan(_plan(4), board, engine, ledger=recs.append)
    _assert_partial_record(board, recs)


def test_full_success_record_matches_result(engine):
    """SIMULATION 5: a completed save's record maps every plan index to its issue id."""
    result = persist_plan(_plan(3), FakePlane(), engine)
    rec = _read_record()
    assert rec["program_id"] == result.program_id
    assert {k: v["issue_id"] for k, v in rec["issues"].items()} == {
        str(i): result.issue_ids[i] for i in range(3)}


def test_write_failure_emits_typed_event(monkeypatch, engine):
    """SIMULATION 5: a record write OSError is a typed event and never aborts the save."""

    def _boom(*_a, **_k):
        raise OSError("disk")

    monkeypatch.setattr(persist.os, "replace", _boom)
    recs: list[dict] = []
    result = persist_plan(_plan(3), FakePlane(), engine, ledger=recs.append)
    assert len(result.issue_ids) == 3
    failed = _of(recs, event_program_save_record_write_failed)
    assert len(failed) == 4  # 1 project + 3 issues
    assert all("OSError" in f["error"] for f in failed)
    assert _of(recs, event_program_save_record_written) == []
    assert not creation_record_path(_SLUG).exists()


def test_old_setting_off_still_writes_record(monkeypatch, engine):
    """SIMULATION 5: a leftover PROGRAM_SAVE_CREATION_RECORD off value is ignored — a failed
    save still leaves the record naming what was made."""
    monkeypatch.setenv("PROGRAM_SAVE_RETRY_ADOPT", "false")
    monkeypatch.setenv("PROGRAM_SAVE_CREATION_RECORD", "false")
    config_mod.reset_config()
    board = _FailingPlane(fail_at=2)
    recs: list[dict] = []
    with pytest.raises(PlaneAPIError):
        persist_plan(_plan(4), board, engine, ledger=recs.append)
    _assert_partial_record(board, recs)
