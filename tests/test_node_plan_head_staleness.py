"""node-plan-head-staleness-report — persist_plan records the repo head each node's plan
was made against (issue_plan_head), and with NODE_PLAN_HEAD_STALENESS=report a program
node's launch ledgers exactly one typed staleness verdict or miss before create_run,
never altering the launch.

Hermetic: in-tmpdir SQLite + recorded PlaneClient fixtures replayed through
httpx.MockTransport, an injected read_git fake, and real git only in tmpdirs.
SIMULATION matrix: E-NPHS-1..E-NPHS-9.
"""

from __future__ import annotations

import subprocess
import uuid
from pathlib import Path

import pytest
from sqlmodel import Session

from loom.config import Config, reset_config
from loom.core.events import (
    EventLedger,
    event_node_plan_head_staleness,
    event_node_plan_head_staleness_miss,
)
from loom.plan.contracts import DeclaredConstraints, ProgramBrief, ProgramPlan, RunBrief
from loom.plan.edges import (
    get_issue_plan_head,
    set_issue_declared_constraints,
    set_issue_plan_head,
    set_program_source,
)
from loom.plan.execute_bindings import runner_launch
from loom.plan.persist import persist_plan
from loom.storage import RunStatus, init_db, make_engine
from loom.workspace.git import GitError
from tests.test_node_constraints_on_run_brief import _ISSUE_IDS, _client, _spec

pytestmark = pytest.mark.unit

_PLAN_HEAD = "a" * 40
_CURRENT = "b" * 40


def _now() -> float:
    return 0.0


@pytest.fixture
def engine(tmp_path):
    e = make_engine(f"sqlite:///{tmp_path}/nphs.db")
    init_db(e)
    return e


def _knob(monkeypatch, value: str | None) -> None:
    if value is None:
        monkeypatch.delenv("NODE_PLAN_HEAD_STALENESS", raising=False)
    else:
        monkeypatch.setenv("NODE_PLAN_HEAD_STALENESS", value)
    reset_config()


def _plan(planned_against_commit: str = "") -> ProgramPlan:
    return ProgramPlan(
        brief=ProgramBrief(goal="Ship the widget", config_answers={"program": "widget-program"}),
        issues=[_spec("first issue"), _spec("second issue")],
        edges=[(0, 1)],
        planned_against_commit=planned_against_commit,
    )


def _seed(engine, *, plan_head: str | None = _PLAN_HEAD, row: bool = True,
          census: list | None = None, checkout: str = "") -> tuple[str, str]:
    program_id, issue_id = uuid.uuid4().hex, uuid.uuid4().hex
    with Session(engine) as s:
        set_program_source(
            s, program_id=program_id, repo="",
            brief_json=ProgramBrief(
                goal="g", config_answers={"program": "p", "checkout": checkout},
            ).model_dump_json(),
        )
        set_issue_declared_constraints(
            s, program_id=program_id, issue_id=issue_id,
            constraints=DeclaredConstraints(
                file_census=["loom/a.py", "loom/b.py"] if census is None else census),
        )
        if row:
            set_issue_plan_head(s, program_id=program_id, issue_id=issue_id, plan_head=plan_head)
    return program_id, issue_id


class _FakeGit:
    """Recording read_git fake: answers by the git subcommand, or raises."""

    def __init__(self, answers: dict):
        self.answers = answers
        self.calls: list[tuple[Path, list[str]]] = []

    def __call__(self, checkout: Path, args: list[str]) -> str:
        self.calls.append((checkout, list(args)))
        answer = self.answers[args[0]]
        if isinstance(answer, Exception):
            raise answer
        return answer


class _Launcher:
    """runner_launch with every seam injected; records create_run's kwargs."""

    def __init__(self, engine, program_id: str, tmp_path: Path, read_git=None):
        self.ledger = EventLedger(tmp_path / "events.jsonl", now=lambda: 0.0)
        self.created: list[dict] = []
        self.launch = runner_launch(
            engine, None,
            user_id="u",
            repo_url="https://github.com/acme/widget",
            now=_now,
            program_id=program_id,
            poll_status=lambda _r: RunStatus.done,
            sleep=lambda _s: None,
            run_brief=RunBrief(program="p"),
            create_run=self._create_run,
            emit_prefix=lambda _r: None,
            emit_constraints_undeclared=lambda _i: None,
            staleness_ledger=self.ledger,
            staleness_read_git=read_git,
        )

    def _create_run(self, _engine, _runner, **kwargs):
        self.created.append(kwargs)
        return "fixed-run-id"

    def events(self, kind: str) -> list[dict]:
        return [e for e in self.ledger.read() if e["kind"] == kind]


