"""repair-steps-adopt-agent-commit: the prepush repair loop and the ship red-check repair
round adopt an agent-made commit (HEAD moved off the pre-repair baseline while loom's
commit seam committed nothing) exactly like the build and review steps — one typed
`commit_adopted` event, and the adopted head is handed on to ship.

SIMULATION coverage: S1-7 (commit adoption) and S1 step 12 (ship red-check repair).
Hermetic: THE prepush fakes (tests/fakes/prepush_gate.py), the head_sha/commit seams,
a real sqlite engine, injected clocks, no real git, no network.
"""

from __future__ import annotations

from pathlib import Path

import pytest

import loom.core.graph as G
from loom.config import reset_config
from loom.core import ship, ship_repair
from loom.core.contracts import PlanContract
from loom.core.events import EventLedger, event_commit_adopted
from loom.core.graph import GraphDeps
from loom.storage import init_db, make_engine
from loom.workspace.isolation import Workspace
from tests.fakes.prepush_gate import FakeRunLint, RecordingAgent

pytestmark = pytest.mark.unit

_PREPUSH_SCRIPT = [(0, ""), (1, "red"), (0, ""), (0, "")]


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.delenv("SHIP_PREPUSH_BATTERY_COMMANDS", raising=False)
    monkeypatch.delenv("FROZEN_FILES_GUARD", raising=False)
    # Adoption-only scope: pin the default-on repair-head guard off.
    monkeypatch.setenv("REPAIR_HEAD_GUARD", "false")
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "ckpt.sqlite"))
    monkeypatch.setattr(G, "_revert_forbidden", lambda *a, **k: [])
    reset_config()
    yield monkeypatch
    reset_config()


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


def _deps(tmp_path: Path, heads: _Heads, *, agent_commits: bool, loom_commits: bool,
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


def _adopted(ledger: EventLedger) -> list[dict]:
    return [r for r in ledger.read() if r["kind"] == event_commit_adopted]


def _plan() -> PlanContract:
    return PlanContract(slug="p1", title="t", objective="o", allowed_files=["a.py"])


def _ws(root: Path, *, manifest: bool) -> Workspace:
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


def _prepush(tmp_path, *, agent_commits: bool, loom_commits: bool):
    heads = _Heads("pre-sha")
    deps = _deps(tmp_path, heads, agent_commits=agent_commits, loom_commits=loom_commits,
                 script=list(_PREPUSH_SCRIPT))
    ok, sha, _out, _logs = G._prepush_gate(
        deps, {"run_id": "r1", "user_id": "u1"}, _ws(tmp_path / "wt", manifest=True),
        _plan(), "p1", {"project_id": "P", "issue_id": "I"})
    return ok, sha, deps.ledger


def _red_round(tmp_path, *, agent_commits: bool, loom_commits: bool):
    heads = _Heads("red-sha")
    deps = _deps(tmp_path, heads, agent_commits=agent_commits, loom_commits=loom_commits)
    out = G._ship_red_repair_round(
        deps, {"run_id": "r1", "user_id": "u1"}, _ws(tmp_path / "wt", manifest=False),
        _plan(), "p1", {"project_id": "P", "issue_id": "I"}, ship.CIBlocked("red"),
        prior_sha="red-sha")
    return out, deps.ledger


# ── prepush repair loop ───────────────────────────────────────────────

def test_prepush_repair_adopts_agent_commit(tmp_path, env):
    """S1-7: the prepush repair agent commits itself and loom commits nothing → the
    agent's HEAD is adopted and handed on, with exactly one commit_adopted event."""
    ok, sha, ledger = _prepush(tmp_path, agent_commits=True, loom_commits=False)
    assert ok is True
    assert sha == "agent-sha"
    rows = _adopted(ledger)
    assert len(rows) == 1
    detail = rows[0]["detail"]
    assert detail["sha"] == "agent-sha"
    assert detail["prior_sha"] == "pre-sha"
    assert detail["stage"] == "prepush_repair"
    assert detail["author_name"] == "Agent Person"


def test_prepush_repair_loom_commit_no_adoption(tmp_path, env):
    """S1-7: loom's commit seam makes the commit → its head ships, no adoption event."""
    ok, sha, ledger = _prepush(tmp_path, agent_commits=False, loom_commits=True)
    assert ok is True
    assert sha == "loom-sha"
    assert _adopted(ledger) == []


def test_prepush_repair_no_change_no_adoption(tmp_path, env):
    """S1-7: neither loom nor the agent commits → passed, no repaired sha (the prior
    head is handed on) and no adoption event."""
    ok, sha, ledger = _prepush(tmp_path, agent_commits=False, loom_commits=False)
    assert ok is True
    assert sha is None
    assert _adopted(ledger) == []


# ── ship red-check repair round ───────────────────────────────────────

def test_red_repair_adopts_agent_commit(tmp_path, env):
    """S1 step 12: an agent-made commit off the red-checked head is adopted and
    returned for push, with one commit_adopted at stage ship_red_repair."""
    out, ledger = _red_round(tmp_path, agent_commits=True, loom_commits=False)
    assert out == ("agent-sha", "", "")
    rows = _adopted(ledger)
    assert len(rows) == 1
    assert rows[0]["detail"]["stage"] == "ship_red_repair"
    assert rows[0]["detail"]["prior_sha"] == "red-sha"


def test_red_repair_loom_commit_no_adoption(tmp_path, env):
    """S1 step 12: loom commits the repair → that head is returned, no adoption event."""
    out, ledger = _red_round(tmp_path, agent_commits=False, loom_commits=True)
    assert out == ("loom-sha", "", "")
    assert _adopted(ledger) == []


def test_red_repair_true_noop_refused(tmp_path, env):
    """S1 step 12: no commit and HEAD still at the red-checked sha → refused as
    repair_no_change, never pushed, no adoption event."""
    out, ledger = _red_round(tmp_path, agent_commits=False, loom_commits=False)
    assert out == (None, ship_repair.REFUSED_NO_CHANGE, "")
    assert _adopted(ledger) == []
