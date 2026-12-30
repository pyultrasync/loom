"""AGENT_PERMISSION_MODE: loom passes the developer's chosen Claude Code permission mode to every
agent, and a build whose tools were refused stops as a setup problem instead of a failure.
Matrix: S1-4 (run_agent seam), E14 (environment hold)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from loom.config import Config, config, reset_config
from loom.core import transports
from loom.core.graph_main import main
from loom.storage import RunStatus
from tests.test_graph_gates import (
    FakeAgent,
    _graph_values,
    _issue_state,
    _make_deps,
    _pid,
    _plan,
    _roadmap_json,
    _run_row,
    _seed_run,
)
from tests.test_transports import SAMPLE, FakeProc, FakeRun, _ws

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[1]
_SETTING = "AGENT_PERMISSION_MODE"
_REFUSED = "agent_permission_refused"
_TODAY_ARGS = ["-p", "hi", "--output-format", "json", "--model", "m"]
_DENIALS = [
    {"tool_name": "Write", "tool_use_id": "t1",
     "tool_input": {"file_path": "a.py", "content": "PRIVATE"}},
    {"tool_name": "Bash", "tool_use_id": "t2", "tool_input": {"command": "echo PRIVATE"}},
    {"tool_name": "Write", "tool_use_id": "t3",
     "tool_input": {"file_path": "b.py", "content": "PRIVATE"}},
]


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "ckpt.sqlite"))
    monkeypatch.setenv("BOARD_BACKEND", "plane")
    monkeypatch.setattr("loom.core.graph.provision_locked_env", lambda *_a, **_k: None)
    reset_config()
    yield monkeypatch
    reset_config()


def _argv(tmp_path, monkeypatch, value, *, sandbox):
    """The command the one subprocess seam receives for an agent call."""
    if value is None:
        monkeypatch.delenv(_SETTING, raising=False)
    else:
        monkeypatch.setenv(_SETTING, value)
    monkeypatch.setenv("AGENT_SANDBOX", "true" if sandbox else "false")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "fake-token")
    probes = [FakeProc(0), FakeProc(0)] if sandbox else []
    fake = FakeRun(*probes, FakeProc(0, SAMPLE))
    transports.run_agent(_ws(tmp_path), "hi", model="m", run=fake, cfg=Config(),
                         emit=lambda _kind, _detail: None)
    return fake.calls[-1][0]


def _drive(tmp_path, *, denials, changed):
    """Run r1 with every building-agent call answered through the real run_agent."""
    reply = json.dumps({**json.loads(SAMPLE), "permission_denials": denials})
    planner = FakeAgent([_roadmap_json(_plan("p1", ["a.py"]))])
    prompts: list[str] = []

    def agent(workspace, prompt, *, model, **kwargs):
        if model != config().implementer_model:
            return planner(workspace, prompt, model=model, **kwargs)
        prompts.append(prompt)
        return transports.run_agent(workspace, prompt, model=model,
                                    run=FakeRun(FakeProc(0, reply)))

    deps, plane, _, engine = _make_deps(tmp_path, agent)
    deps.workspace_changed = lambda _path, _base: changed
    _seed_run(engine)
    main(["--run", "r1"], deps=deps)
    return deps, plane, engine, planner, prompts


def _kinds(deps) -> list[str]:
    return [row["kind"] for row in deps.ledger.read()]


@pytest.mark.parametrize("sandbox", [False, True])
def test_mode_reaches_the_agent_command(tmp_path, monkeypatch, sandbox):
    """S1-4: the chosen mode ends the agent command, in and out of the container."""
    argv = _argv(tmp_path, monkeypatch, "acceptEdits", sandbox=sandbox)
    assert argv[-4:] == ["--model", "m", "--permission-mode", "acceptEdits"]
    assert (argv[1] == "run") is sandbox


@pytest.mark.parametrize("sandbox", [False, True])
@pytest.mark.parametrize("value", [None, "", "  "])
def test_unset_or_blank_passes_nothing(tmp_path, monkeypatch, value, sandbox):
    """S1-4: without a chosen mode the command is the one loom has always sent."""
    argv = _argv(tmp_path, monkeypatch, value, sandbox=sandbox)
    assert argv[-6:] == _TODAY_ARGS
    assert "--permission-mode" not in argv
    if not sandbox:
        assert argv == [Config().claude_bin, *_TODAY_ARGS]


def test_every_agent_goes_through_the_one_command_builder():
    """S1-4: no second place under loom/ builds a Claude command that could miss the mode."""
    users = {path.relative_to(_ROOT).as_posix() for path in (_ROOT / "loom").rglob("*.py")
             if ".claude_bin" in path.read_text(encoding="utf-8")}
    assert users == {"loom/core/transports.py"}


@pytest.mark.parametrize("decision", ["true", "false"])
@pytest.mark.parametrize(("mode", "shown"), [("", "not set"), ("acceptEdits", "acceptEdits")])
def test_refused_build_stops_as_a_setup_problem(tmp_path, env, mode, shown, decision):
    """E14: refused tools and nothing built hold the run and name the setting to change."""
    env.setenv(_SETTING, mode)
    env.setenv("UNCHANGED_WORKSPACE_DECISION", decision)
    reset_config()
    deps, plane, engine, planner, prompts = _drive(tmp_path, denials=_DENIALS, changed=False)

    assert (planner.calls, len(prompts)) == (1, 1)
    run = _run_row(engine)
    assert run.status == RunStatus.resource_paused
    assert run.pending_gate["kind"] == _REFUSED
    assert run.pending_gate["failure_class"] == "environment"
    message = run.pending_gate["message"]
    assert f"AGENT_PERMISSION_MODE is {shown}." in message
    assert "Bash, Write" in message
    assert "--resume r1" in message

    rows = deps.ledger.read()
    (event,) = [row for row in rows if row["kind"] == _REFUSED]
    assert event["plan_slug"] == "p1"
    assert event["detail"] == {"failure_class": "environment", "refused_tools": ["Bash", "Write"],
                               "permission_mode": mode, "message": message}
    assert not {"work_failure", "run_failure", "plan_dropped",
                "unchanged_workspace_decided"} & set(_kinds(deps))
    assert "PRIVATE" not in json.dumps(rows)
    assert not _graph_values(deps).get("failed_plans")

    ((issue_id, comments),) = plane.comments.items()
    (comment,) = comments
    assert _SETTING in comment.comment_html
    assert "PRIVATE" not in comment.comment_html
    assert _issue_state(plane, _pid(plane), issue_id) == "Blocked"


def test_stopped_run_continues_after_the_setting_changes(tmp_path, env):
    """E14: once the agent may work, --resume builds the same plan and reaches approval."""
    deps, _, engine, planner, _ = _drive(tmp_path, denials=_DENIALS, changed=False)
    assert _run_row(engine).status == RunStatus.resource_paused

    deps.run_agent = planner
    deps.workspace_changed = lambda _path, _base: True
    assert main(["--resume", "r1"], deps=deps) == 0
    assert _run_row(engine).status == RunStatus.awaiting_approval


@pytest.mark.usefixtures("env")
def test_unchanged_build_without_a_refusal_is_repaired_as_before(tmp_path):
    """E14: with no refusal an unchanged build still gets its one repair, then fails as work."""
    deps, _, engine, _, prompts = _drive(tmp_path, denials=[], changed=False)
    assert len(prompts) == 2
    assert "UNCHANGED" in prompts[1]
    assert "work_failure" in _kinds(deps)
    assert _REFUSED not in _kinds(deps)
    assert _run_row(engine).status == RunStatus.failed


@pytest.mark.usefixtures("env")
def test_refusal_with_a_changed_workspace_goes_on_as_before(tmp_path):
    """E14: a refused tool does not stop a build that still produced a change."""
    deps, _, engine, _, prompts = _drive(tmp_path, denials=_DENIALS, changed=True)
    assert len(prompts) == 1
    assert _REFUSED not in _kinds(deps)
    assert _run_row(engine).status == RunStatus.awaiting_approval


def test_env_example_lists_the_setting_blank():
    """The example file offers the setting once and chooses no mode for the developer."""
    lines = (_ROOT / ".env.example").read_text(encoding="utf-8").splitlines()
    assert lines.count(f"{_SETTING}=") == 1