def test_persist_records_plan_head_for_every_node(engine):
    """E-NPHS-1: persist_plan of a plan with a recorded head writes that head for
    BOTH nodes (not only nodes with declared constraints)."""
    result = persist_plan(_plan(_PLAN_HEAD), _client(), engine)
    with Session(engine) as s:
        for issue_id in _ISSUE_IDS:
            assert get_issue_plan_head(s, result.program_id, issue_id).plan_head == _PLAN_HEAD


def test_persist_without_head_is_explicit_none_distinct_from_absent(engine):
    """E-NPHS-2: the default '' head persists as rows with plan_head None (explicit
    none), while an unpersisted issue id has no row (absent)."""
    result = persist_plan(_plan(), _client(), engine)
    with Session(engine) as s:
        for issue_id in _ISSUE_IDS:
            row = get_issue_plan_head(s, result.program_id, issue_id)
            assert row is not None
            assert row.plan_head is None
        assert get_issue_plan_head(s, result.program_id, uuid.uuid4().hex) is None


def test_report_stale_suspect_launch_unchanged(engine, tmp_path, monkeypatch):
    """E-NPHS-3: report mode with a declared file changed ledgers exactly one
    stale-suspect verdict carrying both heads and the exact changed file, no miss; the
    create_run kwargs and LaunchOutcome equal a knob-off launch."""
    program_id, issue_id = _seed(engine, checkout=str(tmp_path))
    fake = _FakeGit({"rev-parse": _CURRENT, "diff": "loom/a.py\nloom/ab.py\nother.py"})

    _knob(monkeypatch, "report")
    on = _Launcher(engine, program_id, tmp_path / "on", read_git=fake)
    out_on = on.launch(issue_id, "node", "<p>need</p>")

    [event] = on.events(event_node_plan_head_staleness)
    detail = event["detail"]
    assert detail["verdict"] == "stale-suspect"
    assert detail["plan_head"] == _PLAN_HEAD
    assert detail["current_head"] == _CURRENT
    assert detail["changed_declared_files"] == ["loom/a.py"]
    assert detail["program_id"] == program_id and detail["issue_id"] == issue_id
    assert on.events(event_node_plan_head_staleness_miss) == []
    assert fake.calls[1][1] == ["diff", "--name-only", _PLAN_HEAD, _CURRENT, "--",
                                "loom/a.py", "loom/b.py"]

    _knob(monkeypatch, None)
    off = _Launcher(engine, program_id, tmp_path / "off", read_git=fake)
    out_off = off.launch(issue_id, "node", "<p>need</p>")
    assert on.created == off.created
    assert out_on == out_off


def test_report_fresh_when_declared_files_unchanged(engine, tmp_path, monkeypatch):
    """E-NPHS-4: an empty diff over the declared files yields one 'fresh' verdict
    carrying both heads."""
    program_id, issue_id = _seed(engine, checkout=str(tmp_path))
    _knob(monkeypatch, "report")
    launcher = _Launcher(engine, program_id, tmp_path,
                         read_git=_FakeGit({"rev-parse": _CURRENT, "diff": ""}))
    launcher.launch(issue_id, "node", "<p>need</p>")

    [event] = launcher.events(event_node_plan_head_staleness)
    assert event["detail"]["verdict"] == "fresh"
    assert event["detail"]["plan_head"] == _PLAN_HEAD
    assert event["detail"]["current_head"] == _CURRENT
    assert event["detail"]["changed_declared_files"] == []


def test_report_unknown_for_explicit_none_head(engine, tmp_path, monkeypatch):
    """E-NPHS-5: an explicit-none plan head yields one 'unknown' verdict with reason
    plan_head_none; the launch still succeeds with create_run called once."""
    program_id, issue_id = _seed(engine, plan_head=None, checkout=str(tmp_path))
    _knob(monkeypatch, "report")
    launcher = _Launcher(engine, program_id, tmp_path,
                         read_git=_FakeGit({"rev-parse": _CURRENT}))
    out = launcher.launch(issue_id, "node", "<p>need</p>")

    [event] = launcher.events(event_node_plan_head_staleness)
    assert event["detail"]["verdict"] == "unknown"
    assert event["detail"]["reason"] == "plan_head_none"
    assert out.success is True
    assert len(launcher.created) == 1


