"""run-contract-standing-constraints: the run graph's _vp / _vp_retry contract-writing prompts
carry the run repo's standing constraints from the planner's <state dir>/repo_constraints.json.

SIMULATION coverage: S1 (context-altitude wiring). Every prompt assertion reads the prompt
captured from the run_agent seam INSIDE the real _vp / _vp_retry nodes — the block helper is
never called directly to prove wiring. Knob-off, no-file and no-key prompts are byte-identical.

Hermetic: tmp_path state dir (GRAPH_CHECKPOINT_PATH), a real sqlite engine in tmp_path, THE
FakePlane, injected clocks, no network, no real subprocess.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import loom.core.graph as G
from loom.config import Config, reset_config
from loom.core.contracts import RoadmapContract
from loom.core.events import EventLedger
from loom.core.graph import GraphDeps
from loom.core.transports import AgentResult, TokenUsage
from loom.plan.repo_constraints import constraints_block
from loom.storage import init_db, make_engine
from tests.fakes.plane import FakePlane

pytestmark = pytest.mark.unit

REPO = "https://github.com/o/loom"
CONSTRAINTS = ["never edit ci.yml", "keep tabs"]
VALID = RoadmapContract(need="build", plans=[]).model_dump_json()


@pytest.fixture(autouse=True)
def state_dir(tmp_path, monkeypatch):
    """S1: the state dir (parent of GRAPH_CHECKPOINT_PATH) is tmp_path."""
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "checkpoints.sqlite"))
    monkeypatch.delenv("RUN_CONTRACT_REPO_CONSTRAINTS", raising=False)
    reset_config()
    yield tmp_path
    reset_config()


def _result(text: str) -> AgentResult:
    return AgentResult(text=text, usage=TokenUsage(input_tokens=1, output_tokens=1))


class CapturingAgent:
    """run_agent seam: records every prompt, returns scripted texts then the canned one."""

    def __init__(self, text: str = VALID, script: list[str] | None = None) -> None:
        self.text = text
        self.script = list(script or [])
        self.prompts: list[str] = []

    def __call__(self, workspace, prompt, *, model, **kwargs) -> AgentResult:
        self.prompts.append(prompt)
        return _result(self.script.pop(0) if self.script else self.text)


def _engine(tmp_path: Path):
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    return engine


def _deps(tmp_path: Path, agent: CapturingAgent, name: str = "events.jsonl") -> GraphDeps:
    return GraphDeps(plane=FakePlane(), engine=_engine(tmp_path), run_agent=agent,
                     ledger=EventLedger(tmp_path / name), sleep=lambda s: None,
                     monotonic=lambda: 0.0, now=lambda: 0.0)


def _state() -> dict:
    return {"run_id": "r1", "user_id": "u1", "need": "build x", "repo_url": REPO, "log": []}


def _write(tmp_path: Path, obj) -> None:
    text = obj if isinstance(obj, str) else json.dumps(obj)
    (tmp_path / "repo_constraints.json").write_text(text)


def _ours(deps: GraphDeps) -> list[dict]:
    return [r for r in deps.ledger.read() if r["kind"].startswith("run_contract_repo_constraints_")]


def _vp_prompt(tmp_path: Path, name: str = "events.jsonl") -> tuple[str, GraphDeps]:
    agent = CapturingAgent()
    deps = _deps(tmp_path, agent, name)
    G._vp(deps, _state())
    return agent.prompts[0], deps


def _off_prompt(tmp_path: Path, monkeypatch) -> str:
    monkeypatch.setenv("RUN_CONTRACT_REPO_CONSTRAINTS", "false")
    reset_config()
    prompt, deps = _vp_prompt(tmp_path, "off-events.jsonl")
    assert _ours(deps) == []
    monkeypatch.delenv("RUN_CONTRACT_REPO_CONSTRAINTS")
    reset_config()
    return prompt


def test_knob_default_on(monkeypatch):
    """S1: unset or blank RUN_CONTRACT_REPO_CONSTRAINTS reads on."""
    monkeypatch.delenv("RUN_CONTRACT_REPO_CONSTRAINTS", raising=False)
    assert Config().run_contract_repo_constraints is True
    monkeypatch.setenv("RUN_CONTRACT_REPO_CONSTRAINTS", "")
    assert Config().run_contract_repo_constraints is True


@pytest.mark.parametrize("raw", ["false", "0", "no", "off", "OFF"])
def test_knob_reads_off(monkeypatch, raw):
    """S1: an explicit off word turns the knob off."""
    monkeypatch.setenv("RUN_CONTRACT_REPO_CONSTRAINTS", raw)
    assert Config().run_contract_repo_constraints is False


def test_vp_prompt_carries_every_constraint(tmp_path):
    """S1: the prompt the real _vp node sends carries every constraint, one applied event."""
    _write(tmp_path, {REPO: CONSTRAINTS})
    prompt, deps = _vp_prompt(tmp_path)
    assert "STANDING REPOSITORY CONSTRAINTS" in prompt
    for c in CONSTRAINTS:
        assert f"- {c}\n" in prompt
    assert "every plan in the RoadmapContract MUST honor" in prompt
    rows = _ours(deps)
    assert len(rows) == 1
    assert rows[0]["kind"] == "run_contract_repo_constraints_applied"
    assert rows[0]["detail"] == {"repo": REPO, "count": 2}


def test_no_constraints_byte_identical_to_off(tmp_path, monkeypatch):
    """S1: knob on with no file, or no key for the repo, == the knob-off prompt; no events."""
    off = _off_prompt(tmp_path, monkeypatch)
    prompt, deps = _vp_prompt(tmp_path, "nofile-events.jsonl")
    assert prompt == off
    assert _ours(deps) == []
    _write(tmp_path, {"other": ["x"]})
    prompt, deps = _vp_prompt(tmp_path, "nokey-events.jsonl")
    assert prompt == off
    assert _ours(deps) == []


def test_knob_off_inert_with_constraints_on_record(tmp_path, monkeypatch):
    """S1: knob off with constraints on record == the no-file prompt; no events."""
    no_file, _ = _vp_prompt(tmp_path, "nofile-events.jsonl")
    _write(tmp_path, {REPO: CONSTRAINTS})
    monkeypatch.setenv("RUN_CONTRACT_REPO_CONSTRAINTS", "false")
    reset_config()
    prompt, deps = _vp_prompt(tmp_path)
    assert prompt == no_file
    assert "STANDING REPOSITORY" not in prompt
    assert _ours(deps) == []


def test_unreadable_file_one_skip_event_prompt_unchanged(tmp_path, monkeypatch):
    """S1: an unparseable file leaves the prompt unchanged and ledgers exactly one skip."""
    off = _off_prompt(tmp_path, monkeypatch)
    _write(tmp_path, "{not json")
    prompt, deps = _vp_prompt(tmp_path)
    assert prompt == off
    rows = _ours(deps)
    assert len(rows) == 1
    assert rows[0]["kind"] == "run_contract_repo_constraints_skipped"
    assert rows[0]["detail"]["reason"].startswith("repo_constraints_file_unreadable")
    assert rows[0]["detail"]["repo"] == REPO


def test_validation_retry_carries_constraints(tmp_path):
    """S1: the _vp validation-retry prompt carries every constraint too."""
    _write(tmp_path, {REPO: CONSTRAINTS})
    agent = CapturingAgent(script=["not json", VALID])
    deps = _deps(tmp_path, agent)
    G._vp(deps, _state())
    assert len(agent.prompts) == 2
    for c in CONSTRAINTS:
        assert f"- {c}\n" in agent.prompts[1]


def test_vp_retry_carries_constraints(tmp_path):
    """S1: the operator-guided _vp_retry prompt carries every constraint."""
    _write(tmp_path, {REPO: CONSTRAINTS})
    agent = CapturingAgent()
    deps = _deps(tmp_path, agent)
    state = _state() | {"project_id": "P",
                        "escalation_ref": {"project_id": "P", "issue_id": "I"},
                        "vp_escalation": {"answer": "go"}}
    G._vp_retry(deps, state)
    for c in CONSTRAINTS:
        assert f"- {c}\n" in agent.prompts[0]


def test_planner_block_default_unchanged():
    """S1: the planner's default constraints_block wording is byte-identical to before."""
    assert constraints_block("r", ["a"]) == (
        "\n\nSTANDING REPOSITORY CONSTRAINTS (BINDING guidance, owner-maintained for r): "
        "every issue in the ProgramPlan MUST honor each constraint below.\n- a\n")
