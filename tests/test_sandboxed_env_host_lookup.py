"""Container-built env recognition on the host (SIMULATION E14).

Under AGENT_SANDBOX the locked install runs in a container, so the workspace's
``.venv/bin/python`` is a link to a container-only interpreter that dangles on the host.
``env_provision.env_present`` accepts that env (link + pyvenv.cfg) only when the mode is
on; mode off is exactly today's ``is_file()`` check.

Hermetic: real git in tmp_path, fake installers only — never uv, a container or the network.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from loom.config import reset_config
from loom.core import events
from loom.core.events import EventLedger
from loom.programs import completion_on_idle
from loom.workspace import env_provision
from loom.workspace.env_provision import env_present, provision_locked_env

pytestmark = pytest.mark.unit

_CONTAINER_PYTHON = "/opt/container-only/python3.13"


@pytest.fixture(autouse=True)
def _fresh_config():
    reset_config()
    yield
    reset_config()


def _container_env(root: Path) -> Path:
    """A container-built env as the host sees it: pyvenv.cfg plus a dangling bin/python."""
    env = root / ".venv"
    (env / "bin").mkdir(parents=True, exist_ok=True)
    (env / "pyvenv.cfg").write_text("home = /opt/container-only\n")
    os.symlink(_CONTAINER_PYTHON, env / "bin" / "python")
    return env


def _host_env(root: Path) -> Path:
    """A host-built env: a regular bin/python file plus pyvenv.cfg."""
    env = root / ".venv"
    (env / "bin").mkdir(parents=True, exist_ok=True)
    (env / "pyvenv.cfg").write_text("home = /usr/bin\n")
    (env / "bin" / "python").write_text("#!/bin/sh\n")
    return env


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false",
         *args],
        cwd=cwd, check=True, capture_output=True, text=True).stdout


def _checkout(root: Path) -> Path:
    """A real git checkout carrying both lock markers."""
    ws = root / "ws"
    ws.mkdir(parents=True)
    _git(ws, "init", "-q", "-b", "main")
    (ws / "pyproject.toml").write_text('[project]\nname = "target"\nversion = "0.0.0"\n')
    (ws / "uv.lock").write_text("version = 1\n")
    _git(ws, "add", "-A")
    _git(ws, "commit", "-q", "-m", "seed")
    return ws


def _container_install(ws: str) -> tuple[int, str]:
    return (_container_env(Path(ws)), (0, ""))[1]


def _sandbox(monkeypatch, on: bool) -> None:
    monkeypatch.setenv("AGENT_SANDBOX", "true" if on else "false")
    reset_config()


def _kinds(ledger: EventLedger, kind: str) -> list[dict]:
    return [r for r in ledger.read() if r["kind"] == kind]


def test_container_env_present_when_sandboxed(tmp_path):
    """E14: AGENT_SANDBOX on -> a container-built env (dangling link + pyvenv.cfg) is present."""
    env = _container_env(tmp_path)
    assert env_present(env, sandboxed=True) is True


def test_container_env_absent_when_mode_off(tmp_path):
    """E14 regression lock: mode off -> a container-built env is absent, exactly as today."""
    env = _container_env(tmp_path)
    assert env_present(env, sandboxed=False) is False


def test_host_env_present_both_modes(tmp_path):
    """E14: a host-built env is present whatever the mode."""
    env = _host_env(tmp_path)
    assert env_present(env, sandboxed=True) is True
    assert env_present(env, sandboxed=False) is True


def test_absent_env_both_modes(tmp_path):
    """E14: no .venv, or a dangling link without pyvenv.cfg, is absent in both modes."""
    missing = tmp_path / "none" / ".venv"
    assert env_present(missing, sandboxed=True) is False
    assert env_present(missing, sandboxed=False) is False
    env = tmp_path / "nocfg" / ".venv"
    (env / "bin").mkdir(parents=True)
    os.symlink(_CONTAINER_PYTHON, env / "bin" / "python")
    assert env_present(env, sandboxed=True) is False
    assert env_present(env, sandboxed=False) is False


def test_sandboxed_default_reads_agent_sandbox(tmp_path, monkeypatch):
    """E14: sandboxed=None resolves from config().agent_sandbox (AGENT_SANDBOX)."""
    env = _container_env(tmp_path)
    _sandbox(monkeypatch, True)
    assert env_present(env) is True
    _sandbox(monkeypatch, False)
    assert env_present(env) is False


@pytest.mark.parametrize("on", [True, False])
def test_provision_locked_env_accepts_container_env(tmp_path, monkeypatch, on):
    """E14: provision_locked_env accepts a container-built env under AGENT_SANDBOX; mode off
    keeps today's env_absent_after_install failure."""
    ws = _checkout(tmp_path)
    _sandbox(monkeypatch, on)
    ledger = EventLedger(tmp_path / "state" / "events.jsonl")
    got = provision_locked_env(str(ws), install=_container_install,
                               ledger=ledger, run_id="r1", plan_slug="s1")
    if on:
        assert got == str(ws / ".venv")
        assert len(_kinds(ledger, events.event_workspace_env_provisioned)) == 1
        assert _kinds(ledger, events.event_workspace_env_provision_failed) == []
    else:
        assert got is None
        failed = _kinds(ledger, events.event_workspace_env_provision_failed)
        assert len(failed) == 1
        assert failed[0]["detail"]["reason"] == env_provision.REASON_ENV_ABSENT_AFTER_INSTALL
        assert _kinds(ledger, events.event_workspace_env_provisioned) == []


def test_battery_checkout_accepts_container_env(tmp_path, monkeypatch):
    """E14: the battery-checkout install accepts a container-built env under AGENT_SANDBOX;
    mode off keeps today's env_absent_after_install environment failure."""
    on_root, off_root = tmp_path / "on", tmp_path / "off"
    ws = _checkout(on_root)
    _sandbox(monkeypatch, True)
    ledger = EventLedger(on_root / "state" / "events.jsonl")
    completion_on_idle._provision_checkout(ledger, "p1", ws, _container_install)
    assert len(_kinds(ledger, events.event_battery_env_provisioned)) == 1
    assert _kinds(ledger, events.event_battery_env_provision_failed) == []

    ws = _checkout(off_root)
    _sandbox(monkeypatch, False)
    ledger = EventLedger(off_root / "state" / "events.jsonl")
    with pytest.raises(completion_on_idle._BatteryEnvProvisionError) as exc:
        completion_on_idle._provision_checkout(ledger, "p1", ws, _container_install)
    assert exc.value.reason == env_provision.REASON_ENV_ABSENT_AFTER_INSTALL
    assert _kinds(ledger, events.event_battery_env_provisioned) == []