@pytest.mark.parametrize(("answer", "reason"), [
    (GitError(["rev-parse"], 128, "fatal"), "current_head_read_failed"),
    ("", "current_head_empty"),
])
def test_report_head_read_misses(engine, tmp_path, monkeypatch, answer, reason):
    """E-NPHS-6: a failing or empty current-head read ledgers one typed miss with its
    reason and no verdict; the launch never raises and succeeds."""
    program_id, issue_id = _seed(engine, checkout=str(tmp_path))
    _knob(monkeypatch, "report")
    launcher = _Launcher(engine, program_id, tmp_path,
                         read_git=_FakeGit({"rev-parse": answer}))
    out = launcher.launch(issue_id, "node", "<p>need</p>")

    [miss] = launcher.events(event_node_plan_head_staleness_miss)
    assert miss["detail"]["reason"] == reason
    assert launcher.events(event_node_plan_head_staleness) == []
    assert out.success is True


def test_knob_off_is_inert(engine, tmp_path, monkeypatch):
    """E-NPHS-7: regression lock — knob unset means zero staleness events of either
    kind, zero git calls, and the setting reads 'off'."""
    program_id, issue_id = _seed(engine, checkout=str(tmp_path))
    _knob(monkeypatch, None)
    fake = _FakeGit({"rev-parse": _CURRENT, "diff": "loom/a.py"})
    launcher = _Launcher(engine, program_id, tmp_path, read_git=fake)
    out = launcher.launch(issue_id, "node", "<p>need</p>")

    assert launcher.ledger.read() == []
    assert fake.calls == []
    assert Config().node_plan_head_staleness == "off"
    assert out.success is True


def test_unrecognized_mode_is_a_miss(engine, tmp_path, monkeypatch):
    """E-NPHS-8: knob 'block' is not a mode — one unrecognized_mode miss, no verdict,
    no git call, and the launch is unchanged."""
    program_id, issue_id = _seed(engine, checkout=str(tmp_path))
    _knob(monkeypatch, "block")
    fake = _FakeGit({"rev-parse": _CURRENT, "diff": "loom/a.py"})
    launcher = _Launcher(engine, program_id, tmp_path, read_git=fake)
    out = launcher.launch(issue_id, "node", "<p>need</p>")

    [miss] = launcher.events(event_node_plan_head_staleness_miss)
    assert miss["detail"]["reason"] == "unrecognized_mode"
    assert miss["detail"]["mode"] == "block"
    assert launcher.events(event_node_plan_head_staleness) == []
    assert fake.calls == []
    assert out.success is True
    assert len(launcher.created) == 1


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout.strip()


def test_real_git_stale_suspect(engine, tmp_path, monkeypatch):
    """E-NPHS-9: real git in a tmpdir through the default reader — a second commit
    touching a declared file yields 'stale-suspect' naming exactly that file."""
    repo = tmp_path / "checkout"
    (repo / "loom").mkdir(parents=True)
    _git(repo, "init", "-q")
    (repo / "loom" / "a.py").write_text("a = 1\n")
    (repo / "loom" / "b.py").write_text("b = 1\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "one")
    first = _git(repo, "rev-parse", "HEAD")
    (repo / "loom" / "a.py").write_text("a = 2\n")
    _git(repo, "commit", "-q", "-am", "two")
    second = _git(repo, "rev-parse", "HEAD")

    program_id, issue_id = _seed(engine, plan_head=first, checkout=str(repo))
    _knob(monkeypatch, "report")
    launcher = _Launcher(engine, program_id, tmp_path, read_git=None)
    launcher.launch(issue_id, "node", "<p>need</p>")

    [event] = launcher.events(event_node_plan_head_staleness)
    assert event["detail"]["verdict"] == "stale-suspect"
    assert event["detail"]["plan_head"] == first
    assert event["detail"]["current_head"] == second
    assert event["detail"]["changed_declared_files"] == ["loom/a.py"]
