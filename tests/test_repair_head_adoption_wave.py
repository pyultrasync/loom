"""repair-head-adoption-wave-tests: wave-level locks for the repair-head boundary guard
(REPAIR_HEAD_GUARD, run loom-b6095f78). Switch ON: a prepush repair that hands on an
acceptable new head (an amended repair commit, or a merge descending from the prior head,
touching only allowed files) is adopted, and that exact sha is what _wave_ship hands to
the CI wait. Switch OFF: the wave path's serialised events and git calls equal the
sequence recorded from the switch-off path at efb57b4 (the commit before the guard).

SIMULATION coverage: S1-7 (commit adoption / repair hand-on) and S1 step 12 (push + PR +
CI wait + merge). Real git in tmp_path (repo-local identity, CI-safe); THE fakes: GitHub
(tests/fakes/github.py) for the PR/CI/merge dialogue, prepush (tests/fakes/prepush_gate.py)
for the agent and run_lint seams. Git calls are recorded by a pass-through wrapper on the
loom.workspace.git.run_git seam (no subprocess patch). Normalised fields, exactly: the
base/prior/adopted shas -> <BASE>/<PRIOR>/<ADOPTED> and str(tmp_path) -> <TMP>; ts is
pinned by now=lambda: 0.0.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest
from sqlmodel import Session

import loom.core.graph as G
import loom.workspace.git as git_mod
from loom.config import config, reset_config
from loom.core.contracts import PlanContract
from loom.core.events import EventLedger, event_repair_head_guard_refused
from loom.core.graph import GraphDeps
from loom.storage import Run, RunStatus, init_db, make_engine
from tests.fakes.github import FakeGitHub
from tests.fakes.prepush_gate import FakeRunLint, RecordingAgent

pytestmark = [pytest.mark.unit, pytest.mark.slow]


@pytest.fixture(autouse=True)
def _pin_check_commands_withheld_env_off(monkeypatch):
    """Pin CHECK_COMMANDS_WITHHELD_ENV off (it defaults on): these tests assert the host-env
    run_lint / import-smoke call shape and event counts of the switch-off path."""
    from loom.config import reset_config
    monkeypatch.setenv("CHECK_COMMANDS_WITHHELD_ENV", "false")
    reset_config()

_REPO_URL = "https://github.com/o/r.git"
_A = "def f():\n    return 0\n\n\ndef g():\n    return 0\n"
_PREPUSH_SCRIPT = [(0, ""), (1, "red"), (0, ""), (0, "")]  # ruff, pytest red; repaired green

# Recorded from the switch-off wave path at efb57b4 (pre-guard) and re-verified identical
# at the guard's merge commit; never hand-edited.
_OFF_EVENTS = [
    ('{"detail": {"iteration": 1}, "kind": "prepush_gate_repair_iteration", '
     '"plan_slug": "p1", "run_id": "r1", "schema_version": 1, "ts": 0.0}'),
    ('{"detail": {"author_email": "test@example.com", "author_name": "Test Person", '
     '"prior_sha": "<PRIOR>", "sha": "<ADOPTED>", "stage": "prepush_repair"}, '
     '"kind": "commit_adopted", "plan_slug": "p1", "run_id": "r1", "schema_version": 1, '
     '"ts": 0.0}'),
]
_OFF_GIT = [
    ["-C", "<TMP>/repo", "diff", "--name-only", "<BASE>", "<PRIOR>"],
    ["-C", "<TMP>/repo", "diff", "<BASE>", "<PRIOR>"],
    ["-C", "<TMP>/repo", "show", "<BASE>:a.py"],
    ["-C", "<TMP>/repo", "rev-parse", "HEAD"],
    ["-C", "<TMP>/repo", "status", "--porcelain", "--untracked-files=all"],
    ["-C", "<TMP>/repo", "status", "--porcelain"],
    ["-C", "<TMP>/repo", "rev-parse", "HEAD"],
    ["-C", "<TMP>/repo", "log", "-1", "--format=%an%x00%ae", "<ADOPTED>"],
]
_OFF_GH = [
    ("POST", "/repos/o/r/pulls"),
    ("GET", "/repos/o/r/commits/<ADOPTED>/check-runs"),
    ("PUT", "/repos/o/r/pulls/101/merge"),
]


@pytest.fixture
def env(monkeypatch, tmp_path):
    for name in ("REPAIR_HEAD_GUARD", "SHIP_PREPUSH_BATTERY_COMMANDS",
                 "FROZEN_FILES_GUARD", "SHIP_ADOPT_OPEN_PR", "SHIP_RETRY_REUSE_PR",
                 "MERGE_POLICY", "SHIP_EVIDENCE_POPULATE", "NAMED_DELIVERABLE_GUARD",
                 "SHIP_ZERO_CHECKS_GRACE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SHIP_EVIDENCE_POPULATE", "false")
    for name in ("SHIP_RED_CHECK_LOG_TAIL", "SHIP_CI_WAIT_PUSHED_HEAD",
                 "SHIP_ADOPT_OPEN_PR", "SHIP_ZERO_CHECKS_GRACE"):
        monkeypatch.setenv(name, "false")
    monkeypatch.setenv("SHIP_PREPUSH_BATTERY_COMMANDS", "false")
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "ckpt.sqlite"))
    reset_config()
    yield monkeypatch
    reset_config()


# ── real-git repo harness (test-side only) ────────────────────────────

def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


def _write(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _commit_all(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _make_repo(root: Path) -> tuple[str, str]:
    """`main` at base; branch loom/p1 one in-scope commit ahead (= prior). Returns
    (base, prior). Identity is repo-local so CI (no global identity) can commit."""
    root.mkdir(parents=True)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.name", "Test Person")
    _git(root, "config", "user.email", "test@example.com")
    _write(root, "a.py", _A)
    _write(root, "keep.py", "frozen = 1\n")
    _write(root, "pyproject.toml",
           "[tool.ruff]\n[tool.pytest.ini_options]\ntestpaths=['tests']\n")
    for name in ("ruff", "pytest"):
        _write(root, f".venv/bin/{name}", "#!/bin/sh\nexit 0\n")
        (root / ".venv" / "bin" / name).chmod(0o755)
    base = _commit_all(root, "base")
    _git(root, "checkout", "-q", "-b", "loom/p1")
    _write(root, "a.py", _A.replace("return 0", "return 1", 1))
    return base, _commit_all(root, "build")


def _agent_amends_repair_commit(repo: Path) -> None:
    _write(repo, "a.py", _A.replace("return 0", "return 2", 1))
    _commit_all(repo, "repair")
    _write(repo, "a.py", _A.replace("return 0", "return 3", 1))
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "--amend", "-m", "repair (amended)")


def _agent_merges_side_branch(repo: Path) -> None:
    base = _git(repo, "rev-list", "--max-parents=0", "HEAD")
    _git(repo, "checkout", "-q", "-b", "side", base)
    _write(repo, "a.py", "def f():\n    return 0\n\n\ndef g():\n    return 9\n")
    _commit_all(repo, "side: g")
    _git(repo, "checkout", "-q", "loom/p1")
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge side", "side")


class _ActingAgent(RecordingAgent):
    """THE RecordingAgent fake, plus one repair action in the real repo; the resulting
    head's checks are scripted green on THE GitHub fake."""

    def __init__(self, repo: Path, action: Callable[[Path], None], gh: FakeGitHub) -> None:
        super().__init__()
        self._repo, self._action, self._gh = repo, action, gh

    def __call__(self, workspace, prompt, *, model, **kwargs):
        self._action(self._repo)
        self._gh.set_checks(_git(self._repo, "rev-parse", "HEAD"), ("completed", "success"))
        return super().__call__(workspace, prompt, model=model, **kwargs)


