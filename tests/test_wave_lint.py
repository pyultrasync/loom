"""B9: wave_execute runs the target repo's OWN declared lint gate with one
bounded repair round.

SIMULATION coverage: S1-7 (implementer via run_agent in wave_execute) and E14
(resolve the linter to the workspace venv's EXACT path — never bare `ruff` from
ambient PATH). Hermetic: real tmpdir manifests, THE fakes for agent/lint, a real
sqlite engine in tmp_path, injected clocks, no network, no subprocess.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from sqlmodel import Session, select

from loom.config import config, reset_config
from loom.core import graph as G
from loom.core.contracts import PlanContract
from loom.core.graph import GraphDeps, _discover_lint_cmd, _lint_gate, _wave_execute
from loom.core.transports import AgentResult, TokenUsage
from loom.storage import QuotaLedger, init_db, make_engine
from loom.workspace.isolation import Workspace

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _pin_unchanged_workspace_decision_off(monkeypatch):
    """Pin UNCHANGED_WORKSPACE_DECISION off (it defaults on): these tests drive fake
    implementers that leave the workspace unchanged and assert the switch-off path."""
    from loom.config import reset_config
    monkeypatch.setenv("UNCHANGED_WORKSPACE_DECISION", "false")
    reset_config()


@pytest.fixture(autouse=True)
def _pin_check_commands_withheld_env_off(monkeypatch):
    """Pin CHECK_COMMANDS_WITHHELD_ENV off (it defaults on): these tests assert the host-env
    run_lint / import-smoke call shape and event counts of the switch-off path."""
    from loom.config import reset_config
    monkeypatch.setenv("CHECK_COMMANDS_WITHHELD_ENV", "false")
    reset_config()


def _result(text: str = "done") -> AgentResult:
    return AgentResult(text=text, usage=TokenUsage(input_tokens=1, output_tokens=1))


class RecordingAgent:
    """run_agent seam: records the model of each call (and order), returns canned text."""

    def __init__(self, order: list | None = None) -> None:
        self.calls: list[str] = []
        self.order = order

    def __call__(self, workspace, prompt, *, model, **kwargs) -> AgentResult:
        self.calls.append(model)
        if self.order is not None:
            self.order.append(("agent", model))
        return _result()


class FakeLint:
    """run_lint seam (B52): returns scripted (exit_code, output) pairs in order;
    records (cmd, cwd). A bare int in the script is coerced to (int, "") so
    exit-only scenarios stay terse."""

    def __init__(self, codes: list, order: list | None = None) -> None:
        self.codes = [c if isinstance(c, tuple) else (c, "") for c in codes]
        self.calls: list[tuple[list[str], str]] = []
        self.order = order

    def __call__(self, cmd: list[str], cwd: str) -> tuple[int, str]:
        self.calls.append((list(cmd), cwd))
        if self.order is not None:
            self.order.append(("lint", cmd[0]))
        return self.codes.pop(0)


def _deps(tmp_path: Path, agent, lint, *, order=None, ledger=None) -> GraphDeps:
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)

    def _head(path: str) -> str:
        if order is not None:
            order.append(("head_sha", Path(path).name))
        return f"sha-{Path(path).name}"

    return GraphDeps(
        plane=None, engine=engine, run_agent=agent, run_lint=lint,
        run_gate2=lambda workspace, contract: (0, ""),
        head_sha=_head, sleep=lambda s: None, monotonic=lambda: 0.0, now=lambda: 0.0,
        commit_workspace=lambda path, message: True, ledger=ledger,
    )


def _ws(root: Path) -> Workspace:
    root.mkdir(parents=True, exist_ok=True)
    return Workspace(path=root, branch="impl/x", mode="worktree", lease_id="L1")


def _plan(slug: str = "p1") -> PlanContract:
    return PlanContract(slug=slug, title="t", objective="o", allowed_files=["a.py"])


def _state() -> dict:
    return {"user_id": "u1", "run_id": "r1"}


def _quota_count(engine) -> int:
    with Session(engine) as s:
        return len(s.exec(select(QuotaLedger)).all())


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "ckpt.sqlite"))
    reset_config()
    yield monkeypatch
    reset_config()


# ── _discover_lint_cmd: manifest CONTENT drives discovery ─────────────

def _venv_ruff(root):
    """R1: _discover_lint_cmd now requires the venv binary to EXIST (absent ->
    fail-soft None); hermetic fixtures stub it."""
    venv = root / ".venv" / "bin"
    venv.mkdir(parents=True, exist_ok=True)
    (venv / "ruff").write_text("#!/bin/sh\n")


def test_discover_ruff_resolves_venv_exact_path(tmp_path, env):
    """S1-7/E14: [tool.ruff] present → ruff pinned to the venv's exact path."""
    (tmp_path / "pyproject.toml").write_text("[project]\nname='x'\n[tool.ruff]\nline-length=100\n")
    _venv_ruff(tmp_path)
    cmd = _discover_lint_cmd(str(tmp_path))
    assert cmd == [str(tmp_path / ".venv" / "bin" / "ruff"), "check", "."]
    assert cmd[0] != "ruff"  # never bare from ambient PATH


