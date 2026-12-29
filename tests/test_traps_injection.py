"""TRAPS doctrine injection — the builder-side half of the review flywheel.

A workspace carrying docs/TRAPS.md gets its content as a bounded block in the
implementer prompt; absent/empty file is a no-op; the block is hard-capped so
doctrine can never become an unbounded context sink. Hermetic: tmp workspaces,
recording fake agent, no git/network.
"""

from __future__ import annotations

from pathlib import Path

import pytest

import loom.core.graph as G
from loom.core.contracts import PlanContract
from loom.core.graph import _TRAPS_MAX_CHARS, GraphDeps, _traps_block, _wave_execute
from loom.core.transports import AgentResult, TokenUsage
from loom.storage import init_db, make_engine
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


def test_traps_block_reads_workspace_file(tmp_path):
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "TRAPS.md").write_text("- git: diff never lists untracked\n")
    block = _traps_block(str(tmp_path))
    assert "KNOWN TRAPS" in block
    assert "diff never lists untracked" in block


def test_traps_block_absent_or_empty_is_noop(tmp_path):
    assert _traps_block(str(tmp_path)) == ""  # no docs/ at all
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "TRAPS.md").write_text("   \n")
    assert _traps_block(str(tmp_path)) == ""  # whitespace-only


def test_traps_block_is_hard_capped(tmp_path):
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "TRAPS.md").write_text("x" * (_TRAPS_MAX_CHARS * 3))
    block = _traps_block(str(tmp_path))
    assert len(block) <= _TRAPS_MAX_CHARS + 200  # content capped + short header


def test_implementer_prompt_carries_workspace_traps(tmp_path, monkeypatch):
    """Wiring: the wave_execute implementer prompt ends with the workspace's
    own TRAPS block — transferability by construction (the TARGET repo's file,
    not loom's)."""
    monkeypatch.setattr(G, "_pl_transition", lambda *a, **k: None)
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "ckpt.sqlite"))
    from loom.config import reset_config

    reset_config()
    wt = tmp_path / "wt" / "p1"
    (wt / "docs").mkdir(parents=True)
    (wt / "docs" / "TRAPS.md").write_text("- async: never block the caller\n")
    prompts: list[str] = []

    def _agent(workspace, prompt, *, model=None, **kw):
        prompts.append(prompt)
        return AgentResult(text="ok", usage=TokenUsage(input_tokens=1, output_tokens=1))

    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    deps = GraphDeps(
        plane=None, engine=engine, run_agent=_agent,
        head_sha=lambda path: "sha", run_lint=lambda cmd, cwd: 0,
        import_smoke=lambda *a: None,
        run_gate2=lambda workspace, contract: (0, ""),
        commit_workspace=lambda path, message: True,
        provision=lambda **kw: Workspace(path=wt, branch="impl/p1",
                                         mode="worktree", lease_id="L1"),
        sleep=lambda s: None, monotonic=lambda: 0.0, now=lambda: 0.0,
    )
    state = {
        "user_id": "u1", "run_id": "r1", "repo_url": "https://x/y",
        "waves": [["p1"]], "wave_index": 0, "failed_plans": [],
        "plane_refs": {"p1": {"project_id": "P", "issue_id": "I"}},
        "plan_contracts": {"p1": PlanContract(
            slug="p1", title="t", objective="o",
            allowed_files=["a.py"]).model_dump()},
        "log": [],
    }
    _wave_execute(deps, state)
    reset_config()
    assert len(prompts) == 1
    assert "Implement this plan contract" in prompts[0]
    assert "KNOWN TRAPS" in prompts[0]
    assert "never block the caller" in prompts[0]


def test_implementer_prompt_unchanged_without_traps_file(tmp_path, monkeypatch):
    monkeypatch.setattr(G, "_pl_transition", lambda *a, **k: None)
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "ckpt.sqlite"))
    from loom.config import reset_config

    reset_config()
    wt = tmp_path / "wt" / "p1"
    wt.mkdir(parents=True)
    prompts: list[str] = []

    def _agent(workspace, prompt, *, model=None, **kw):
        prompts.append(prompt)
        return AgentResult(text="ok", usage=TokenUsage(input_tokens=1, output_tokens=1))

    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    deps = GraphDeps(
        plane=None, engine=engine, run_agent=_agent,
        head_sha=lambda path: "sha", run_lint=lambda cmd, cwd: 0,
        import_smoke=lambda *a: None,
        run_gate2=lambda workspace, contract: (0, ""),
        commit_workspace=lambda path, message: True,
        provision=lambda **kw: Workspace(path=wt, branch="impl/p1",
                                         mode="worktree", lease_id="L1"),
        sleep=lambda s: None, monotonic=lambda: 0.0, now=lambda: 0.0,
    )
    state = {
        "user_id": "u1", "run_id": "r1", "repo_url": "https://x/y",
        "waves": [["p1"]], "wave_index": 0, "failed_plans": [],
        "plane_refs": {"p1": {"project_id": "P", "issue_id": "I"}},
        "plan_contracts": {"p1": PlanContract(
            slug="p1", title="t", objective="o",
            allowed_files=["a.py"]).model_dump()},
        "log": [],
    }
    _wave_execute(deps, state)
    reset_config()
    assert "KNOWN TRAPS" not in prompts[0]


def test_traps_file_within_injection_cap():
    """Regression-lock: the repo's own docs/TRAPS.md must fit the injection cap.
    Content past _TRAPS_MAX_CHARS is silently truncated by _traps_block and never
    reaches builders, so keeping the WHOLE file under the cap is load-bearing, not
    cosmetic — this closes the silent-truncation seam that let ~3KB of doctrine go
    undelivered. (refresh-traps-from-failure-evidence)"""
    repo_root = Path(__file__).resolve().parents[1]
    text = (repo_root / "docs" / "TRAPS.md").read_text()
    assert len(text) <= _TRAPS_MAX_CHARS, (
        f"docs/TRAPS.md is {len(text)} chars > cap {_TRAPS_MAX_CHARS}; the tail is "
        "silently dropped from builder prompts — evict weaker traps to fit."
    )
