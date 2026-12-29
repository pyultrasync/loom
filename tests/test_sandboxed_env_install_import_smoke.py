"""sandboxed-env-install-and-import-check (DARK, AGENT_SANDBOX): the workspace env install and
the per-module import check run in the token-free check container (SIMULATION E14, S1-7).

Hermetic: real git in tmp_path via _make_repo, ONE fake for the GraphDeps.sandbox_run seam
(``_Run``) and a separate host fake serving only the git diff/status reads of the import
check — never a real docker, uv or python process, no sleeps.
"""
from __future__ import annotations

import subprocess
from functools import partial
from pathlib import Path

import pytest

from loom.config import Config, reset_config
from loom.core import graph
from loom.core.agent_sandbox import (
    SANDBOX_RUNTIME_MISSING,
    AgentSandboxUnavailableError,
    build_check_command,
)
from loom.core.events import EventLedger
from loom.core.graph import GraphDeps
from loom.core.import_smoke import _default_import_smoke
from loom.resources import ResourceUnavailableError
from loom.workspace import env_provision
from loom.workspace.isolation import Workspace
from tests.test_workspace_env_provision import _make_repo

pytestmark = pytest.mark.unit

_TOKEN = "sk-ant-oat01-sandboxed-env-test"
_STATE = {"repo_url": "/x", "user_id": "u", "run_id": "r1"}


@pytest.fixture(autouse=True)
def _fresh_config():
    reset_config()
    yield
    reset_config()


class _Run:
    """THE sandbox_run fake: records (argv, kwargs); scripted return code or exception keyed
    by argv[1] ('version', 'image', 'run'), default 0. With make_env set to a workspace path,
    a 'run' call writes <ws>/.venv/bin/python so provisioning reaches the provisioned state."""

    def __init__(self, codes=None, raises=None, make_env: Path | None = None):
        self.codes = codes or {}
        self.raises = raises or {}
        self.make_env = make_env
        self.calls: list[tuple[list[str], dict]] = []

    def __call__(self, argv, **kwargs):
        self.calls.append((list(argv), kwargs))
        key = argv[1]
        if key in self.raises:
            raise self.raises[key]
        if key == "run" and self.make_env is not None:
            py = self.make_env / ".venv" / "bin" / "python"
            py.parent.mkdir(parents=True, exist_ok=True)
            py.write_text("#!/bin/sh\n")
        return subprocess.CompletedProcess(argv, self.codes.get(key, 0), stdout="", stderr="")


class _HostGit:
    """Host fake for the import check's git diff/status reads only."""

    def __init__(self):
        self.calls: list[list[str]] = []

    def __call__(self, argv, **_kwargs):
        self.calls.append(list(argv))
        stdout = "mod.py\n" if "diff" in argv else ""
        return subprocess.CompletedProcess(argv, 0, stdout=stdout, stderr="")


def _mode_on(monkeypatch):
    monkeypatch.setenv("AGENT_SANDBOX", "true")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", _TOKEN)
    reset_config()


def _rows(ledger: EventLedger, kind: str) -> list[dict]:
    return [r for r in ledger.read() if r["kind"] == kind]


def _name(argv: list[str]) -> str:
    return argv[argv.index("--name") + 1]


def _deps(repo: Path, ledger: EventLedger, fake: _Run) -> GraphDeps:
    return GraphDeps(
        plane=None, engine=None, run_agent=lambda *_a, **_k: None,
        provision=lambda **_kw: Workspace(path=repo, branch="b", mode="clone", lease_id="l"),
        ledger=ledger, sandbox_run=fake)


def test_mode_on_install_runs_in_check_container(tmp_path, monkeypatch):
    """E14/S1-7: AGENT_SANDBOX on — the locked-env install runs in the token-free check
    container, after one runtime+image probe, with one sandboxed_check_ran in the run ledger."""
    _mode_on(monkeypatch)
    reset_config()
    repo = _make_repo(tmp_path)
    ledger = EventLedger(tmp_path / "state" / "events.jsonl")
    fake = _Run(make_env=repo)

    graph._provision_ws(_deps(repo, ledger, fake), _STATE, "s1")

    assert fake.calls[0][0][:2] == ["docker", "version"]
    assert fake.calls[1][0][:2] == ["docker", "image"]
    argv, kwargs = fake.calls[-1]
    expected = build_check_command([*env_provision.INSTALL_CMD, "--project", str(repo)],
                                   repo, Config(), base_env={})
    assert argv == expected.argv
    assert _name(argv).startswith("loom-check-")
    for _argv, _kw in fake.calls:
        assert not any(_TOKEN in a for a in _argv)
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in kwargs["env"]
    assert kwargs["cwd"] == str(repo)
    assert kwargs["timeout"] == env_provision.INSTALL_TIMEOUT_SEC
    ran = _rows(ledger, "sandboxed_check_ran")
    assert len(ran) == 1
    assert ran[0]["detail"]["label"] == "workspace_env_install"
    assert len(_rows(ledger, "workspace_env_provisioned")) == 1


