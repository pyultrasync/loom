"""B56 (B23 S1.5): per-role context builders WIRED into the production nodes.

SIMULATION coverage: S1 (context-altitude wiring). PRODUCTION-ASSEMBLY rule:
every assertion reads the prompt captured from the run_agent seam INSIDE the
real graph nodes (_vp / _wave_execute / _wave_review) — a builder is never
called directly by a test. Budgets come only from the CTX_BUDGET_* env knobs
through config(); the trim is pinned via the exact `[CTX-TRUNCATED role=...`
marker loom.context emits, never a length heuristic.

Hermetic: a real sqlite engine in tmp_path, THE FakePlane / recording doubles,
injected clocks, no network, no real subprocess.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import loom.core.graph as G
from loom.config import reset_config
from loom.context import SIMPLE_CODE_RULES
from loom.core.contracts import PlanContract, RoadmapContract
from loom.core.graph import GraphDeps
from loom.core.transports import AgentResult, TokenUsage
from loom.storage import init_db, make_engine
from loom.workspace.isolation import Workspace
from tests.fakes.plane import FakePlane
from tests.test_plan_roles import SIMPLE_CODE_LINES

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

BUDGET = "200"
OVERSIZED = "X" * 5000


def _result(text: str) -> AgentResult:
    return AgentResult(text=text, usage=TokenUsage(input_tokens=1, output_tokens=1))


class CapturingAgent:
    """run_agent seam: records every prompt, returns one canned text."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.prompts: list[str] = []

    def __call__(self, workspace, prompt, *, model, **kwargs) -> AgentResult:
        self.prompts.append(prompt)
        return _result(self.text)


def _engine(tmp_path: Path):
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    return engine


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("CTX_BUDGET_VP", BUDGET)
    monkeypatch.setenv("CTX_BUDGET_IMPLEMENTER", BUDGET)
    monkeypatch.setenv("CTX_BUDGET_REVIEWER", BUDGET)
    reset_config()
    yield monkeypatch
    reset_config()


def test_vp_prompt_trimmed_to_budget(tmp_path, env):
    """S1: an over-budget need reaches the VP already trimmed by
    build_vp_context — the marker appears in the prompt _vp actually sent."""
    agent = CapturingAgent(RoadmapContract(need="build", plans=[]).model_dump_json())
    deps = GraphDeps(plane=FakePlane(), engine=_engine(tmp_path), run_agent=agent,
                     sleep=lambda s: None, monotonic=lambda: 0.0, now=lambda: 0.0)
    state = {"run_id": "r1", "user_id": "u1", "need": OVERSIZED,
             "repo_url": "https://x/y", "log": []}
    G._vp(deps, state)
    assert "[CTX-TRUNCATED role=vp budget=200" in agent.prompts[0]
    assert OVERSIZED not in agent.prompts[0]


def test_implementer_prompt_trimmed_to_budget(tmp_path, env, monkeypatch):
    """S1: an oversized plan contract reaches the implementer trimmed by
    build_implementer_context inside _wave_execute."""
    monkeypatch.setattr(G, "_pl_transition", lambda *a, **k: None)
    wt = tmp_path / "wt" / "p1"
    wt.mkdir(parents=True)
    agent = CapturingAgent("done")
    deps = GraphDeps(
        plane=SimpleNamespace(create_comment=lambda *a, **k: None),
        engine=_engine(tmp_path), run_agent=agent,
        provision=lambda **kw: Workspace(path=wt, branch="impl/p1",
                                         mode="worktree", lease_id="L1"),
        head_sha=lambda path: f"sha-{Path(path).name}",
        commit_workspace=lambda path, message: True,
        import_smoke=lambda path, base: None,
        sleep=lambda s: None, monotonic=lambda: 0.0, now=lambda: 0.0)
    plan = PlanContract(slug="p1", title="t", objective=OVERSIZED,
                        allowed_files=["a.py"])
    state = {"user_id": "u1", "run_id": "r1", "repo_url": "https://x/y",
             "waves": [["p1"]], "wave_index": 0, "failed_plans": [],
             "plane_refs": {"p1": {"project_id": "P", "issue_id": "I"}},
             "plan_contracts": {"p1": plan.model_dump()}, "log": []}
    G._wave_execute(deps, state)
    assert "[CTX-TRUNCATED role=implementer budget=200" in agent.prompts[0]
    assert OVERSIZED not in agent.prompts[0]


def test_reviewer_prompt_trimmed_to_budget(tmp_path, env, monkeypatch):
    """S1: the oversized plan contract routed through build_reviewer_context
    inside _wave_review trims to budget (diff fail-soft to '' — the workspace
    is not a git repo, so the git seam raises and diff stays empty)."""
    monkeypatch.setattr(G, "_pl_transition", lambda *a, **k: None)
    wt = tmp_path / "wt" / "p1"
    wt.mkdir(parents=True)
    verdict = json.dumps({"severity": "clean", "violations": [], "suspicion": False})
    agent = CapturingAgent(verdict)
    deps = GraphDeps(
        plane=SimpleNamespace(create_comment=lambda *a, **k: None),
        engine=_engine(tmp_path), run_agent=agent,
        sleep=lambda s: None, monotonic=lambda: 0.0, now=lambda: 0.0)
    plan = PlanContract(slug="p1", title="t", objective=OVERSIZED,
                        allowed_files=["a.py"])
    state = {"user_id": "u1", "run_id": "r1",
             "waves": [["p1"]], "wave_index": 0, "failed_plans": [],
             "plane_refs": {"p1": {"project_id": "P", "issue_id": "I"}},
             "plan_contracts": {"p1": plan.model_dump()},
             "base_shas": {"p1": "sha-base"}, "commit_shas": {"p1": "sha-head"},
             "worktree_paths": {"p1": {"path": str(wt), "branch": "impl/p1",
                                       "mode": "worktree", "lease_id": "L1"}},
             "log": []}
    G._wave_review(deps, state)
    assert "[CTX-TRUNCATED role=reviewer budget=200" in agent.prompts[0]
    assert OVERSIZED not in agent.prompts[0]


