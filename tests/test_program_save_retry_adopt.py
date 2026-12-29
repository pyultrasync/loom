"""program-save-retry-adopts-local — with PROGRAM_SAVE_RETRY_ADOPT on, a retried persist_plan
reads persist-record-<slug>.json left by a save that failed part way, adopts the recorded board
project + issues BY ID (verified on the board), and creates only the missing ones, so a retry
never leaves a duplicate project. Knob off is byte-identical to today.
Hermetic: THE FakePlane + the real LocalBoard over in-tmpdir SQLite, zero network.
SIMULATION nearest matrix row: scenario 5 (wave/DAG composition — the program-planner
substrate).
"""

from __future__ import annotations

import json

import pytest
from sqlmodel import Session, select

from loom import config as config_mod
from loom.core.events import (
    event_program_save_retry_adopt_refused,
    event_program_save_retry_adopt_skipped,
    event_program_save_retry_adopted,
)
from loom.local_board import LocalBoard, LocalBoardIssue
from loom.plan import __main__ as plan_main
from loom.plan.contracts import IssueSpec, ProgramBrief, ProgramPlan
from loom.plan.persist import RecordedSaveRefused, persist_plan
from loom.plane.schemas import PlaneAPIError
from loom.storage import init_db, make_engine
from tests.fakes.plane import FakePlane

pytestmark = pytest.mark.unit

_SLUG = "adopt-prog"
_REPO = "https://example.com/o/r"