def _run_wave(tmp_path: Path, env, action: Callable[[Path], None]) -> dict:
    repo = tmp_path / "repo"
    base, prior = _make_repo(repo)
    gh = FakeGitHub()
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    with Session(engine) as session:
        session.add(Run(run_id="r1", user_id="u1", need="build", repo_url=_REPO_URL,
                        status=RunStatus.running))
        session.commit()
    env.setattr(G, "_issue_state_name", lambda deps, pid, iid: "Approved")
    transitions: list[tuple[str, str]] = []
    env.setattr(G, "_pl_transition",
                lambda deps, pid, iid, frm, to: transitions.append((frm, to)))
    git_calls: list[list[str]] = []
    real_run_git = git_mod.run_git

    def _recording_run_git(args, *a, **k):
        git_calls.append(list(args))
        return real_run_git(args, *a, **k)

    env.setattr(git_mod, "run_git", _recording_run_git)
    pushes: list[str] = []
    ledger_path = tmp_path / "events.jsonl"
    deps = GraphDeps(
        plane=None, engine=engine, ledger=EventLedger(ledger_path, now=lambda: 0.0),
        run_agent=_ActingAgent(repo, action, gh), run_lint=FakeRunLint(list(_PREPUSH_SCRIPT)),
        run_gate2=lambda w, c: (0, ""),
        push=lambda lease, url, token, **kw: pushes.append(lease["branch"]),
        ship_token=lambda u: "", github_transport=gh.transport,
        head_sha=G._default_head_sha, commit_workspace=G._default_commit_workspace,
        commit_author=G._default_commit_author,
        sleep=lambda s: None, monotonic=lambda: 0.0, now=lambda: 0.0,
    )
    state = {
        "waves": [["p1"]], "wave_index": 0, "failed_plans": [], "shipped": [],
        "plane_refs": {"p1": {"project_id": "P", "issue_id": "I"}},
        "plan_contracts": {"p1": PlanContract(
            slug="p1", title="t", objective="o", allowed_files=["a.py"],
            forbidden_files=["keep.py"]).model_dump()},
        "worktree_paths": {"p1": {"path": str(repo), "branch": "loom/p1",
                                  "mode": "worktree", "lease_id": "L1"}},
        "base_shas": {"p1": base}, "commit_shas": {"p1": prior},
        "run_id": "r1", "user_id": "u1", "repo_url": _REPO_URL,
    }
    result = G._wave_ship(deps, state)
    return {"repo": repo, "base": base, "prior": prior, "adopted": _git(repo, "rev-parse", "HEAD"),
            "result": result, "gh": gh, "pushes": pushes, "transitions": transitions,
            "git_calls": git_calls, "ledger": deps.ledger,
            "event_lines": ledger_path.read_text().splitlines()}