def test_discover_node_lint_script(tmp_path, env):
    """S1-7: package.json with a `lint` script → that script is discovered."""
    (tmp_path / "package.json").write_text(json.dumps({"scripts": {"lint": "eslint ."}}))
    assert _discover_lint_cmd(str(tmp_path)) == ["npm", "run", "lint"]


def test_discover_undeclared_returns_none(tmp_path, env):
    """Fail-soft: no manifest at all → None."""
    assert _discover_lint_cmd(str(tmp_path)) is None


def test_discover_pyproject_without_ruff_table(tmp_path, env):
    """Degenerate: pyproject present but no [tool.ruff] → None."""
    (tmp_path / "pyproject.toml").write_text("[project]\nname='x'\n")
    assert _discover_lint_cmd(str(tmp_path)) is None


def test_discover_package_json_without_lint_script(tmp_path, env):
    """Degenerate: package.json present but no `lint` script → None."""
    (tmp_path / "package.json").write_text(json.dumps({"scripts": {"build": "tsc"}}))
    assert _discover_lint_cmd(str(tmp_path)) is None


def test_discover_prefers_ruff_over_node(tmp_path, env):
    """Both manifests present with ruff declared → the python linter wins."""
    (tmp_path / "pyproject.toml").write_text("[tool.ruff]\nline-length=100\n")
    _venv_ruff(tmp_path)
    (tmp_path / "package.json").write_text(json.dumps({"scripts": {"lint": "eslint ."}}))
    assert _discover_lint_cmd(str(tmp_path))[0].endswith("/.venv/bin/ruff")


# ── _lint_gate: autofix pass + bounded repair loop (B52, DESIGN §15) ──

def test_lint_autofix_resolves_all_no_repair(tmp_path, env):
    """B52 scenario 1: `ruff check --fix` clears everything → zero repair
    iterations, exactly one lint_autofix_applied event, no agent call."""
    from loom.core.events import EventLedger
    wt = tmp_path / "wt"
    _ws(wt)
    (wt / "pyproject.toml").write_text("[tool.ruff]\n")
    _venv_ruff(wt)
    ledger = EventLedger(tmp_path / "events.jsonl", now=lambda: 0.0)
    agent, lint = RecordingAgent(), FakeLint([(0, ""), (0, "")])  # autofix, check
    deps = _deps(tmp_path, agent, lint, ledger=ledger)
    _lint_gate(deps, _state(), _ws(wt), _plan(), "p1")
    ruff = str(wt / ".venv" / "bin" / "ruff")
    assert lint.calls[0][0] == [ruff, "check", "--fix", "."]  # deterministic autofix first
    assert lint.calls[1][0] == [ruff, "check", "."]           # then re-verify
    assert agent.calls == []
    kinds = [e["kind"] for e in ledger.read()]
    assert kinds.count("lint_autofix_applied") == 1
    assert kinds.count("lint_repair_iteration") == 0


