"""sandbox-lint-and-collection-gates (DARK, AGENT_SANDBOX): the lint gate and the pinned
selector collect-only gate run the target repo's check commands in the token-free check
container (SIMULATION E14); the prepush shape (no sandbox_ws) stays on the host.

Hermetic: reuses THE sandbox_run fake (``_Run``) from
tests/test_sandboxed_env_install_import_smoke.py — no new subprocess/docker fake, never a
real docker, ruff or pytest process, no sleeps.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from loom.config import reset_config
from loom.core import graph
from loom.core.contracts import PlanContract
from loom.core.events import EventLedger
from loom.core.graph import GraphDeps
from loom.core.prepush_battery import ScopedCommand
from loom.workspace.git import run_git
from loom.workspace.isolation import Workspace
from tests.test_sandboxed_env_install_import_smoke import _TOKEN, _mode_on, _name, _rows, _Run

pytestmark = pytest.mark.unit

_STATE = {"run_id": "r1", "user_id": "u"}
_IDENT = ["-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
_PLAN = PlanContract(slug="p1", title="t", objective="o", allowed_files=["a.py"])


@pytest.fixture(autouse=True)
def _fresh_config():
    reset_config()
    yield
    reset_config()


def _ws(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    # A real repo with a .git DIRECTORY (clone shape): the container mounts build without a
    # mirror lookup, and the collect gate's snapshot/restore can read HEAD.
    run_git(["init", "--initial-branch=main", str(ws)])
    (ws / ".gitignore").write_text(".venv/\n")
    (ws / "pyproject.toml").write_text("[tool.ruff]\n")
    run_git(["-C", str(ws), "add", "-A"])
    run_git(["-C", str(ws), *_IDENT, "commit", "-q", "-m", "seed"])
    bin_dir = ws / ".venv" / "bin"
    bin_dir.mkdir(parents=True)
    for tool in ("ruff", "pytest"):
        (bin_dir / tool).write_text("#!/bin/sh\n")
        (bin_dir / tool).chmod(0o755)
    return ws


def _deps(ws: Path, ledger: EventLedger, fake: _Run) -> GraphDeps:
    return GraphDeps(plane=None, engine=None, run_agent=lambda *_a, **_k: None,
                     ledger=ledger, sandbox_run=fake)


def _container_runs(fake: _Run) -> list[tuple[list[str], dict]]:
    return [(argv, kw) for argv, kw in fake.calls if argv[1] == "run"]


def _assert_token_free(argv: list[str], kwargs: dict) -> None:
    assert not any(_TOKEN in a for a in argv)
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in kwargs["env"]
    assert _TOKEN not in kwargs["env"].values()


def test_mode_on_lint_gate_runs_in_check_container(tmp_path, monkeypatch):
    """E14: AGENT_SANDBOX on — the lint autofix and check both run in the token-free check
    container, one sandboxed_check_ran (label 'lint') per call."""
    _mode_on(monkeypatch)
    ws = _ws(tmp_path)
    ledger = EventLedger(tmp_path / "state" / "events.jsonl")
    fake = _Run()
    deps = _deps(ws, ledger, fake)

    logs = graph._lint_gate(deps, _STATE,
                            Workspace(path=ws, branch="b", mode="clone", lease_id="l"),
                            _PLAN, "p1")

    assert "lint gate passed (p1)" in logs
    runs = _container_runs(fake)
    assert len(runs) == 2
    for argv, kwargs in runs:
        assert argv[0] == "docker"
        assert _name(argv).startswith("loom-check-")
        _assert_token_free(argv, kwargs)
    ruff = ws / ".venv" / "bin" / "ruff"
    assert runs[-1][0][-3:] == [str(ruff), "check", "."]
    ran = _rows(ledger, "sandboxed_check_ran")
    assert len(ran) == 2
    assert all(r["detail"]["label"] == "lint" for r in ran)


@pytest.fixture(autouse=True)
def _pin_check_commands_withheld_env_off(monkeypatch):
    """Pin CHECK_COMMANDS_WITHHELD_ENV off (it defaults on): these tests assert the host-env
    run_lint / import-smoke call shape and event counts of the switch-off path."""
    from loom.config import reset_config
    monkeypatch.setenv("CHECK_COMMANDS_WITHHELD_ENV", "false")
    reset_config()


def test_mode_on_selector_collect_runs_in_check_container(tmp_path, monkeypatch):
    """E14: AGENT_SANDBOX on — the pinned selector collect-only runs in the token-free check
    container with the resolved workspace pytest and the gate's timeout."""
    _mode_on(monkeypatch)
    ws = _ws(tmp_path)
    ledger = EventLedger(tmp_path / "state" / "events.jsonl")
    fake = _Run()
    deps = _deps(ws, ledger, fake)

    result = graph._collect_selectors(
        deps, _STATE, "p1", str(ws), [ScopedCommand("uc-a", "pytest -q -k uc_a")],
        emit=lambda _k, _d: None, round_=0, tainted=set())

    assert result == (0, "")
    runs = _container_runs(fake)
    assert len(runs) == 1
    argv, kwargs = runs[0]
    assert argv[0] == "docker"
    assert _name(argv).startswith("loom-check-")
    assert str(ws / ".venv" / "bin" / "pytest") in argv
    assert "--collect-only" in argv
    _assert_token_free(argv, kwargs)
    assert "timeout" in kwargs
    ran = _rows(ledger, "sandboxed_check_ran")
    assert len(ran) == 1
    assert ran[0]["detail"]["label"] == "selector_collect"


def test_mode_off_gates_host_and_silent(tmp_path, monkeypatch):
    """E14: AGENT_SANDBOX off — _check_cmd_runner returns deps.run_lint itself even with
    sandbox_ws given; the lint gate runs on the host seam, the sandbox fake is never called
    and no sandbox event is ledgered."""
    monkeypatch.delenv("AGENT_SANDBOX", raising=False)
    monkeypatch.setenv("CHECK_COMMANDS_WITHHELD_ENV", "false")
    reset_config()
    ws = _ws(tmp_path)
    ledger = EventLedger(tmp_path / "state" / "events.jsonl")
    fake = _Run()
    deps = _deps(ws, ledger, fake)

    assert graph._check_cmd_runner(deps, _STATE, "p1", "lint", sandbox_ws=str(ws)) is deps.run_lint

    host_calls: list[tuple[list[str], str]] = []
    deps.run_lint = lambda cmd, cwd: host_calls.append((cmd, cwd)) or (0, "")
    logs = graph._lint_gate(deps, _STATE,
                            Workspace(path=ws, branch="b", mode="clone", lease_id="l"),
                            _PLAN, "p1")

    assert "lint gate passed (p1)" in logs
    assert len(host_calls) == 2
    assert fake.calls == []
    sandbox_kinds = {"sandboxed_check_ran", "agent_sandbox_unavailable",
                     "agent_sandbox_call_built"}
    assert not [r for r in ledger.read() if r["kind"] in sandbox_kinds]


def test_mode_on_prepush_shape_stays_host(tmp_path, monkeypatch):
    """E14: AGENT_SANDBOX on but no sandbox_ws (the prepush call shape) — the runner is
    deps.run_lint itself and the sandbox fake is never called (sibling plan boundary)."""
    _mode_on(monkeypatch)
    ws = _ws(tmp_path)
    ledger = EventLedger(tmp_path / "state" / "events.jsonl")
    fake = _Run()
    deps = _deps(ws, ledger, fake)

    assert graph._check_cmd_runner(deps, _STATE, "p1", "prepush") is deps.run_lint
    assert fake.calls == []