def _normalise(run: dict, text: str, tmp_path: Path) -> str:
    for raw, token in ((run["base"], "<BASE>"), (run["prior"], "<PRIOR>"),
                       (run["adopted"], "<ADOPTED>"), (str(tmp_path), "<TMP>")):
        text = text.replace(raw, token)
    return text


@pytest.mark.parametrize("action", [_agent_amends_repair_commit, _agent_merges_side_branch])
def test_switch_on_adopted_repair_head_reaches_ci_wait(tmp_path, env, action):
    """S1-7 / S1 step 12: REPAIR_HEAD_GUARD on, the prepush repair hands on an acceptable
    new head (amended commit / merge descending from prior); the guard runs and accepts
    it, and that exact sha is the one the CI wait polls, then ships and merges."""
    env.setenv("REPAIR_HEAD_GUARD", "true")
    reset_config()
    assert config().repair_head_guard is True
    run = _run_wave(tmp_path, env, action)
    adopted, prior, gh = run["adopted"], run["prior"], run["gh"]
    assert adopted != prior
    assert _git(run["repo"], "rev-parse", "HEAD^1") == prior  # descends from prior
    polled = [p for m, p in gh.requests if m == "GET" and p.endswith("/check-runs")]
    assert polled == [f"/repos/o/r/commits/{adopted}/check-runs"]
    assert run["result"]["commit_shas"]["p1"] == adopted
    assert run["result"]["shipped"] == ["p1"] and run["result"]["failed_plans"] == []
    assert run["pushes"] == ["loom/p1"]
    assert gh.merged == [101]
    assert run["transitions"] == [("Approved", "Shipped")]
    ancestry = [c for c in run["git_calls"] if c[2:4] == ["merge-base", "--is-ancestor"]]
    assert ancestry == [["-C", str(run["repo"]), "merge-base", "--is-ancestor", prior, adopted]]
    assert [r for r in run["ledger"].read() if r["kind"] == event_repair_head_guard_refused] == []


def test_switch_off_wave_path_matches_recorded_baseline(tmp_path, env):
    """S1-7 / S1 step 12: REPAIR_HEAD_GUARD explicitly off, the same wave's serialised events (byte
    for byte after the documented normalisation), git calls and GitHub dialogue equal the
    sequence recorded from the pre-guard switch-off path."""
    env.setenv("REPAIR_HEAD_GUARD", "false")
    reset_config()
    assert config().repair_head_guard is False
    run = _run_wave(tmp_path, env, _agent_amends_repair_commit)
    assert [_normalise(run, ln, tmp_path) for ln in run["event_lines"]] == _OFF_EVENTS
    assert [json.loads(_normalise(run, json.dumps(c), tmp_path))
            for c in run["git_calls"]] == _OFF_GIT
    assert [(m, _normalise(run, p, tmp_path)) for m, p in run["gh"].requests] == _OFF_GH
    assert run["result"]["commit_shas"]["p1"] == run["adopted"]
    assert run["result"]["shipped"] == ["p1"]
    assert run["pushes"] == ["loom/p1"]
    assert run["gh"].merged == [101]