def test_lint_residual_resolves_at_iteration_two(tmp_path, env):
    """B52 scenario 2: autofix leaves residuals; repair resolves at iteration 2 →
    two lint_repair_iteration events, two implementer calls, no raise/Block."""
    from loom.core.events import EventLedger
    wt = tmp_path / "wt"
    _ws(wt)
    (wt / "pyproject.toml").write_text("[tool.ruff]\n")
    _venv_ruff(wt)
    ledger = EventLedger(tmp_path / "events.jsonl", now=lambda: 0.0)
    agent = RecordingAgent()
    lint = FakeLint([(0, ""), (1, "E501"), (1, "E501 still"), (0, "")])
    deps = _deps(tmp_path, agent, lint, ledger=ledger)
    logs = _lint_gate(deps, _state(), _ws(wt), _plan(), "p1")
    assert agent.calls == [config().implementer_model, config().implementer_model]
    assert _quota_count(deps.engine) == 2  # §6.2: one quota row per agent call
    kinds = [e["kind"] for e in ledger.read()]
    assert kinds.count("lint_autofix_applied") == 1
    assert kinds.count("lint_repair_iteration") == 2
    assert any("repaired at iteration 2" in m for m in logs)


def test_lint_repair_feeds_verbatim_output_to_same_session(tmp_path, env):
    """B52: the residual linter output is fed VERBATIM into the SAME implementer
    (same workspace, same run_agent seam) — never a fresh session."""
    wt = tmp_path / "wt"
    _ws(wt)
    (wt / "pyproject.toml").write_text("[tool.ruff]\n")
    _venv_ruff(wt)
    prompts: list[str] = []

    class _P:
        def __call__(self, workspace, prompt, *, model, **kw):
            prompts.append(prompt)
            return _result()

    lint = FakeLint([(0, ""), (1, "F401 'os' imported but unused"), (0, "")])
    deps = _deps(tmp_path, _P(), lint)
    _lint_gate(deps, _state(), _ws(wt), _plan(), "p1")
    assert len(prompts) == 1
    assert "F401 'os' imported but unused" in prompts[0]


def test_lint_exhaustion_raises_with_final_output(tmp_path, env):
    """B52 scenario 3 (unit): three red repair iterations exhaust the budget →
    LintRepairExhausted carrying the final linter output; exactly three
    lint_repair_iteration events, exactly three implementer calls."""
    from loom.core.events import EventLedger
    from loom.core.graph import LintRepairExhausted
    wt = tmp_path / "wt"
    _ws(wt)
    (wt / "pyproject.toml").write_text("[tool.ruff]\n")
    _venv_ruff(wt)
    ledger = EventLedger(tmp_path / "events.jsonl", now=lambda: 0.0)
    agent = RecordingAgent()
    lint = FakeLint([(0, ""), (1, "a"), (1, "b"), (1, "c"), (1, "FINAL E501")])
    deps = _deps(tmp_path, agent, lint, ledger=ledger)
    with pytest.raises(LintRepairExhausted) as ei:
        _lint_gate(deps, _state(), _ws(wt), _plan(), "p1")
    assert ei.value.output == "FINAL E501"
    assert len(agent.calls) == 3  # exactly _LINT_REPAIR_MAX rounds
    kinds = [e["kind"] for e in ledger.read()]
    assert kinds.count("lint_repair_iteration") == 3


def test_wave_execute_blocks_on_lint_exhaustion(tmp_path, env, monkeypatch):
    """B52 scenario 3 (wired): lint repair exhaustion fails the PLAN via the
    EXISTING Blocked disposition (mirror of import-smoke) — Implementing→Blocked,
    slug in failed_plans, never committed, and the Blocked comment carries the
    final linter output as evidence."""
    from types import SimpleNamespace
    transitions: list = []
    comments: list = []
    monkeypatch.setattr(G, "_pl_transition",
                        lambda deps, pid, iid, frm, to: transitions.append((iid, frm, to)))
    wt = tmp_path / "wt" / "p1"
    wt.mkdir(parents=True)
    (wt / "pyproject.toml").write_text("[tool.ruff]\n")
    _venv_ruff(wt)
    agent = RecordingAgent()
    lint = FakeLint([(0, ""), (1, "x"), (1, "x"), (1, "x"), (1, "FINAL RUFF OUTPUT")])
    deps = _deps(tmp_path, agent, lint)
    monkeypatch.setattr(
        deps, "provision",
        lambda **kw: Workspace(path=wt, branch="impl/p1", mode="worktree", lease_id="L1"))
    monkeypatch.setattr(
        deps, "plane",
        SimpleNamespace(create_comment=lambda pid, iid, html: comments.append((iid, html))))
    state = {
        "user_id": "u1", "run_id": "r1", "repo_url": "https://x/y",
        "waves": [["p1"]], "wave_index": 0, "failed_plans": [],
        "plane_refs": {"p1": {"project_id": "P", "issue_id": "I"}},
        "plan_contracts": {"p1": _plan().model_dump()},
        "log": [],
    }
    delta = _wave_execute(deps, state)
    assert delta["failed_plans"] == ["p1"]
    assert "p1" not in delta["commit_shas"]  # never committed, never shipped
    assert ("I", "Implementing", "Blocked") in transitions
    assert comments and "FINAL RUFF OUTPUT" in comments[0][1]


