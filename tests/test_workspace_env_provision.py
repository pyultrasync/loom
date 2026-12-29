"""Locked-env provisioning for run workspaces (SIMULATION E14, always on).

Hermetic: real git in tmp_path, ONE fake installer (``FakeInstaller``) or a fake
``run`` for the default installer seam — never a real ``uv``, never the network.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from loom.config import reset_config
from loom.core import events, graph, import_smoke
from loom.core.events import EventLedger
from loom.core.graph import GraphDeps
from loom.gate2.checks import _changed_set
from loom.workspace import env_provision
from loom.workspace.env_provision import (
    INSTALL_TIMEOUT_SEC,
    _default_install_locked_env,
    provision_locked_env,
)
from loom.workspace.git import GitError
from loom.workspace.isolation import Workspace

pytestmark = pytest.mark.unit

_PYPROJECT = """[project]
name = "target"
version = "0.0.0"

[tool.ruff]
line-length = 100

[tool.pytest.ini_options]
addopts = "-q"
"""


class FakeInstaller:
    """THE fake installer: records calls, optionally raises, optionally builds a venv."""

    def __init__(self, code=0, output="", raises=None, make_env=True):
        self.code = code
        self.output = output
        self.raises = raises
        self.make_env = make_env
        self.calls: list[str] = []

    def __call__(self, ws_path: str) -> tuple[int, str]:
        self.calls.append(ws_path)
        if self.raises is not None:
            raise self.raises
        if self.make_env:
            env = Path(ws_path) / ".venv"
            (env / "bin").mkdir(parents=True, exist_ok=True)
            for name in ("python", "ruff", "pytest"):
                b = env / "bin" / name
                b.write_text("#!/bin/sh\n")
                b.chmod(0o755)
            (env / "lib" / "site").mkdir(parents=True, exist_ok=True)
            (env / "lib" / "site" / "mod.py").write_text("X = 1\n")
        return self.code, self.output


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false",
         *args],
        cwd=cwd, check=True, capture_output=True, text=True).stdout


def _make_repo(root: Path, *, lock: bool = True) -> Path:
    repo = root / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "pyproject.toml").write_text(_PYPROJECT)
    if lock:
        (repo / "uv.lock").write_text("version = 1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "seed")
    return repo


def _exclude_path(ws: Path) -> Path:
    raw = _git(ws, "rev-parse", "--git-path", "info/exclude").strip()
    p = Path(raw)
    return p if p.is_absolute() else ws / p


def _status(ws: Path) -> str:
    return _git(ws, "status", "--porcelain", "--untracked-files=all")


def _kinds(ledger: EventLedger, kind: str) -> list[dict]:
    return [r for r in ledger.read() if r["kind"] == kind]


@pytest.fixture
def repo(tmp_path):
    return _make_repo(tmp_path)


@pytest.fixture
def ledger(tmp_path):
    return EventLedger(tmp_path / "state" / "events.jsonl")


@pytest.fixture(autouse=True)
def _fresh_config():
    reset_config()
    yield
    reset_config()


def _provision(ws: Path, fake, ledger):
    return provision_locked_env(str(ws), install=fake, ledger=ledger,
                                run_id="r1", plan_slug="s1")


def _deps(repo: Path, ledger, fake) -> GraphDeps:
    return GraphDeps(
        plane=None, engine=None, run_agent=lambda *_a, **_k: None,
        provision=lambda **_kw: Workspace(path=repo, branch="b", mode="clone", lease_id="l"),
        ledger=ledger, install_locked_env=fake)


_STATE = {"repo_url": "/x", "user_id": "u", "run_id": "r1"}


def test_old_setting_off_still_provisions(repo, ledger, monkeypatch):
    """E14: a leftover WORKSPACE_ENV_PROVISION off value is ignored — the env is installed."""
    monkeypatch.setenv("WORKSPACE_ENV_PROVISION", "false")
    reset_config()
    fake = FakeInstaller()
    graph._provision_ws(_deps(repo, ledger, fake), _STATE, "s1")
    assert fake.calls == [str(repo)]
    provisioned = _kinds(ledger, events.event_workspace_env_provisioned)
    assert len(provisioned) == 1
    assert provisioned[0]["detail"]["env_path"] == str(repo / ".venv")


def test_no_locked_env_skip_is_typed(tmp_path, ledger):
    """E14: workspace-locked-env-provision — a repo without uv.lock is a typed skip."""
    repo = _make_repo(tmp_path, lock=False)
    fake = FakeInstaller()
    assert _provision(repo, fake, ledger) is None
    assert fake.calls == []
    skipped = _kinds(ledger, events.event_workspace_env_provision_skipped)
    assert len(skipped) == 1
    assert skipped[0]["detail"]["reason"] == "no_locked_env"
    assert skipped[0]["detail"]["missing"] == ["uv.lock"]


@pytest.mark.parametrize(("fake", "reason", "extra"), [
    (FakeInstaller(code=2, output="boom", make_env=False), "install_nonzero_exit",
     {"exit_code": 2, "output_tail": "boom"}),
    (FakeInstaller(raises=FileNotFoundError("uv")), "installer_absent", {"installer": "uv"}),
    (FakeInstaller(raises=subprocess.TimeoutExpired("uv", 1)), "install_timeout",
     {"timeout_sec": INSTALL_TIMEOUT_SEC}),
    (FakeInstaller(code=0, make_env=False), "env_absent_after_install", {}),
], ids=["nonzero", "absent", "timeout", "no-env"])
def test_install_failures_are_environment_class(repo, ledger, fake, reason, extra):
    """E14: workspace-locked-env-provision — every install failure is ENVIRONMENT, never work."""
    fake.calls = []
    assert _provision(repo, fake, ledger) is None
    failed = _kinds(ledger, events.event_workspace_env_provision_failed)
    assert len(failed) == 1
    detail = failed[0]["detail"]
    assert detail["reason"] == reason
    assert detail["failure_class"] == "environment"
    for k, v in extra.items():
        assert detail[k] == v
    assert _kinds(ledger, "work_failure") == []
    assert _kinds(ledger, events.event_workspace_env_provisioned) == []


def test_provision_ws_failure_does_not_raise(repo, ledger):
    """E14: workspace-locked-env-provision — an install failure never raises ProvisioningStageError."""
    fake = FakeInstaller(code=1, output="nope", make_env=False)
    ws = graph._provision_ws(_deps(repo, ledger, fake), _STATE, "s1")
    assert ws.path == repo
    assert fake.calls == [str(repo)]
    assert len(_kinds(ledger, events.event_workspace_env_provision_failed)) == 1


@pytest.mark.slow
def test_env_dir_excluded_clone_repo(repo, ledger):
    """E14: workspace-locked-env-provision — the env dir is diff-invisible in a clone."""
    base_sha = _git(repo, "rev-parse", "HEAD").strip()
    assert _provision(repo, FakeInstaller(), ledger) == str(repo / ".venv")
    assert ".venv/" in (repo / ".git" / "info" / "exclude").read_text().splitlines()
    assert _status(repo) == ""
    assert not any(p.startswith(".venv") for p in _changed_set(str(repo), base_sha))
    assert graph._default_commit_workspace(str(repo), "m") is False


@pytest.mark.slow
def test_env_dir_excluded_linked_worktree(repo, ledger, tmp_path):
    """E14: workspace-locked-env-provision — linked worktree uses the common exclude, idempotent."""
    wt = tmp_path / "wt"
    _git(repo, "worktree", "add", "-q", "-b", "w", str(wt))
    fake = FakeInstaller()
    assert _provision(wt, fake, ledger) == str(wt / ".venv")
    assert _provision(wt, fake, ledger) == str(wt / ".venv")
    assert _status(wt) == ""
    common = _exclude_path(wt)
    assert common.resolve() == (repo / ".git" / "info" / "exclude").resolve()
    assert common.read_text().splitlines().count(".venv/") == 1


def test_exclude_written_before_install(repo, ledger):
    """E14: workspace-locked-env-provision — exclude is in place BEFORE the installer runs."""

    class OrderCheckingInstaller(FakeInstaller):
        def __call__(self, ws_path):
            lines = _exclude_path(Path(ws_path)).read_text().splitlines()
            assert ".venv/" in lines
            return super().__call__(ws_path)

    fake = OrderCheckingInstaller()
    assert _provision(repo, fake, ledger) == str(repo / ".venv")
    assert fake.calls == [str(repo)]


def test_exclude_unwritable_refuses_install(repo, ledger, monkeypatch):
    """E14: workspace-locked-env-provision — no exclude, no install (never a diff-visible env)."""

    def _boom(*_a, **_k):
        raise GitError(["git"], 128, "x")

    monkeypatch.setattr(env_provision, "run_git", _boom)
    fake = FakeInstaller()
    assert _provision(repo, fake, ledger) is None
    assert fake.calls == []
    failed = _kinds(ledger, events.event_workspace_env_provision_failed)
    assert len(failed) == 1
    assert failed[0]["detail"]["reason"] == "exclude_unwritable"
    assert failed[0]["detail"]["failure_class"] == "environment"


def test_checks_resolve_provisioned_env(repo, ledger):
    """E14: workspace-locked-env-provision — lint, full gate, import smoke find the env unchanged."""
    assert _provision(repo, FakeInstaller(), ledger) is not None
    ws = str(repo)
    assert graph._discover_lint_cmd(ws) == [str(repo / ".venv/bin/ruff"), "check", "."]
    assert [str(repo / ".venv/bin/pytest")] in graph._discover_full_gate_cmds(ws)
    assert import_smoke._interpreter(ws) == str(repo / ".venv/bin/python")


def test_checks_skip_when_env_not_provisioned(repo, ledger):
    """E14: workspace-locked-env-provision — a failed provision keeps today's fail-soft skips."""
    assert _provision(repo, FakeInstaller(make_env=False), ledger) is None
    ws = str(repo)
    assert graph._discover_lint_cmd(ws) is None
    assert graph._discover_full_gate_cmds(ws) == []
    assert import_smoke._interpreter(ws) is None


def test_default_installer_seam(tmp_path):
    """E14: workspace-locked-env-provision — the default installer runs `uv sync --frozen` via the seam."""
    seen: dict = {}

    def fake_run(argv, **kwargs):
        seen["argv"] = argv
        seen.update(kwargs)
        return subprocess.CompletedProcess(argv, 3, stdout="out", stderr="err")

    assert _default_install_locked_env(str(tmp_path), run=fake_run) == (3, "outerr")
    assert seen["argv"] == ["uv", "sync", "--frozen", "--project", str(tmp_path)]
    assert seen["cwd"] == str(tmp_path)
    assert seen["timeout"] == INSTALL_TIMEOUT_SEC
