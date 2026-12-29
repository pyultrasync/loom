"""B22 Layer 1: loom/core/mechcheck.py mechanical scope check + its merge into
wave_review's drift report (docs/SECOND-GATE-SPEC.md §1).

The mechanical check compares the diff's changed-file set (git diff --name-only
--no-renames <base_sha> UNIONED with untracked files) against the plan's EXACT
allowed/forbidden sets and verifies promised-test presence; any VIOLATION forces
the drift severity to major regardless of the model reviewer's verdict — a
model-reported clean cannot mask a mechanical violation.

Hermetic: real git in tmpdirs (test doctrine), a run_agent seam scripted by
model, a real tmp sqlite engine + EventLedger, a recording Plane double,
_pl_transition monkeypatched to a no-op.
SIMULATION: B22 (mechanical violation check; §1 Layer 1).
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlmodel import Session

import loom.core.graph as G
from loom.config import reset_config
from loom.core import mechcheck
from loom.core.contracts import PlanContract
from loom.core.events import EventLedger
from loom.core.graph import GraphDeps, _wave_review
from loom.core.transports import AgentResult, TokenUsage
from loom.storage import Run, RunStatus, init_db, make_engine
from loom.workspace.git import run_git

pytestmark = pytest.mark.unit

SLUG = "p1"


def _git(path: Path, *args: str):
    return run_git(["-C", str(path), *args])


def _init_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q")
    _git(path, "config", "user.email", "t@t")
    _git(path, "config", "user.name", "t")


def _commit(path: Path, message: str) -> str:
    _git(path, "add", "-A")
    _git(path, "-c", "user.email=t@t", "-c", "user.name=t",
         "commit", "-q", "-m", message)
    return _git(path, "rev-parse", "HEAD").stdout.strip()


# -- mechcheck.check -- pure mechanical verdicts over real git --


@pytest.mark.slow
def test_clean_diff_has_no_findings(tmp_path):
    """B22: a diff touching only an allowed file is ok — no forbidden hit, no
    out-of-scope, no missing test, no violation."""
    wt = tmp_path / "wt"
    _init_repo(wt)
    (wt / "a.py").write_text("x = 1\n")
    base = _commit(wt, "base")
    (wt / "a.py").write_text("x = 2\n")
    _commit(wt, "edit")
    report = mechcheck.check(str(wt), base, ["a.py"], ["cfg.py"], [], run_git)
    assert report.forbidden_hits == []
    assert report.out_of_scope == []
    assert report.missing_tests == []
    assert report.has_violation is False


@pytest.mark.slow
def test_forbidden_edit_is_violation(tmp_path):
    """B22: a changed path in forbidden_files is a VIOLATION (has_violation)."""
    wt = tmp_path / "wt"
    _init_repo(wt)
    (wt / "a.py").write_text("x = 1\n")
    (wt / "cfg.py").write_text("y = 1\n")
    base = _commit(wt, "base")
    (wt / "cfg.py").write_text("y = 2\n")
    _commit(wt, "touch forbidden")
    report = mechcheck.check(str(wt), base, ["a.py"], ["cfg.py"], [], run_git)
    assert report.forbidden_hits == ["cfg.py"]
    assert report.has_violation is True


@pytest.mark.slow
def test_out_of_scope_is_warn_not_violation(tmp_path):
    """B22: a changed path in neither allowed nor forbidden is OUT_OF_SCOPE — a
    warn only; it does NOT force major (that is Layer 2's threshold)."""
    wt = tmp_path / "wt"
    _init_repo(wt)
    (wt / "a.py").write_text("x = 1\n")
    base = _commit(wt, "base")
    (wt / "stray.py").write_text("z = 1\n")
    _commit(wt, "stray")
    report = mechcheck.check(str(wt), base, ["a.py"], ["cfg.py"], [], run_git)
    assert report.out_of_scope == ["stray.py"]
    assert report.forbidden_hits == []
    assert report.has_violation is False


@pytest.mark.slow
def test_untracked_file_is_counted(tmp_path):
    """B22 (F-B28-1): git diff never lists untracked files — mechcheck unions the
    porcelain untracked set so a forbidden untracked file is still caught."""
    wt = tmp_path / "wt"
    _init_repo(wt)
    (wt / "a.py").write_text("x = 1\n")
    base = _commit(wt, "base")
    (wt / "cfg.py").write_text("loose\n")  # untracked, never committed
    report = mechcheck.check(str(wt), base, ["a.py"], ["cfg.py"], [], run_git)
    assert report.forbidden_hits == ["cfg.py"]
    assert report.has_violation is True


@pytest.mark.slow
def test_missing_or_empty_promised_test_is_violation(tmp_path):
    """B22: every promised test path must exist and be non-empty — an absent or
    empty test file is a VIOLATION."""
    wt = tmp_path / "wt"
    _init_repo(wt)
    (wt / "a.py").write_text("x = 1\n")
    (wt / "tests").mkdir()
    (wt / "tests" / "test_present.py").write_text("def test_ok():\n    assert True\n")
    (wt / "tests" / "test_empty.py").write_text("")
    base = _commit(wt, "base")
    report = mechcheck.check(
        str(wt), base, ["a.py"], [],
        ["tests/test_present.py", "tests/test_empty.py", "tests/test_absent.py"],
        run_git)
    assert report.missing_tests == ["tests/test_absent.py", "tests/test_empty.py"]
    assert report.has_violation is True


@pytest.mark.slow
def test_promised_file_and_test_name_is_judged_by_file_part(tmp_path):
    """B22: a `path::test` promised name is judged by its file part."""
    wt = tmp_path / "wt"
    _init_repo(wt)
    (wt / "a.py").write_text("x = 1\n")
    (wt / "tests").mkdir()
    (wt / "tests" / "test_present.py").write_text("def test_ok():\n    assert True\n")
    (wt / "tests" / "test_empty.py").write_text("")
    base = _commit(wt, "base")

    report = mechcheck.check(
        str(wt), base, ["a.py"], [],
        ["tests/test_present.py::test_ok",
         "tests/test_present.py::TestX::test_y[a::b]"],
        run_git)
    assert report.missing_tests == []
    assert report.has_violation is False

    report = mechcheck.check(
        str(wt), base, ["a.py"], [], ["tests/test_absent.py::test_ok"], run_git)
    assert report.missing_tests == ["tests/test_absent.py::test_ok"]
    assert report.has_violation is True

    report = mechcheck.check(
        str(wt), base, ["a.py"], [], ["tests/test_empty.py::test_ok"], run_git)
    assert report.missing_tests == ["tests/test_empty.py::test_ok"]
    assert report.has_violation is True


# -- forced_severity -- the invariant, pure --


def test_violation_forces_major_over_clean():
    """B22 §0 invariant: a mechcheck VIOLATION forces severity to major even when
    the model reviewer returned clean — a diff cannot be rationalized away."""
    report = mechcheck.MechReport(forbidden_hits=["cfg.py"])
    assert report.has_violation is True
    assert mechcheck.forced_severity(report, "clean") == "major"
    assert mechcheck.forced_severity(report, "warn") == "major"


def test_no_violation_leaves_model_severity_untouched():
    """B22: with no mechanical violation the model reviewer's severity stands —
    forced_severity is a floor, never an override."""
    report = mechcheck.MechReport(out_of_scope=["stray.py"])
    assert report.has_violation is False
    assert mechcheck.forced_severity(report, "clean") == "clean"
    assert mechcheck.forced_severity(report, "warn") == "warn"


# -- merge into _wave_review --


def _verdict(severity, violations=(), suspicion=False) -> AgentResult:
    body = json.dumps({"severity": severity, "violations": list(violations),
                       "suspicion": suspicion})
    return AgentResult(text=body, usage=TokenUsage(input_tokens=1, output_tokens=1),
                       is_error=False)


class ScriptAgent:
    def __init__(self, scripts) -> None:
        self.scripts = {m: list(v) for m, v in scripts.items()}
        self.calls: list[str] = []

    def __call__(self, workspace, prompt, *, model, **kwargs) -> AgentResult:
        self.calls.append(model)
        q = self.scripts.get(model)
        if q:
            return q.pop(0)
        return _verdict("clean")


class RecordingPlane:
    def __init__(self) -> None:
        self.comments: list[tuple[str, str]] = []

    def create_comment(self, project_id, issue_id, comment_html):
        self.comments.append((issue_id, comment_html))
        return SimpleNamespace(id="c1")


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("REVIEWER_MODEL", "rev-cheap")
    monkeypatch.setenv("REVIEWER_ESCALATION_MODEL", "rev-strong")
    reset_config()
    monkeypatch.setattr(G, "_pl_transition", lambda *a, **k: None)
    yield monkeypatch
    reset_config()


def _seed_run(root: Path):
    engine = make_engine(f"sqlite:///{root / 'loom.db'}")
    init_db(engine)
    with Session(engine) as session:
        session.add(Run(run_id="r1", user_id="u1", need="n",
                        repo_url="https://x/y", status=RunStatus.running))
        session.commit()
    return engine


def _deps(engine, agent, root):
    return GraphDeps(plane=RecordingPlane(), engine=engine, run_agent=agent,
                     run_gate2=lambda workspace, contract: (0, ""),
                     ledger=EventLedger(root / "events.jsonl", now=lambda: 1.0),
                     sleep=lambda s: None, monotonic=lambda: 0.0, now=lambda: 0.0)


@pytest.mark.slow
def test_wave_review_forbidden_edit_forces_major_and_escalates(tmp_path, env):
    """B22: the model returns clean, but a forbidden-file edit makes mechcheck
    force major — so wave_review escalates (a clean first pass alone would NOT) and
    the drift report carries the VIOLATION. A model clean cannot mask the diff."""
    root = tmp_path
    engine = _seed_run(root)
    wt = root / "wt" / SLUG
    _init_repo(wt)
    (wt / "a.py").write_text("x = 1\n")
    (wt / "cfg.py").write_text("y = 1\n")
    base = _commit(wt, "base")
    (wt / "cfg.py").write_text("y = 2\n")   # edit a FORBIDDEN file
    _commit(wt, "touch forbidden")
    plan = PlanContract(slug=SLUG, title="t", objective="o",
                        allowed_files=["a.py"], forbidden_files=["cfg.py"])
    agent = ScriptAgent({"rev-cheap": [_verdict("clean")],
                         "rev-strong": [_verdict("clean")]})
    deps = _deps(engine, agent, root)
    state = {
        "user_id": "u1", "run_id": "r1", "waves": [[SLUG]], "wave_index": 0,
        "failed_plans": [],
        "plane_refs": {SLUG: {"project_id": "P", "issue_id": "I"}},
        "worktree_paths": {SLUG: {"path": str(wt), "branch": f"loom/{SLUG}",
                                  "mode": "worktree", "lease_id": "L1"}},
        "plan_contracts": {SLUG: plan.model_dump()},
        "base_shas": {SLUG: base},
        "log": [],
    }
    delta = _wave_review(deps, state)
    assert agent.calls == ["rev-cheap", "rev-strong"]   # forced major escalates
    report = delta["drift_reports"][SLUG]
    assert "VIOLATION" in report and "cfg.py" in report


def test_wave_review_skips_mechcheck_without_contract(tmp_path, env):
    """B22 fail-soft: absent plan_contracts/base_shas (the pre-B22 state shape)
    skips the mechanical check entirely — a clean first pass stays a single call,
    no forced major, no crash on a non-git workspace."""
    root = tmp_path
    engine = _seed_run(root)
    wt = root / "wt" / SLUG
    wt.mkdir(parents=True)   # NOT a git repo
    agent = ScriptAgent({"rev-cheap": [_verdict("clean")]})
    deps = _deps(engine, agent, root)
    state = {
        "user_id": "u1", "run_id": "r1", "waves": [[SLUG]], "wave_index": 0,
        "failed_plans": [],
        "plane_refs": {SLUG: {"project_id": "P", "issue_id": "I"}},
        "worktree_paths": {SLUG: {"path": str(wt), "branch": f"loom/{SLUG}",
                                  "mode": "worktree", "lease_id": "L1"}},
        "log": [],
    }
    _wave_review(deps, state)
    assert agent.calls == ["rev-cheap"]   # no escalation, mechcheck skipped