def _assert_simple_code_rules(prompt: str) -> None:
    assert prompt.count(SIMPLE_CODE_RULES) == 1
    for line in SIMPLE_CODE_LINES:
        assert line in prompt


def _run_vp(tmp_path, text, need="build a greeter"):
    """Drive the real _vp node; return every prompt it sent."""
    agent = CapturingAgent(text)
    deps = GraphDeps(plane=FakePlane(), engine=_engine(tmp_path), run_agent=agent,
                     sleep=lambda s: None, monotonic=lambda: 0.0, now=lambda: 0.0)
    state = {"run_id": "r1", "user_id": "u1", "need": need,
             "repo_url": "https://x/y", "log": []}
    G._vp(deps, state)
    return agent.prompts


def _run_builder(tmp_path, monkeypatch, objective):
    """Drive the real _wave_execute node; return the builder prompt and its plan."""
    monkeypatch.setattr(G, "_pl_transition", lambda *a, **k: None)
    wt = tmp_path / "wt" / "p1"
    (wt / "docs").mkdir(parents=True)
    (wt / "docs" / "TRAPS.md").write_text("- async: never block the caller\n")
    agent = CapturingAgent("done")
    deps = GraphDeps(
        plane=SimpleNamespace(create_comment=lambda *a, **k: None),
        engine=_engine(tmp_path), run_agent=agent,
        provision=lambda **kw: Workspace(path=wt, branch="impl/p1",
                                         mode="worktree", lease_id="L1"),
        head_sha=lambda path: f"sha-{Path(path).name}",
        commit_workspace=lambda path, message: True,
        import_smoke=lambda path, base: None,
        sleep=lambda s: None, monotonic=lambda: 0.0, now=lambda: 0.0)
    plan = PlanContract(slug="p1", title="t", objective=objective,
                        allowed_files=["a.py"])
    state = {"user_id": "u1", "run_id": "r1", "repo_url": "https://x/y",
             "waves": [["p1"]], "wave_index": 0, "failed_plans": [],
             "plane_refs": {"p1": {"project_id": "P", "issue_id": "I"}},
             "plan_contracts": {"p1": plan.model_dump()}, "log": []}
    G._wave_execute(deps, state)
    return agent.prompts[0], plan


def test_vp_prompts_carry_simple_code_rules(tmp_path):
    """S1: the first planner prompt and its validation retry both carry the rules."""
    prompts = _run_vp(tmp_path, "not json")
    assert len(prompts) == 2
    schema = json.dumps(RoadmapContract.model_json_schema(), indent=2)
    for prompt in prompts:
        _assert_simple_code_rules(prompt)
        assert "build a greeter" in prompt
        assert schema in prompt
    assert "HEAD DELIVERABLE EVIDENCE" in prompts[0]
    assert "OUTPUT FORMAT" in prompts[0]
    assert "Your previous response failed validation" in prompts[1]


def test_vp_operator_retry_prompt_carries_simple_code_rules(tmp_path):
    """S1: the operator-guided planner prompt carries the rules."""
    agent = CapturingAgent(RoadmapContract(need="build", plans=[]).model_dump_json())
    deps = GraphDeps(plane=FakePlane(), engine=_engine(tmp_path), run_agent=agent,
                     sleep=lambda s: None, monotonic=lambda: 0.0, now=lambda: 0.0)
    state = {"run_id": "r1", "user_id": "u1", "need": "build a greeter",
             "repo_url": "https://x/y", "log": [], "project_id": "P",
             "vp_escalation": {"question": "q", "answer": "use argparse"}}
    G._vp_retry(deps, state)
    prompt = agent.prompts[0]
    _assert_simple_code_rules(prompt)
    assert "build a greeter" in prompt
    assert "Operator guidance:\nuse argparse" in prompt


def test_builder_prompt_carries_simple_code_rules(tmp_path, monkeypatch):
    """S1: the builder prompt carries the rules next to its plan contract and traps."""
    prompt, plan = _run_builder(tmp_path, monkeypatch, "o")
    _assert_simple_code_rules(prompt)
    assert prompt.startswith("Implement this plan contract:\n")
    assert plan.model_dump_json() in prompt
    assert "KNOWN TRAPS" in prompt
    assert "never block the caller" in prompt


def test_simple_code_rules_survive_context_trimming(tmp_path, env, monkeypatch):
    """S1: the rules sit outside the context budget, so trimming never drops them."""
    vp_prompt = _run_vp(tmp_path, "not json", need=OVERSIZED)[0]
    assert "[CTX-TRUNCATED role=vp budget=200" in vp_prompt
    _assert_simple_code_rules(vp_prompt)
    builder_prompt, _plan = _run_builder(tmp_path, monkeypatch, OVERSIZED)
    assert "[CTX-TRUNCATED role=implementer budget=200" in builder_prompt
    _assert_simple_code_rules(builder_prompt)