def test_lint_undeclared_skips_fail_soft(tmp_path, env):
    """No declared linter → gate skips: no lint call, no agent call, no logs."""
    wt = tmp_path / "wt"
    _ws(wt)
    agent, lint = RecordingAgent(), FakeLint([])
    deps = _deps(tmp_path, agent, lint)
    logs = _lint_gate(deps, _state(), _ws(wt), _plan(), "p1")
    assert lint.calls == []
    assert agent.calls == []
    assert logs == []


def test_node_lint_script_is_run(tmp_path, env):
    """S1-7: node repo → the discovered `npm run lint` command is executed."""
    wt = tmp_path / "wt"
    _ws(wt)
    (wt / "package.json").write_text(json.dumps({"scripts": {"lint": "eslint ."}}))
    agent, lint = RecordingAgent(), FakeLint([(0, "")])
    deps = _deps(tmp_path, agent, lint)
    _lint_gate(deps, _state(), _ws(wt), _plan(), "p1")
    assert lint.calls == [(["npm", "run", "lint"], str(wt))]
    assert agent.calls == []


# ── ordering inside wave_execute: after implementer, before head_sha ──

def test_lint_runs_after_implementer_before_head_sha(tmp_path, env, monkeypatch):
    """S1-7: the gate sits strictly between the implementer call and head_sha capture."""
    monkeypatch.setattr(G, "_pl_transition", lambda *a, **k: None)
    wt = tmp_path / "wt" / "p1"
    wt.mkdir(parents=True)
    (wt / "pyproject.toml").write_text("[tool.ruff]\n")
    _venv_ruff(wt)
    order: list = []
    agent, lint = RecordingAgent(order), FakeLint([(0, ""), (0, "")], order)
    deps = _deps(tmp_path, agent, lint, order=order)
    monkeypatch.setattr(
        deps, "provision",
        lambda **kw: Workspace(path=wt, branch="impl/p1", mode="worktree", lease_id="L1"))
    state = {
        "user_id": "u1", "run_id": "r1", "repo_url": "https://x/y",
        "waves": [["p1"]], "wave_index": 0, "failed_plans": [],
        "plane_refs": {"p1": {"project_id": "P", "issue_id": "I"}},
        "plan_contracts": {"p1": _plan().model_dump()},
        "log": [],
    }
    out = _wave_execute(deps, state)
    kinds = [k for k, _ in order]
    last_head = max(i for i, k in enumerate(kinds) if k == "head_sha")
    last_head = max(i for i, k in enumerate(kinds) if k == "head_sha")
    assert kinds.index("agent") < kinds.index("lint") < last_head  # s16: a pre-agent baseline head_sha read precedes everything
    assert out["commit_shas"]["p1"] == "sha-p1"


def test_declared_ruff_without_venv_binary_is_fail_soft(tmp_path):
    """R1 (catalogd run 2f38f886): [tool.ruff] declared but .venv/bin/ruff
    absent — the gate must return None (skip loudly at the caller), never
    crash the run with FileNotFoundError misclassified as work."""
    from loom.core.graph import _discover_lint_cmd

    (tmp_path / "pyproject.toml").write_text("[tool.ruff]\nline-length = 99\n")
    assert _discover_lint_cmd(str(tmp_path)) is None
    venv = tmp_path / ".venv" / "bin"
    venv.mkdir(parents=True)
    (venv / "ruff").write_text("#!/bin/sh\n")
    cmd = _discover_lint_cmd(str(tmp_path))
    assert cmd is not None and cmd[0].endswith(".venv/bin/ruff")
