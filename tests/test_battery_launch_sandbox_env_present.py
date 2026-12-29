"""Declared-command launch recognises a container-built checkout env under AGENT_SANDBOX.

SIMULATION E14: an environment gap (no checkout interpreter) is a typed refusal, while a
container-built env (dangling bin/python link plus pyvenv.cfg) counts as present only when
AGENT_SANDBOX is on; mode off stays byte-identical to the host-only check.
"""

import os
import sys
from pathlib import Path

import pytest

from loom.battery.command_runner import REASON_NO_INTERPRETER, resolve_declared_program
from loom.config import reset_config

pytestmark = pytest.mark.unit


@pytest.fixture
def sandbox(monkeypatch):
    def _set(on: bool) -> None:
        monkeypatch.setenv("AGENT_SANDBOX", "true" if on else "false")
        reset_config()

    yield _set
    reset_config()


def _seed(tmp_path: Path) -> Path:
    root = tmp_path / "checkout"
    root.mkdir()
    (root / "pyproject.toml").write_text("[project]\nname = 'greet'\n", encoding="utf-8")
    return root


def _module(root: Path) -> None:
    (root / "greet.py").write_text('if __name__ == "__main__":\n    print("hi")\n', encoding="utf-8")


def _package(root: Path) -> None:
    (root / "greet").mkdir()
    (root / "greet" / "__main__.py").write_text('print("hi")\n', encoding="utf-8")


def _container_env(root: Path) -> None:
    (root / ".venv" / "bin").mkdir(parents=True)
    (root / ".venv" / "pyvenv.cfg").write_text("home = /opt/container-only\n", encoding="utf-8")
    os.symlink("/opt/container-only/python3.13", root / ".venv" / "bin" / "python")


def _host_env(root: Path) -> None:
    (root / ".venv" / "bin").mkdir(parents=True)
    os.symlink(sys.executable, root / ".venv" / "bin" / "python")


def _interp(root: Path) -> str:
    return str(root / ".venv" / "bin" / "python")


def test_sandbox_on_container_env_module_accepted(sandbox, tmp_path):
    """E14: mode on accepts a container-built env for a module launch."""
    sandbox(True)
    root = _seed(tmp_path)
    _container_env(root)
    _module(root)
    res = resolve_declared_program(root, "greet", "Ada")
    assert res.reason == ""
    assert res.kind == "module"
    assert res.argv == (_interp(root), "-m", "greet", "Ada")


def test_sandbox_on_container_env_package_accepted(sandbox, tmp_path):
    """E14: mode on accepts a container-built env for a package launch."""
    sandbox(True)
    root = _seed(tmp_path)
    _container_env(root)
    _package(root)
    res = resolve_declared_program(root, "greet", "Ada")
    assert res.reason == ""
    assert res.kind == "package"
    assert res.argv == (_interp(root), "-m", "greet", "Ada")


@pytest.mark.parametrize("layout", [_module, _package])
def test_sandbox_off_no_interpreter_refused(sandbox, tmp_path, layout):
    """E14: mode off with no .venv is today's typed no-interpreter refusal."""
    sandbox(False)
    root = _seed(tmp_path)
    layout(root)
    res = resolve_declared_program(root, "greet", "Ada")
    assert res.argv is None
    assert res.reason == REASON_NO_INTERPRETER
    assert any("(no_checkout_interpreter)" in entry for entry in res.searched)
    assert f"checkout_interpreter: {root}/.venv/bin/python (absent)" in res.searched


def test_sandbox_off_container_env_still_refused(sandbox, tmp_path):
    """E14: mode-off inertness lock -- a container-built env is not accepted."""
    sandbox(False)
    root = _seed(tmp_path)
    _container_env(root)
    _module(root)
    res = resolve_declared_program(root, "greet", "Ada")
    assert res.argv is None
    assert res.reason == REASON_NO_INTERPRETER


@pytest.mark.parametrize(("layout", "kind"), [(_module, "module"), (_package, "package")])
def test_sandbox_off_host_env_accepted(sandbox, tmp_path, layout, kind):
    """E14: mode off still resolves a host-built env."""
    sandbox(False)
    root = _seed(tmp_path)
    _host_env(root)
    layout(root)
    res = resolve_declared_program(root, "greet", "Ada")
    assert res.kind == kind
    assert res.argv[0] == _interp(root)
