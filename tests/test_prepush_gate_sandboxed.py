"""sandbox-full-test-and-prepush-gates (DARK, AGENT_SANDBOX): the prepush full gate (linter +
full test suite) and the recorded battery commands run in the token-free check container
(SIMULATION E14); a battery timeout kills the container and propagates into the existing
timed_out outcome; a missing runtime is an environment hold, never a work failure.

Hermetic: reuses THE sandbox_run fake (``_Run``) from
tests/test_sandboxed_env_install_import_smoke.py and THE prepush fakes (``FakeRunLint``,
``RecordingAgent``) — no new subprocess/docker fake, never a real docker, ruff or pytest
process, no sleeps.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from loom.config import config, reset_config
from loom.core import graph
from loom.core.agent_sandbox import AgentSandboxUnavailableError
from loom.core.contracts import PlanContract
from loom.core.events import EventLedger
from loom.core.graph import GraphDeps
from loom.core.prepush_battery import ScopedCommand
from loom.storage import init_db, make_engine
from loom.workspace.git import run_git
from loom.workspace.isolation import Workspace
from tests.fakes.prepush_gate import FakeRunLint, RecordingAgent
from tests.test_sandboxed_env_install_import_smoke import (
    _TOKEN,
    _assert_runtime_hold,
    _mode_on,
    _name,
    _rows,
    _Run,
)

pytestmark = pytest.mark.unit

_STATE = {"user_id": "u", "run_id": "r1", "program_id": "PG", "brief": {"program": "g"}}
_PLAN = PlanContract(slug="p1", title="t", objective="o", allowed_files=["a.py"])
_REF = {"project_id": "P", "issue_id": "I"}
_IDENT = ["-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]


@pytest.fixture(autouse=True)
def _fresh_config():
    reset_config()
    yield
    reset_config()


def _ws(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    run_git(["init", "--initial-branch=main", str(ws)])
    (ws / ".gitignore").write_text(".venv/\n")
    (ws / "pyproject.toml").write_text("[tool.ruff]\n\n[tool.pytest.ini_options]\n")
    run_git(["-C", str(ws), "add", "-A"])
    run_git(["-C", str(ws), *_IDENT, "commit", "-q", "-m", "seed"])
    bin_dir = ws / ".venv" / "bin"
    bin_dir.mkdir(parents=True)
    for tool in ("ruff", "pytest"):
        (bin_dir / tool).write_text("#!/bin/sh\n")
        (bin_dir / tool).chmod(0o755)
    return ws


def _engine(tmp_path: Path):
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    return engine


def _deps(engine, ledger: EventLedger, fake: _Run, lint: FakeRunLint | None = None) -> GraphDeps:
    deps = GraphDeps(plane=None, engine=engine, run_agent=RecordingAgent(), ledger=ledger,
                     sandbox_run=fake, head_sha=lambda p: "sha",
                     commit_workspace=lambda p, m: True, sleep=lambda s: None,
                     monotonic=lambda: 0.0, now=lambda: 0.0)
    if lint is not None:
        deps.run_lint = lint
    return deps


def _scoped(*_a, **_k) -> list[ScopedCommand]:
    return [ScopedCommand("uc-a", "pytest -q -k uc_a")]


def _battery(monkeypatch) -> None:
    monkeypatch.setenv("SHIP_PREPUSH_BATTERY_COMMANDS", "true")
    reset_config()
    monkeypatch.setattr(graph.prepush_battery, "scope_commands", _scoped)
    monkeypatch.setattr(graph, "_discover_full_gate_cmds", lambda w: [])


def _W(ws: Path) -> Workspace:
    return Workspace(path=ws, branch="b", mode="clone", lease_id="l")


def _ledger(tmp_path: Path, name: str = "events.jsonl") -> EventLedger:
    return EventLedger(tmp_path / "state" / name)


def _container_runs(fake: _Run) -> list[tuple[list[str], dict]]:
    return [(argv, kw) for argv, kw in fake.calls if argv[1] == "run"]


def _assert_token_free(argv: list[str], kwargs: dict) -> None:
    assert not any(_TOKEN in a for a in argv)
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in kwargs["env"]
    assert _TOKEN not in kwargs["env"].values()


def test_mode_on_prepush_battery_runs_in_check_container(tmp_path, monkeypatch):
    """E14: AGENT_SANDBOX on — the recorded battery command runs in the token-free check
    container (label 'prepush') under its hard timeout."""
    _mode_on(monkeypatch)
    _battery(monkeypatch)
    ws = _ws(tmp_path)
    ledger = _ledger(tmp_path)
    fake = _Run()

    result = graph._prepush_gate(_deps(_engine(tmp_path), ledger, fake), _STATE, _W(ws),
                                 _PLAN, "p1", _REF)

    assert result[0] is True
    runs = _container_runs(fake)
    assert len(runs) == 1
    argv, kwargs = runs[0]
    assert argv[0] == "docker"
    assert _name(argv).startswith("loom-check-")
    assert str(ws / ".venv" / "bin" / "pytest") in argv
    assert "timeout" in kwargs
    _assert_token_free(argv, kwargs)
    ran = _rows(ledger, "sandboxed_check_ran")
    assert len(ran) == 1
    assert ran[0]["detail"]["label"] == "prepush"
    assert len(_rows(ledger, "ship_prepush_battery_command_ran")) == 1


def test_mode_on_battery_timeout_kills_container_and_propagates(tmp_path, monkeypatch):
    """E14: AGENT_SANDBOX on, battery command times out — run_check kills the container by
    name and re-raises; the gate records the existing timed_out outcome and fails."""
    _mode_on(monkeypatch)
    _battery(monkeypatch)
    ws = _ws(tmp_path)
    engine = _engine(tmp_path)

    def _timeout_fake() -> _Run:
        return _Run(raises={"run": subprocess.TimeoutExpired(cmd="docker", timeout=5)})

    fake = _timeout_fake()
    runner = graph._check_cmd_runner(_deps(engine, _ledger(tmp_path, "a.jsonl"), fake),
                                     _STATE, "p1", "prepush", sandbox_ws=str(ws))
    with pytest.raises(subprocess.TimeoutExpired):
        runner([str(ws / ".venv" / "bin" / "pytest")], str(ws), timeout_sec=5)
    run_idx = next(i for i, (argv, _kw) in enumerate(fake.calls) if argv[1] == "run")
    assert fake.calls[run_idx + 1][0] == ["docker", "kill", _name(fake.calls[run_idx][0])]

    fake = _timeout_fake()
    ledger = _ledger(tmp_path, "b.jsonl")
    gate = graph._prepush_gate(_deps(engine, ledger, fake), _STATE, _W(ws), _PLAN, "p1", _REF)

    assert gate[0] is False
    runs = [i for i, (argv, _kw) in enumerate(fake.calls) if argv[1] == "run"]
    assert runs
    for i in runs:
        assert fake.calls[i + 1][0] == ["docker", "kill", _name(fake.calls[i][0])]
    assert _rows(ledger, "ship_prepush_battery_command_timed_out")
    assert _rows(ledger, "agent_sandbox_container_killed")
    ran = _rows(ledger, "sandboxed_check_ran")
    assert ran
    assert all(r["detail"]["outcome"] == "timed_out" for r in ran)
    assert all(r["detail"]["label"] == "prepush" for r in ran)


def test_mode_on_missing_runtime_holds_environment(tmp_path, monkeypatch):
    """E14: AGENT_SANDBOX on, runtime missing — the prepush gate raises the typed
    environment hold before any check runs; no repair round, no work failure."""
    _mode_on(monkeypatch)
    ws = _ws(tmp_path)
    ledger = _ledger(tmp_path)
    fake = _Run(codes={"version": 1})
    deps = _deps(_engine(tmp_path), ledger, fake)
    assert len(graph._discover_full_gate_cmds(str(ws))) == 2

    with pytest.raises(AgentSandboxUnavailableError) as exc_info:
        graph._prepush_gate(deps, _STATE, _W(ws), _PLAN, "p1", _REF)

    _assert_runtime_hold(exc_info, fake, ledger)
    for kind in ("work_failure", "prepush_gate_repair_iteration", "prepush_gate_exhausted"):
        assert _rows(ledger, kind) == []
    assert deps.run_agent.calls == []


def test_mode_on_full_test_gate_runs_in_check_container(tmp_path, monkeypatch):
    """E14: AGENT_SANDBOX on, battery off — the repo's linter and full test suite each run
    in the token-free check container (label 'prepush')."""
    _mode_on(monkeypatch)
    monkeypatch.delenv("SHIP_PREPUSH_BATTERY_COMMANDS", raising=False)
    reset_config()
    ws = _ws(tmp_path)
    ledger = _ledger(tmp_path)
    fake = _Run()

    result = graph._prepush_gate(_deps(_engine(tmp_path), ledger, fake), _STATE, _W(ws),
                                 _PLAN, "p1", _REF)

    assert result == (True, None, "", ["prepush gate passed (p1)"])
    runs = _container_runs(fake)
    assert len(runs) == 2
    bin_dir = ws / ".venv" / "bin"
    assert runs[0][0][-3:] == [str(bin_dir / "ruff"), "check", "."]
    assert runs[1][0][-1:] == [str(bin_dir / "pytest")]
    for argv, kwargs in runs:
        _assert_token_free(argv, kwargs)
    ran = _rows(ledger, "sandboxed_check_ran")
    assert len(ran) == 2
    assert all(r["detail"]["label"] == "prepush" for r in ran)


def test_mode_off_prepush_gates_stay_host(tmp_path, monkeypatch):
    """E14: AGENT_SANDBOX and CHECK_COMMANDS_WITHHELD_ENV unset — the prepush runner is
    deps.run_lint itself, the call shapes are unchanged and nothing sandboxed fires."""
    monkeypatch.delenv("AGENT_SANDBOX", raising=False)
    monkeypatch.setenv("CHECK_COMMANDS_WITHHELD_ENV", "false")
    monkeypatch.setenv("SHIP_PREPUSH_BATTERY_COMMANDS", "true")
    reset_config()
    monkeypatch.setattr(graph.prepush_battery, "scope_commands", _scoped)
    ws = _ws(tmp_path)
    ledger = _ledger(tmp_path)
    lint, fake = FakeRunLint(), _Run()
    deps = _deps(_engine(tmp_path), ledger, fake, lint=lint)

    assert graph._check_cmd_runner(deps, _STATE, "p1", "prepush",
                                   sandbox_ws=str(ws)) is deps.run_lint
    result = graph._prepush_gate(deps, _STATE, _W(ws), _PLAN, "p1", _REF)

    assert result[0] is True
    bin_dir = ws / ".venv" / "bin"
    cmds = [cmd for cmd, _cwd, _kw in lint.calls]
    assert [str(bin_dir / "ruff"), "check", "."] in cmds
    assert [str(bin_dir / "pytest")] in cmds
    assert any(cmd[0] == str(bin_dir / "pytest") and "uc_a" in cmd for cmd in cmds)
    for _cmd, _cwd, kw in lint.calls:
        assert "run" not in kw and "env" not in kw
    assert lint.battery_calls()
    for _cmd, _cwd, kw in lint.battery_calls():
        assert kw == {"timeout_sec": config().ship_prepush_battery_command_timeout_sec}
    assert fake.calls == []
    kinds = {"sandboxed_check_ran", "agent_sandbox_unavailable", "agent_sandbox_call_built"}
    assert not [r for r in ledger.read() if r["kind"] in kinds]
