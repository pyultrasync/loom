"""repair-head-boundary-guard (DARK, REPAIR_HEAD_GUARD): a repair step (prepush repair or
ship red-check repair) that hands on a head different from the prior head must descend
from it, and its base..head diff may touch no forbidden or out-of-scope file; a refusal
emits one typed repair_head_guard_refused and the head is never pushed. Off, the steps
are byte-identical to today (no guard call, no git call, no event).

SIMULATION coverage: S1-7 (commit adoption / repair hand-on) and S1 step 12 (ship
red-check repair). Real git in tmp_path for the guard and the switch-on step cases; THE
prepush fakes (tests/fakes/prepush_gate.py) for the agent and run_lint seams; the
fake-head harness of tests/test_repair_steps_adopt_agent_commit.py for the off locks.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

import loom.core.graph as G
import loom.workspace.git as git_mod
from loom.config import config, reset_config
from loom.core import repair_head_guard as R
from loom.core import ship, ship_repair
from loom.core.contracts import PlanContract
from loom.core.events import (
    EventLedger,
    event_commit_adopted,
    event_repair_head_guard_refused,
    event_ship_red_repair_exhausted,
)
from loom.core.graph import GraphDeps
from loom.storage import init_db, make_engine
from loom.workspace.git import run_git
from loom.workspace.isolation import Workspace
from tests.fakes.prepush_gate import FakeRunLint, RecordingAgent

pytestmark = [pytest.mark.unit, pytest.mark.slow]


@pytest.fixture(autouse=True)
def _pin_check_commands_withheld_env_off(monkeypatch):
    """Pin CHECK_COMMANDS_WITHHELD_ENV off (it defaults on): these tests assert the host-env
    run_lint / import-smoke call shape and event counts of the switch-off path."""
    from loom.config import reset_config
    monkeypatch.setenv("CHECK_COMMANDS_WITHHELD_ENV", "false")
    reset_config()

_PREPUSH_SCRIPT = [(0, ""), (1, "red"), (0, ""), (0, "")]
_REF = {"project_id": "P", "issue_id": "I"}
_A_LINES = "".join(f"line{i}\n" for i in range(1, 8))


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("SHIP_PREPUSH_BATTERY_COMMANDS", "false")
    monkeypatch.delenv("FROZEN_FILES_GUARD", raising=False)
    monkeypatch.delenv("REPAIR_HEAD_GUARD", raising=False)
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "ckpt.sqlite"))
    reset_config()
    yield monkeypatch
    reset_config()


@pytest.fixture
def guard_on(env):
    env.setenv("REPAIR_HEAD_GUARD", "true")
    env.setattr(G, "_revert_forbidden", lambda *a, **k: [])
    reset_config()
    return env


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


class _Repo:
    """A real repo: `main` at base, branch loom/p1 one in-scope commit ahead (= prior)."""

    def __init__(self, root: Path, *, manifest: bool) -> None:
        self.path = root
        root.mkdir(parents=True)
        _git(root, "init", "-q", "-b", "main")
        _git(root, "config", "user.name", "Test Person")
        _git(root, "config", "user.email", "test@example.com")
        _write(root, "a.py", _A_LINES)
        _write(root, "keep.py", "frozen = 1\n")
        if manifest:
            _write(root, "pyproject.toml",
                   "[tool.ruff]\n[tool.pytest.ini_options]\ntestpaths=['tests']\n")
            for name in ("ruff", "pytest"):
                _write(root, f".venv/bin/{name}", "#!/bin/sh\nexit 0\n")
                (root / ".venv" / "bin" / name).chmod(0o755)
        self.base = _commit_all(root, "base")
        _git(root, "checkout", "-q", "-b", "loom/p1")
        _write(root, "a.py", _A_LINES.replace("line1\n", "line1 built\n"))
        self.prior = _commit_all(root, "build")

    def head(self) -> str:
        return _git(self.path, "rev-parse", "HEAD")


# Repair actions an agent performs inside the real repo (one per scenario).

def _loom_commits_forbidden(repo: Path) -> None:
    _write(repo, "keep.py", "frozen = 2\n")  # left uncommitted: loom's commit seam commits it


def _agent_commits_out_of_scope(repo: Path) -> None:
    _write(repo, "b.py", "extra = 1\n")
    _commit_all(repo, "agent: add b.py")


def _agent_rebases_onto_newer_main(repo: Path) -> None:
    _git(repo, "checkout", "-q", "main")
    _write(repo, "c.py", "main moved\n")
    _commit_all(repo, "main: newer")
    _git(repo, "checkout", "-q", "loom/p1")
    _git(repo, "rebase", "-q", "main")


def _agent_merges_side_branch(repo: Path) -> None:
    base = _git(repo, "rev-list", "--max-parents=0", "HEAD")
    _git(repo, "checkout", "-q", "-b", "side", base)
    _write(repo, "a.py", _A_LINES.replace("line7\n", "line7 side\n"))
    _commit_all(repo, "side: a.py")
    _git(repo, "checkout", "-q", "loom/p1")
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge side", "side")


def _agent_amends_repair_commit(repo: Path) -> None:
    _write(repo, "a.py", _A_LINES.replace("line1\n", "line1 built\n")
           .replace("line4\n", "line4 fixed\n"))
    _commit_all(repo, "repair")
    _write(repo, "a.py", _A_LINES.replace("line1\n", "line1 built\n")
           .replace("line4\n", "line4 fixed again\n"))
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "--amend", "-m", "repair (amended)")


class _ActingAgent(RecordingAgent):
    """THE RecordingAgent fake, plus one repair action performed in the real repo."""

    def __init__(self, repo: Path, action: Callable[[Path], None]) -> None:
        super().__init__()
        self._repo = repo
        self._action = action

    def __call__(self, workspace, prompt, *, model, **kwargs):
        self._action(self._repo)
        return super().__call__(workspace, prompt, model=model, **kwargs)


def _plan() -> PlanContract:
    return PlanContract(slug="p1", title="t", objective="o", allowed_files=["a.py"],
                        forbidden_files=["keep.py"])


def _real_deps(tmp_path: Path, repo: Path, action, *, script=None) -> GraphDeps:
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    return GraphDeps(
        plane=None, engine=engine,
        ledger=EventLedger(tmp_path / "events.jsonl", now=lambda: 0.0),
        run_agent=_ActingAgent(repo, action),
        run_lint=FakeRunLint(script),
        run_gate2=lambda w, c: (0, ""),
        head_sha=G._default_head_sha,
        commit_workspace=G._default_commit_workspace,
        commit_author=G._default_commit_author,
        sleep=lambda s: None, monotonic=lambda: 0.0, now=lambda: 0.0,
    )


def _state(repo: _Repo) -> dict:
    return {"run_id": "r1", "user_id": "u1", "base_shas": {"p1": repo.base}}


def _ws(repo: _Repo) -> Workspace:
    return Workspace(path=repo.path, branch="loom/p1", mode="worktree", lease_id="L1")


def _refusals(ledger: EventLedger) -> list[dict]:
    return [r for r in ledger.read() if r["kind"] == event_repair_head_guard_refused]


def _check(repo: _Repo, *, prior: str | None = None, base: str | None = None):
    return R.check_repair_head(
        str(repo.path), base_sha=repo.base if base is None else base,
        prior_sha=repo.prior if prior is None else prior, new_sha=repo.head(),
        allowed_files=["a.py"], forbidden_files=["keep.py"], run_git=run_git)


# ── the guard, direct ─────────────────────────────────────────────────

def test_guard_refuses_loom_commit_adding_forbidden_file(tmp_path, env):
    """S1-7: a commit on the prior head that touches a forbidden file is refused as
    repair_head_forbidden_file naming exactly that path."""
    repo = _Repo(tmp_path / "repo", manifest=False)
    _loom_commits_forbidden(repo.path)
    _commit_all(repo.path, "loom: repair")
    refusal = _check(repo)
    assert refusal is not None
    assert refusal.reason == R.REFUSED_FORBIDDEN
    assert refusal.paths == ("keep.py",)
    assert refusal.prior_sha == repo.prior
    assert refusal.new_sha == repo.head()
    assert "\n" not in refusal.detail


def test_guard_refuses_agent_commit_adding_out_of_scope_file(tmp_path, env):
    """S1-7: an agent commit adding a file outside the allowed set is refused as
    repair_head_out_of_scope_file."""
    repo = _Repo(tmp_path / "repo", manifest=False)
    _agent_commits_out_of_scope(repo.path)
    refusal = _check(repo)
    assert refusal is not None
    assert refusal.reason == R.REFUSED_OUT_OF_SCOPE
    assert refusal.paths == ("b.py",)


def test_guard_refuses_head_rebased_onto_newer_main(tmp_path, env):
    """S1-7: a head rebased onto a newer main no longer descends from the prior head —
    refused as repair_head_not_descendant (ancestry decides before the boundary)."""
    repo = _Repo(tmp_path / "repo", manifest=False)
    _agent_rebases_onto_newer_main(repo.path)
    refusal = _check(repo)
    assert refusal is not None
    assert refusal.reason == R.REFUSED_NOT_DESCENDANT


def test_guard_accepts_merge_commit_with_prior_parent(tmp_path, env):
    """S1-7: a merge commit whose first parent is the prior head and whose side changes
    only an allowed file is accepted."""
    repo = _Repo(tmp_path / "repo", manifest=False)
    _agent_merges_side_branch(repo.path)
    assert _check(repo) is None


def test_guard_accepts_amended_repair_commit(tmp_path, env):
    """S1-7: an amended repair commit whose parent is the prior head is accepted."""
    repo = _Repo(tmp_path / "repo", manifest=False)
    _agent_amends_repair_commit(repo.path)
    assert _git(repo.path, "rev-parse", "HEAD^") == repo.prior
    assert _check(repo) is None


def test_guard_unknown_prior_sha_fails_loud(tmp_path, env):
    """S1-7: an unknown prior sha (git exit other than 1) is a loud
    repair_head_ancestry_unverifiable refusal, never a silent pass."""
    repo = _Repo(tmp_path / "repo", manifest=False)
    _agent_commits_out_of_scope(repo.path)
    refusal = _check(repo, prior="0" * 40)
    assert refusal is not None
    assert refusal.reason == R.REFUSED_ANCESTRY_UNVERIFIABLE


def test_guard_missing_base_sha_fails_loud(tmp_path, env):
    """S1-7: no recorded base sha makes the boundary unreadable — refused loud."""
    repo = _Repo(tmp_path / "repo", manifest=False)
    _agent_amends_repair_commit(repo.path)
    refusal = _check(repo, base="")
    assert refusal is not None
    assert refusal.reason == R.REFUSED_BOUNDARY_UNREADABLE


# ── prepush repair step (switch on, real git) ─────────────────────────

def _prepush(tmp_path, action):
    repo = _Repo(tmp_path / "repo", manifest=True)
    deps = _real_deps(tmp_path, repo.path, action, script=list(_PREPUSH_SCRIPT))
    ok, sha, out, _logs = G._prepush_gate(deps, _state(repo), _ws(repo), _plan(), "p1", _REF)
    return repo, ok, sha, out, deps.ledger


@pytest.mark.parametrize(("action", "reason"), [
    (_loom_commits_forbidden, R.REFUSED_FORBIDDEN),
    (_agent_commits_out_of_scope, R.REFUSED_OUT_OF_SCOPE),
    (_agent_rebases_onto_newer_main, R.REFUSED_NOT_DESCENDANT),
])
def test_prepush_repair_head_refused(tmp_path, guard_on, action, reason):
    """S1-7: a prepush repair handing on a head that breaks ancestry or the boundary
    returns passed=False with no sha (never pushed) and emits exactly one
    repair_head_guard_refused carrying reason, stage, prior_sha and new_sha."""
    repo, ok, sha, out, ledger = _prepush(tmp_path, action)
    assert ok is False
    assert sha is None
    rows = _refusals(ledger)
    assert len(rows) == 1
    detail = rows[0]["detail"]
    assert detail["reason"] == reason
    assert detail["stage"] == "prepush_repair"
    assert detail["prior_sha"] == repo.prior
    assert detail["new_sha"] == repo.head()
    assert out == detail["detail"]


def test_unset_prepush_repair_head_refused(tmp_path, env):
    """S1-7: with REPAIR_HEAD_GUARD unset (default-on) a prepush repair handing on a
    head that adds a forbidden file is refused: passed=False, no sha, one refusal."""
    assert config().repair_head_guard is True
    env.setattr(G, "_revert_forbidden", lambda *a, **k: [])
    _repo, ok, sha, _out, ledger = _prepush(tmp_path, _loom_commits_forbidden)
    assert ok is False
    assert sha is None
    rows = _refusals(ledger)
    assert len(rows) == 1
    assert rows[0]["detail"]["reason"] == R.REFUSED_FORBIDDEN
    assert rows[0]["detail"]["stage"] == "prepush_repair"


@pytest.mark.parametrize("action", [_agent_merges_side_branch, _agent_amends_repair_commit])
def test_prepush_repair_head_accepted(tmp_path, guard_on, action):
    """S1-7: a merge commit or an amended commit on the prior head is handed on
    (passed, the new sha) and emits no refusal."""
    repo, ok, sha, _out, ledger = _prepush(tmp_path, action)
    assert ok is True
    assert sha == repo.head()
    assert sha != repo.prior
    assert _refusals(ledger) == []


# ── ship red-check repair round (switch on, real git) ─────────────────

def _red_round(tmp_path, action):
    repo = _Repo(tmp_path / "repo", manifest=False)
    deps = _real_deps(tmp_path, repo.path, action)
    out = G._ship_red_repair_round(
        deps, _state(repo), _ws(repo), _plan(), "p1", _REF, ship.CIBlocked("red"),
        prior_sha=repo.prior)
    return repo, out, deps.ledger


@pytest.mark.parametrize(("action", "reason"), [
    (_loom_commits_forbidden, R.REFUSED_FORBIDDEN),
    (_agent_commits_out_of_scope, R.REFUSED_OUT_OF_SCOPE),
    (_agent_rebases_onto_newer_main, R.REFUSED_NOT_DESCENDANT),
])
def test_red_repair_head_refused(tmp_path, guard_on, action, reason):
    """S1 step 12: a red-check repair handing on a refused head returns a None sha
    with the typed reason and emits one repair_head_guard_refused at ship_red_repair."""
    repo, out, ledger = _red_round(tmp_path, action)
    sha, got_reason, detail = out
    assert sha is None
    assert got_reason == reason
    rows = _refusals(ledger)
    assert len(rows) == 1
    assert rows[0]["detail"]["stage"] == "ship_red_repair"
    assert rows[0]["detail"]["prior_sha"] == repo.prior
    assert rows[0]["detail"]["new_sha"] == repo.head()
    assert detail == rows[0]["detail"]["detail"]


@pytest.mark.parametrize("action", [_agent_merges_side_branch, _agent_amends_repair_commit])
def test_red_repair_head_accepted(tmp_path, guard_on, action):
    """S1 step 12: a merge or amended commit on the red-checked head is returned for
    push with no refusal."""
    repo, out, ledger = _red_round(tmp_path, action)
    assert out == (repo.head(), "", "")
    assert _refusals(ledger) == []


def test_red_refusal_never_pushes(tmp_path, guard_on):
    """S1 step 12: through wait_green_with_repair, a refused red-check repair head is
    never pushed and the loop ends with ship_red_repair_exhausted carrying the typed
    repair_head_forbidden_file reason, re-raising CIBlocked."""
    repo = _Repo(tmp_path / "repo", manifest=False)
    deps = _real_deps(tmp_path, repo.path, _loom_commits_forbidden)
    state, ws, plan = _state(repo), _ws(repo), _plan()
    pushes: list[int] = []
    emitted: list[tuple[str, dict]] = []
    polls: list[str] = []

    def _wait(sha: str) -> None:
        polls.append(sha)
        if len(polls) == 1:
            raise ship.CIBlocked("red")

    with pytest.raises(ship.CIBlocked):
        ship_repair.wait_green_with_repair(
            repo.prior, wait=_wait,
            repair=lambda b: G._ship_red_repair_round(
                deps, state, ws, plan, "p1", _REF, b, prior_sha=repo.prior),
            push=lambda: pushes.append(1),
            emit=lambda kind, detail: emitted.append((kind, detail)),
            max_rounds=1)
    assert pushes == []
    exhausted = [d for k, d in emitted if k == event_ship_red_repair_exhausted]
    assert len(exhausted) == 1
    assert exhausted[0]["reason"] == R.REFUSED_FORBIDDEN


# ── switch-off inertness locks (fake heads, no real git) ──────────────

class _Heads:
    """THE head_sha seam: returns the current fake HEAD."""

    def __init__(self, sha: str) -> None:
        self.sha = sha

    def __call__(self, _path: str) -> str:
        return self.sha


class _CommittingAgent(RecordingAgent):
    """RecordingAgent that, when agent_commits, moves HEAD as if it ran `git commit`."""

    def __init__(self, heads: _Heads, *, agent_commits: bool) -> None:
        super().__init__()
        self._heads = heads
        self._agent_commits = agent_commits

    def __call__(self, workspace, prompt, *, model, **kwargs):
        if self._agent_commits:
            self._heads.sha = "agent-sha"
        return super().__call__(workspace, prompt, model=model, **kwargs)


def _commit_seam(heads: _Heads, *, loom_commits: bool):
    def _commit(_path: str, _message: str) -> bool:
        if loom_commits:
            heads.sha = "loom-sha"
            return True
        return False
    return _commit


def _fake_deps(tmp_path: Path, heads: _Heads, *, agent_commits: bool, loom_commits: bool,
               script=None) -> GraphDeps:
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    return GraphDeps(
        plane=None, engine=engine,
        ledger=EventLedger(tmp_path / "events.jsonl", now=lambda: 0.0),
        run_agent=_CommittingAgent(heads, agent_commits=agent_commits),
        run_lint=FakeRunLint(script),
        run_gate2=lambda w, c: (0, ""),
        head_sha=heads,
        commit_workspace=_commit_seam(heads, loom_commits=loom_commits),
        commit_author=lambda p, s: ("Agent Person", "agent@example.com"),
        sleep=lambda s: None, monotonic=lambda: 0.0, now=lambda: 0.0,
    )


def _fake_ws(root: Path, *, manifest: bool) -> Workspace:
    root.mkdir(parents=True, exist_ok=True)
    if manifest:
        (root / "pyproject.toml").write_text(
            "[tool.ruff]\n[tool.pytest.ini_options]\ntestpaths=['tests']\n")
        venv = root / ".venv" / "bin"
        venv.mkdir(parents=True, exist_ok=True)
        for name in ("ruff", "pytest"):
            (venv / name).write_text("#!/bin/sh\nexit 0\n")
            (venv / name).chmod(0o755)
    return Workspace(path=root, branch="loom/p1", mode="worktree", lease_id="L1")


@pytest.fixture
def guard_off(env):
    """Switch explicitly off; the guard raises if reached and every run_git call is recorded."""
    env.setenv("REPAIR_HEAD_GUARD", "false")
    reset_config()
    calls: list[list[str]] = []

    def _boom(*_a, **_k):
        raise AssertionError("repair-head guard reached with REPAIR_HEAD_GUARD off")

    def _recorder(args, *_a, **_k):
        calls.append(list(args))
        raise AssertionError(f"run_git reached with REPAIR_HEAD_GUARD off: {args}")

    env.setattr(R, "check_repair_head", _boom)
    env.setattr(git_mod, "run_git", _recorder)
    env.setattr(G, "_revert_forbidden", lambda *a, **k: [])
    return calls


def test_switch_off_prepush_agent_commit_unchanged(tmp_path, env, guard_off):
    """S1-7: with REPAIR_HEAD_GUARD explicitly off the prepush repair hands on the adopted agent
    head exactly as today — same return, same ledger kinds, no git call, no refusal."""
    assert config().repair_head_guard is False
    heads = _Heads("pre-sha")
    deps = _fake_deps(tmp_path, heads, agent_commits=True, loom_commits=False,
                      script=list(_PREPUSH_SCRIPT))
    ok, sha, _out, _logs = G._prepush_gate(
        deps, {"run_id": "r1", "user_id": "u1"}, _fake_ws(tmp_path / "wt", manifest=True),
        _plan(), "p1", _REF)
    assert (ok, sha) == (True, "agent-sha")
    kinds = [r["kind"] for r in deps.ledger.read()]
    assert kinds == ["prepush_gate_repair_iteration", event_commit_adopted]
    assert guard_off == []


def test_switch_off_red_round_loom_commit_unchanged(tmp_path, env, guard_off):
    """S1 step 12: with REPAIR_HEAD_GUARD explicitly off the red-check repair returns loom's
    head exactly as today — no git call and no refusal event."""
    heads = _Heads("red-sha")
    deps = _fake_deps(tmp_path, heads, agent_commits=False, loom_commits=True)
    out = G._ship_red_repair_round(
        deps, {"run_id": "r1", "user_id": "u1"}, _fake_ws(tmp_path / "wt", manifest=False),
        _plan(), "p1", _REF, ship.CIBlocked("red"), prior_sha="red-sha")
    assert out == ("loom-sha", "", "")
    assert guard_off == []
    assert _refusals(deps.ledger) == []


def test_knob_default_on_and_env_override(env):
    """S1-7: REPAIR_HEAD_GUARD unset = on (owner on-by-default rule 2026-11-16)."""
    assert config().repair_head_guard is True


@pytest.mark.parametrize(("value", "expected"), [
    ("", True), ("  ", True), ("true", True), ("on", True), ("1", True), ("TRUE", True),
    ("false", False), ("0", False), ("no", False), ("off", False), (" OFF ", False),
])
def test_knob_env_values(env, value, expected):
    """S1-7: blank = on; explicit false/0/no/off = off; explicit on values = on."""
    env.setenv("REPAIR_HEAD_GUARD", value)
    reset_config()
    assert config().repair_head_guard is expected
