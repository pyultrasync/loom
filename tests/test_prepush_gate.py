"""ship-prepush-full-gate: the ship stage runs the target repo's OWN declared
full gate (linter + full test suite) in the run's isolated worktree BEFORE push,
routing any failure into the SAME still-hot builder repair loop (bounded) rather
than pushing a red branch.

SIMULATION coverage: ship-prepush-full-gate. Hermetic: real tmpdir manifests, THE
fakes for agent/lint (the command-execution seam), a real sqlite engine, injected
clocks, no network, no subprocess.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from sqlmodel import Session

import loom.core.graph as G
from loom.config import config, reset_config
from loom.core.contracts import PlanContract
from loom.core.graph import (
    GraphDeps,
    _discover_full_gate_cmds,
    _prepush_gate,
    _wave_ship,
)
from loom.storage import Run, RunStatus, init_db, make_engine
from loom.workspace.isolation import Workspace
from tests.fakes.prepush_gate import FakeRunLint, RecordingAgent

pytestmark = pytest.mark.unit


def _deps(tmp_path, agent, lint, *, ledger=None, head=None) -> GraphDeps:
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    return GraphDeps(
        plane=None, engine=engine, run_agent=agent, run_lint=lint,
        run_gate2=lambda workspace, contract: (0, ""),
        head_sha=head or (lambda path: "sha"),
        commit_workspace=lambda path, message: True,
        sleep=lambda s: None, monotonic=lambda: 0.0, now=lambda: 0.0, ledger=ledger,
    )


def _ws(root: Path) -> Workspace:
    root.mkdir(parents=True, exist_ok=True)
    return Workspace(path=root, branch="impl/x", mode="worktree", lease_id="L1")


def _plan(slug: str = "p1") -> PlanContract:
    return PlanContract(slug=slug, title="t", objective="o", allowed_files=["a.py"])


def _state() -> dict:
    return {"user_id": "u1", "run_id": "r1"}


def _ref() -> dict:
    return {"project_id": "P", "issue_id": "I"}


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "ckpt.sqlite"))
    reset_config()
    yield monkeypatch
    reset_config()


def _venv_bin(root, name):
    venv = root / ".venv" / "bin"
    venv.mkdir(parents=True, exist_ok=True)
    (venv / name).write_text("#!/bin/sh\n")


def _pyproj_full(wt):
    (wt / "pyproject.toml").write_text(
        "[tool.ruff]\n[tool.pytest.ini_options]\ntestpaths=['tests']\n")
    _venv_bin(wt, "ruff")
    _venv_bin(wt, "pytest")


# ── _discover_full_gate_cmds: manifest CONTENT drives discovery ───────

def test_discover_python_lint_and_pytest(tmp_path, env):
    """python repo: ruff + pytest declared, both venv binaries present →
    [ruff check ., <venv>/pytest], each pinned to the venv (never ambient)."""
    (tmp_path / "pyproject.toml").write_text(
        "[tool.ruff]\nline-length=100\n[tool.pytest.ini_options]\ntestpaths=['tests']\n")
    _venv_bin(tmp_path, "ruff")
    _venv_bin(tmp_path, "pytest")
    cmds = _discover_full_gate_cmds(str(tmp_path))
    assert cmds == [
        [str(tmp_path / ".venv" / "bin" / "ruff"), "check", "."],
        [str(tmp_path / ".venv" / "bin" / "pytest")],
    ]


def test_discover_node_lint_and_test(tmp_path, env):
    """node repo: lint + test scripts → [npm run lint, npm test]."""
    (tmp_path / "package.json").write_text(
        json.dumps({"scripts": {"lint": "eslint .", "test": "jest"}}))
    assert _discover_full_gate_cmds(str(tmp_path)) == [["npm", "run", "lint"], ["npm", "test"]]


def test_discover_undeclared_returns_empty(tmp_path, env):
    """No manifest → empty gate (fail-soft skip at the caller)."""
    assert _discover_full_gate_cmds(str(tmp_path)) == []


def test_discover_pytest_binary_absent_is_fail_soft(tmp_path, env):
    """[tool.pytest.ini_options] declared but .venv/bin/pytest absent → pytest
    OMITTED (only the linter remains); never a crash."""
    (tmp_path / "pyproject.toml").write_text(
        "[tool.ruff]\n[tool.pytest.ini_options]\ntestpaths=['tests']\n")
    _venv_bin(tmp_path, "ruff")
    cmds = _discover_full_gate_cmds(str(tmp_path))
    assert cmds == [[str(tmp_path / ".venv" / "bin" / "ruff"), "check", "."]]


# ── _prepush_gate: verify → bounded repair → re-verify (DESIGN §15) ───

def test_prepush_passes_first_try_no_repair(tmp_path, env):
    """Green on the first run → passed, no repaired sha, no agent call, one
    run_lint call per discovered command."""
    wt = tmp_path / "wt"
    _ws(wt)
    _pyproj_full(wt)
    agent, lint = RecordingAgent(), FakeRunLint([(0, ""), (0, "")])  # ruff, pytest
    deps = _deps(tmp_path, agent, lint)
    ok, sha, out, _logs = _prepush_gate(deps, _state(), _ws(wt), _plan(), "p1", _ref())
    assert ok is True and sha is None and out == ""
    assert agent.calls == []
    assert len(lint.calls) == 2


def test_prepush_repairs_at_iteration_two_and_commits(tmp_path, env):
    """Red then repaired at iteration 2: two implementer calls, the repair is
    committed and its new head sha returned, two repair-iteration events."""
    from loom.core.events import EventLedger
    wt = tmp_path / "wt"
    _ws(wt)
    _pyproj_full(wt)
    ledger = EventLedger(tmp_path / "events.jsonl", now=lambda: 0.0)
    agent = RecordingAgent()
    lint = FakeRunLint([(0, ""), (1, "test failed"),
                     (0, ""), (1, "still red"),
                     (0, ""), (0, "")])
    deps = _deps(tmp_path, agent, lint, ledger=ledger, head=lambda path: "repaired-sha")
    ok, sha, out, logs = _prepush_gate(deps, _state(), _ws(wt), _plan(), "p1", _ref())
    assert ok is True and sha == "repaired-sha" and out == ""
    assert agent.calls == [config().implementer_model, config().implementer_model]
    kinds = [e["kind"] for e in ledger.read()]
    assert kinds.count("prepush_gate_repair_iteration") == 2
    assert any("repaired at iteration 2" in m for m in logs)


def test_prepush_feeds_verbatim_output_to_same_session(tmp_path, env):
    """Residual gate output fed VERBATIM into the SAME builder (same workspace,
    same run_agent seam)."""
    wt = tmp_path / "wt"
    _ws(wt)
    _pyproj_full(wt)
    agent = RecordingAgent()
    lint = FakeRunLint([(0, ""), (1, "E501 line too long"), (0, ""), (0, "")])
    deps = _deps(tmp_path, agent, lint, head=lambda path: "s")
    _prepush_gate(deps, _state(), _ws(wt), _plan(), "p1", _ref())
    assert len(agent.prompts) == 1
    assert "E501 line too long" in agent.prompts[0]


def test_prepush_exhaustion_returns_false_no_commit(tmp_path, env):
    """Three red repair rounds exhaust the budget → passed=False with the final
    VERBATIM output, no repaired sha, three implementer calls, never committed."""
    from loom.core.events import EventLedger
    wt = tmp_path / "wt"
    _ws(wt)
    _pyproj_full(wt)
    ledger = EventLedger(tmp_path / "events.jsonl", now=lambda: 0.0)
    commits: list = []
    agent = RecordingAgent()
    lint = FakeRunLint([(0, ""), (1, "a"),
                     (0, ""), (1, "b"),
                     (0, ""), (1, "c"),
                     (0, ""), (1, "FINAL OUTPUT")])
    deps = _deps(tmp_path, agent, lint, ledger=ledger)
    deps.commit_workspace = lambda path, message: commits.append(path) or True
    ok, sha, out, _logs = _prepush_gate(deps, _state(), _ws(wt), _plan(), "p1", _ref())
    assert ok is False and sha is None and out == "FINAL OUTPUT"
    assert len(agent.calls) == 3
    assert commits == []  # never committed on exhaustion
    kinds = [e["kind"] for e in ledger.read()]
    assert kinds.count("prepush_gate_exhausted") == 1


def test_prepush_undeclared_skips_fail_soft(tmp_path, env):
    """No declared gate → skip: no run_lint, no agent call, passed=True."""
    wt = tmp_path / "wt"
    _ws(wt)
    agent, lint = RecordingAgent(), FakeRunLint([])
    deps = _deps(tmp_path, agent, lint)
    ok, sha, _out, logs = _prepush_gate(deps, _state(), _ws(wt), _plan(), "p1", _ref())
    assert ok is True and sha is None and logs == []
    assert lint.calls == [] and agent.calls == []


# ── wired into _wave_ship: blocks push on exhaustion, ships repaired head ──

def _seed_run(engine):
    with Session(engine) as session:
        session.add(Run(run_id="r1", user_id="u1", need="build",
                        repo_url="/local", status=RunStatus.running))
        session.commit()


def _ship_state(wt_path: str) -> dict:
    return {
        "waves": [["p1"]], "wave_index": 0, "failed_plans": [], "shipped": [],
        "plane_refs": {"p1": {"project_id": "P", "issue_id": "I"}},
        "plan_contracts": {"p1": PlanContract(
            slug="p1", title="t", objective="o", allowed_files=["a.py"]).model_dump()},
        "worktree_paths": {"p1": {"path": wt_path, "branch": "impl/p1",
                                  "mode": "worktree", "lease_id": "L1"}},
        "base_shas": {"p1": "base"}, "commit_shas": {"p1": "head"},
        "run_id": "r1", "user_id": "u1", "repo_url": "/local",
    }


def test_wave_ship_prepush_exhaustion_blocks_push(tmp_path, env, monkeypatch):
    """A still-red gate after bounded repair fails the PLAN as work —
    Approved->Blocked, NO push, slug in failed_plans, Blocked comment carries the
    final gate output."""
    wt_path = str(tmp_path / "wt")
    Path(wt_path).mkdir(parents=True)
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    _seed_run(engine)
    push_calls, transitions, comments = [], [], []
    monkeypatch.setattr(G, "_issue_state_name", lambda deps, pid, iid: "Approved")
    monkeypatch.setattr(G, "_pl_transition",
                        lambda deps, pid, iid, frm, to: transitions.append((iid, frm, to)))
    monkeypatch.setattr(G, "_diff_changed_files", lambda path, base, head: [])
    monkeypatch.setattr(G, "_discover_full_gate_cmds", lambda ws: [["ruff", "check", "."]])

    class _Plane:
        def create_comment(self, pid, iid, html):
            comments.append((iid, html))

    agent = RecordingAgent()
    lint = FakeRunLint([(1, "a"), (1, "b"), (1, "c"), (1, "FINAL GATE OUTPUT")])
    deps = GraphDeps(
        plane=_Plane(), engine=engine, run_agent=agent, run_lint=lint,
        push=lambda lease, url, token, **kw: push_calls.append(url),
        run_gate2=lambda workspace, contract: (0, ""),
        ship_token=lambda u: "", integrate_local=lambda *a: None,
        commit_workspace=lambda path, message: True, head_sha=lambda path: "s",
        sleep=lambda s: None, monotonic=lambda: 0.0, now=lambda: 0.0,
    )
    result = _wave_ship(deps, _ship_state(wt_path))
    assert push_calls == []
    assert result["failed_plans"] == ["p1"] and result["shipped"] == []
    assert ("I", "Approved", "Blocked") in transitions
    assert any("prepush gate" in html and "FINAL GATE OUTPUT" in html for _, html in comments)


def test_wave_ship_prepush_repair_ships_new_head(tmp_path, env, monkeypatch):
    """A gate that goes green after one repair round is committed and SHIPPED on
    the new head sha: push called, commit_shas updated, Approved->Shipped."""
    wt_path = str(tmp_path / "wt")
    Path(wt_path).mkdir(parents=True)
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    _seed_run(engine)
    push_calls, transitions, integrated = [], [], []
    monkeypatch.setattr(G, "_issue_state_name", lambda deps, pid, iid: "Approved")
    monkeypatch.setattr(G, "_pl_transition",
                        lambda deps, pid, iid, frm, to: transitions.append((iid, frm, to)))
    monkeypatch.setattr(G, "_diff_changed_files", lambda path, base, head: [])
    monkeypatch.setattr(G, "_discover_full_gate_cmds", lambda ws: [["ruff", "check", "."]])

    class _Plane:
        def create_comment(self, pid, iid, html):
            pass

    agent = RecordingAgent()
    lint = FakeRunLint([(1, "red"), (0, "")])  # initial red, repaired green
    deps = GraphDeps(
        plane=_Plane(), engine=engine, run_agent=agent, run_lint=lint,
        push=lambda lease, url, token, **kw: push_calls.append(url),
        run_gate2=lambda workspace, contract: (0, ""),
        ship_token=lambda u: "",
        integrate_local=lambda path, url, slug: integrated.append(slug),
        commit_workspace=lambda path, message: True, head_sha=lambda path: "repaired-sha",
        sleep=lambda s: None, monotonic=lambda: 0.0, now=lambda: 0.0,
    )
    result = _wave_ship(deps, _ship_state(wt_path))
    assert push_calls == ["/local"]
    assert integrated == ["p1"]
    assert result["shipped"] == ["p1"] and result["failed_plans"] == []
    assert result["commit_shas"]["p1"] == "repaired-sha"
    assert ("I", "Approved", "Shipped") in transitions
    assert agent.calls == [config().implementer_model]