def test_mode_on_import_check_runs_in_check_container(tmp_path, monkeypatch):
    """E14/S1-7: AGENT_SANDBOX on — only the per-module import runs in the check container;
    the git diff/status reads stay on the host seam."""
    _mode_on(monkeypatch)
    ws = tmp_path / "ws"
    # A .git DIRECTORY (clone shape): a 'gitdir: /nowhere' .git FILE makes
    # agent_sandbox.worktree_mirror refuse typed while building the container mounts.
    (ws / ".git").mkdir(parents=True)
    py = ws / ".venv" / "bin" / "python"
    py.parent.mkdir(parents=True)
    py.write_text("#!/bin/sh\n")
    ledger = EventLedger(tmp_path / "state" / "events.jsonl")
    fake, host = _Run(), _HostGit()
    deps = _deps(ws, ledger, fake)
    deps.import_smoke = partial(_default_import_smoke, run=host)

    graph._import_smoke_runner(deps, _STATE, "s1")(str(ws), "BASE")

    assert host.calls and all(argv[0] == "git" for argv in host.calls)
    argv, kwargs = fake.calls[-1]
    assert argv[-3:] == [str(py), "-c", "import mod"]
    assert _name(argv).startswith("loom-check-")
    for _argv, _kw in fake.calls:
        assert not any(_TOKEN in a for a in _argv)
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in kwargs["env"]
    assert _TOKEN not in kwargs["env"].values()
    ran = _rows(ledger, "sandboxed_check_ran")
    assert len(ran) == 1
    assert ran[0]["detail"]["label"] == "import_smoke"


_SANDBOX_KINDS = {"sandboxed_check_ran", "agent_sandbox_unavailable", "agent_sandbox_call_built"}


def test_mode_off_paths_unchanged_and_silent(tmp_path, monkeypatch):
    """E14/S1-7: AGENT_SANDBOX and CHECK_COMMANDS_WITHHELD_ENV unset — both seams are the
    original objects, a single-argument installer still gets (ws,), nothing sandboxed fires."""
    monkeypatch.delenv("AGENT_SANDBOX", raising=False)
    monkeypatch.setenv("CHECK_COMMANDS_WITHHELD_ENV", "false")
    reset_config()
    repo = _make_repo(tmp_path)
    ledger = EventLedger(tmp_path / "state" / "events.jsonl")
    fake = _Run()
    installs: list[tuple] = []

    def _installer(ws_path):
        installs.append((ws_path,))
        py = Path(ws_path) / ".venv" / "bin" / "python"
        py.parent.mkdir(parents=True, exist_ok=True)
        py.write_text("#!/bin/sh\n")
        return 0, ""

    deps = _deps(repo, ledger, fake)
    deps.install_locked_env = _installer

    assert graph._import_smoke_runner(deps, _STATE, "s1") is deps.import_smoke
    assert graph._install_runner(deps, _STATE, "s1") is deps.install_locked_env
    graph._provision_ws(deps, _STATE, "s1")

    assert installs == [(str(repo),)]
    assert fake.calls == []
    assert not [r for r in ledger.read() if r["kind"] in _SANDBOX_KINDS]


def _assert_runtime_hold(exc_info, fake: _Run, ledger: EventLedger) -> None:
    exc = exc_info.value
    assert exc.detail["reason"] == SANDBOX_RUNTIME_MISSING
    assert isinstance(exc, ResourceUnavailableError)
    assert not [argv for argv, _kw in fake.calls if argv[1] == "run"]
    held = _rows(ledger, "agent_sandbox_unavailable")
    assert len(held) == 1
    assert held[0]["detail"]["failure_class"] == "environment"


def test_mode_on_runtime_missing_holds_install(tmp_path, monkeypatch):
    """E14/S1-7: AGENT_SANDBOX on, runtime missing — the install raises the typed
    environment hold (never a host run), with no provision-failed row and no work failure."""
    _mode_on(monkeypatch)
    reset_config()
    repo = _make_repo(tmp_path)
    ledger = EventLedger(tmp_path / "state" / "events.jsonl")
    fake = _Run(codes={"version": 1})

    with pytest.raises(AgentSandboxUnavailableError) as exc_info:
        graph._provision_ws(_deps(repo, ledger, fake), _STATE, "s1")

    _assert_runtime_hold(exc_info, fake, ledger)
    assert _rows(ledger, "workspace_env_provision_failed") == []
    assert _rows(ledger, "work_failure") == []


def test_mode_on_runtime_missing_holds_import_check(tmp_path, monkeypatch):
    """E14/S1-7: AGENT_SANDBOX on, runtime missing — the import check raises the typed
    environment hold before any import runs, on the host or in a container."""
    _mode_on(monkeypatch)
    ws = tmp_path / "ws"
    (ws / ".git").mkdir(parents=True)
    py = ws / ".venv" / "bin" / "python"
    py.parent.mkdir(parents=True)
    py.write_text("#!/bin/sh\n")
    ledger = EventLedger(tmp_path / "state" / "events.jsonl")
    fake, host = _Run(codes={"version": 1}), _HostGit()
    deps = _deps(ws, ledger, fake)
    deps.import_smoke = partial(_default_import_smoke, run=host)

    with pytest.raises(AgentSandboxUnavailableError) as exc_info:
        graph._import_smoke_runner(deps, _STATE, "s1")(str(ws), "BASE")

    _assert_runtime_hold(exc_info, fake, ledger)
    assert not [argv for argv in host.calls if "-c" in argv]