@pytest.fixture(autouse=True)
def _knobs(tmp_path, monkeypatch):
    for name in ("PROGRAM_SAVE_RETRY_ADOPT",
                 "PROGRAM_SINGLE_OWNER", "PROGRAM_IDENTIFIER_UNIQUE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "checkpoints.sqlite"))
    config_mod.reset_config()
    yield
    config_mod.reset_config()


@pytest.fixture
def engine(tmp_path):
    eng = make_engine(f"sqlite:///{tmp_path / 'p.db'}")
    init_db(eng)
    return eng


def _knob_on(monkeypatch) -> None:
    monkeypatch.setenv("PROGRAM_SAVE_RETRY_ADOPT", "true")
    config_mod.reset_config()


def _issue(title: str) -> IssueSpec:
    return IssueSpec(
        title=title, need="need text", complexity="standard", model_hint="opus",
        priority="high", labels=[], acceptance=["a1"], estimate_pts=1, scope_tag="s",
    )


def _plan(n: int = 4, *, repo: str = _REPO) -> ProgramPlan:
    brief = ProgramBrief(goal="Adopt the save",
                         config_answers={"program": _SLUG, "repo": repo})
    return ProgramPlan(brief=brief, issues=[_issue(f"issue-{i}") for i in range(n)],
                       edges=[(0, 1), (2, 3)])


class _SpyMixin:
    """Counts create_project/create_issue calls, records every created project id and
    returned issue id, and raises PlaneAPIError(500) on create_issue call number fail_at+1
    (None = never)."""

    def _spy_init(self, fail_at: int | None) -> None:
        self.fail_at = fail_at
        self.calls = 0
        self.project_calls = 0
        self.returned: list[str] = []
        self.project_ids: list[str] = []

    def create_project(self, payload):
        self.project_calls += 1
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


def _partial_then_retry(board, engine) -> tuple[list[str], object, list[dict]]:
    """First save fails at issue 3 of 4; the SAME board then retries cleanly."""
    with pytest.raises(PlaneAPIError):
        persist_plan(_plan(), board, engine, ledger=[].append)
    first = list(board.returned)
    board.fail_at = None
    recs: list[dict] = []
    result = persist_plan(_plan(), board, engine, ledger=recs.append)
    return first, result, recs


def _assert_adopted(board, first: list[str], result, recs: list[dict]) -> None:
    assert len(board.project_ids) == 1
    assert result.program_id == board.project_ids[0]
    assert len(first) == 2
    assert result.issue_ids[:2] == first
    assert len(set(result.issue_ids)) == 4
    assert result.edges_created == 2
    adopted = _of(recs, event_program_save_retry_adopted)
    assert len(adopted) == 1
    assert set(adopted[0]["adopted_issues"]) == {"0", "1"}
    assert adopted[0]["missing_indexes"] == [2, 3]


def test_knob_default_on(monkeypatch):
    """SIMULATION 5: the reader is default-on; blank/true is on, false/0/no/off (any case,
    padded) is off."""
    assert config_mod.Config().program_save_retry_adopt is True
    for raw, want in (("", True), ("true", True), ("TRUE", True), ("false", False),
                      ("0", False), ("no", False), ("off", False), (" OFF ", False)):
        monkeypatch.setenv("PROGRAM_SAVE_RETRY_ADOPT", raw)
        assert config_mod.Config().program_save_retry_adopt is want, raw


def test_unset_knob_retry_adopts_recorded(engine):
    """SIMULATION 5: with PROGRAM_SAVE_RETRY_ADOPT unset a retry after a part-way failure
    adopts the recorded project + 2 issues and creates only the 2 missing ones."""
    board = _FailingPlane(fail_at=2)
    first, result, recs = _partial_then_retry(board, engine)
    _assert_adopted(board, first, result, recs)


def test_local_retry_adopts_recorded(monkeypatch, engine):
    """SIMULATION 5: on the real LocalBoard a retry after a part-way failure adopts the
    recorded project + 2 issues and creates only the 2 missing ones."""
    _knob_on(monkeypatch)
    board = _FailingLocal(engine, fail_at=2)
    first, result, recs = _partial_then_retry(board, engine)
    _assert_adopted(board, first, result, recs)
    with Session(engine) as session:
        rows = session.exec(select(LocalBoardIssue).where(
            LocalBoardIssue.project_id == result.program_id)).all()
    assert len(rows) == 4


def test_plane_retry_adopts_recorded(monkeypatch, engine):
    """SIMULATION 5: the same adoption on THE FakePlane — one project, 4 distinct issues."""
    _knob_on(monkeypatch)
    board = _FailingPlane(fail_at=2)
    first, result, recs = _partial_then_retry(board, engine)
    _assert_adopted(board, first, result, recs)
    assert len(board._projects) == 1
    assert len(board._issues[result.program_id]) == 4


@pytest.mark.parametrize("backend", ["local", "plane"])
def test_fresh_save_unchanged_knob_on(monkeypatch, engine, backend):
    """SIMULATION 5: knob on with no record is today's create path plus one typed
    skipped(no_record) event."""
    _knob_on(monkeypatch)
    board = _FailingLocal(engine) if backend == "local" else _FailingPlane()
    recs: list[dict] = []
    result = persist_plan(_plan(), board, engine, ledger=recs.append)
    skipped = _of(recs, event_program_save_retry_adopt_skipped)
    assert len(skipped) == 1
    assert skipped[0]["reason"] == "no_record"
    assert _of(recs, event_program_save_retry_adopted) == []
    assert len(set(result.issue_ids)) == 4
    assert result.edges_created == 2
    assert len(board.project_ids) == 1


def test_completed_save_skips(monkeypatch, engine):
    """SIMULATION 5: a record whose project already has its ProgramSource row (the save
    completed) is skipped with reason save_completed, never adopted. No repo address, so
    own-project adoption does not short-circuit the second save."""
    _knob_on(monkeypatch)
    board = _FailingPlane()
    persist_plan(_plan(repo=""), board, engine)
    recs: list[dict] = []
    persist_plan(_plan(repo=""), board, engine, ledger=recs.append)
    skipped = _of(recs, event_program_save_retry_adopt_skipped)
    assert len(skipped) == 1
    assert skipped[0]["reason"] == "save_completed"
    assert skipped[0]["program_id"] == board.project_ids[0]
    assert _of(recs, event_program_save_retry_adopted) == []


def _fail_part_way(board, engine) -> str:
    """First save fails at issue 3 of 4 with the knob on; returns the recorded project id."""
    with pytest.raises(PlaneAPIError):
        persist_plan(_plan(), board, engine, ledger=[].append)
    board.fail_at = None
    return board.project_ids[0]


def _adopt_events(recs: list[dict]) -> list[dict]:
    return [r for r in recs if str(r.get("kind", "")).startswith("program_save_retry_adopt")]


@pytest.mark.parametrize("backend", ["local", "plane"])
def test_recorded_project_gone_refuses(monkeypatch, engine, backend):
    """SIMULATION 5: a recorded project the board no longer holds refuses the retry loudly
    (typed refused event) and never creates a replacement project."""
    _knob_on(monkeypatch)
    board = _FailingLocal(engine, fail_at=2) if backend == "local" else _FailingPlane(fail_at=2)
    pid = _fail_part_way(board, engine)
    board.delete_project(pid)
    before = board.project_calls
    recs: list[dict] = []
    with pytest.raises(RecordedSaveRefused) as info:
        persist_plan(_plan(), board, engine, ledger=recs.append)
    assert info.value.reason == "project_absent"
    assert info.value.program_id == pid
    refused = _of(recs, event_program_save_retry_adopt_refused)
    assert len(refused) == 1
    assert refused[0]["reason"] == "project_absent"
    assert board.project_calls == before


def test_recorded_issue_gone_refuses(monkeypatch, engine):
    """SIMULATION 5: a recorded issue the board no longer holds refuses the retry with
    reason issue_absent and no new project."""
    _knob_on(monkeypatch)
    board = _FailingPlane(fail_at=2)
    pid = _fail_part_way(board, engine)
    gone = board.returned[1]
    del board._issues[pid][gone]
    before = board.project_calls
    recs: list[dict] = []
    with pytest.raises(RecordedSaveRefused) as info:
        persist_plan(_plan(), board, engine, ledger=recs.append)
    assert info.value.reason == "issue_absent"
    refused = _of(recs, event_program_save_retry_adopt_refused)
    assert len(refused) == 1
    assert refused[0]["reason"] == "issue_absent"
    assert refused[0]["index"] == 1
    assert refused[0]["issue_id"] == gone
    assert board.project_calls == before


def test_record_plan_mismatch_refuses(monkeypatch, engine):
    """SIMULATION 5: a record that disagrees with the retried plan (issue-0 title) refuses
    with reason record_plan_mismatch and no new project."""
    _knob_on(monkeypatch)
    board = _FailingPlane(fail_at=2)
    _fail_part_way(board, engine)
    changed = _plan()
    changed.issues[0] = _issue("issue-0-renamed")
    before = board.project_calls
    recs: list[dict] = []
    with pytest.raises(RecordedSaveRefused) as info:
        persist_plan(changed, board, engine, ledger=recs.append)
    assert info.value.reason == "record_plan_mismatch"
    refused = _of(recs, event_program_save_retry_adopt_refused)
    assert len(refused) == 1
    assert refused[0]["reason"] == "record_plan_mismatch"
    assert board.project_calls == before


@pytest.mark.parametrize("backend", ["local", "plane"])
def test_knob_off_retry_regression_lock(monkeypatch, engine, backend):
    """SIMULATION 5: knob off, a part-way failure + retry is today's behavior exactly — a
    second project is created and no program_save_retry_adopt_* event fires."""
    monkeypatch.setenv("PROGRAM_SAVE_RETRY_ADOPT", "false")
    config_mod.reset_config()
    board = _FailingLocal(engine, fail_at=2) if backend == "local" else _FailingPlane(fail_at=2)
    recs: list[dict] = []
    with pytest.raises(PlaneAPIError):
        persist_plan(_plan(), board, engine, ledger=recs.append)
    board.fail_at = None
    result = persist_plan(_plan(), board, engine, ledger=recs.append)
    assert len(board.project_ids) == 2
    assert result.program_id == board.project_ids[1]
    assert _adopt_events(recs) == []


class _RecordingLedger:
    def __init__(self) -> None:
        self.rows: list[dict] = []

    def append(self, **row) -> None:
        self.rows.append(row)


def test_cli_refusal_exit_1(monkeypatch, engine, tmp_path, capsys):
    """SIMULATION 5: the CLI save path turns a RecordedSaveRefused into one stderr line and
    exit 1 (no traceback), with the typed refused event on the durable ledger."""
    _knob_on(monkeypatch)
    board = _FailingPlane(fail_at=2)
    pid = _fail_part_way(board, engine)
    board.delete_project(pid)
    ledger = _RecordingLedger()
    code = plan_main._save_to_board(_plan(), board, engine, ledger, _SLUG,
                                    artifact=tmp_path / "approved.json", command="persist")
    assert code == 1
    assert "refused (project_absent)" in capsys.readouterr().err
    kinds = [r["kind"] for r in ledger.rows]
    assert kinds.count(event_program_save_retry_adopt_refused) == 1
