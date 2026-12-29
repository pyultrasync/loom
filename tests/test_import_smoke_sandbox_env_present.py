"""sandbox-import-smoke-env-present: the import check recognises a container-built workspace
env (a ``.venv/bin/python`` link that dangles on the host, plus pyvenv.cfg) only when the
import runs in the check container (SIMULATION E14, S1-7).

Hermetic: reuses THE sandbox_run fake (``_Run``) and the host git fake (``_HostGit``) from
tests/test_sandboxed_env_install_import_smoke.py — no real container, interpreter, network
or sleep.
"""
from __future__ import annotations

import os
from functools import partial

import pytest

from loom.config import reset_config
from loom.core import graph
from loom.core.events import EventLedger
from loom.core.import_smoke import _default_import_smoke
from tests.test_sandboxed_env_install_import_smoke import (
    _STATE,
    _deps,
    _HostGit,
    _mode_on,
    _rows,
    _Run,
)

pytestmark = pytest.mark.unit

_SANDBOX_KINDS = {"sandboxed_check_ran", "agent_sandbox_unavailable", "agent_sandbox_call_built"}


@pytest.fixture(autouse=True)
def _fresh_config():
    reset_config()
    yield
    reset_config()


def _ws(tmp_path):
    ws = tmp_path / "ws"
    (ws / ".git").mkdir(parents=True)
    return ws


def _container_env(ws):
    (ws / ".venv" / "bin").mkdir(parents=True)
    (ws / ".venv" / "pyvenv.cfg").write_text("home = /opt/container-only\n")
    os.symlink("/opt/container-only/python3.13", ws / ".venv" / "bin" / "python")


def _host_env(ws):
    (ws / ".venv" / "bin").mkdir(parents=True)
    (ws / ".venv" / "bin" / "python").write_text("#!/bin/sh\n")


def _mode_off(monkeypatch):
    monkeypatch.delenv("AGENT_SANDBOX", raising=False)
    monkeypatch.setenv("CHECK_COMMANDS_WITHHELD_ENV", "false")
    reset_config()


def _setup(tmp_path, ws):
    ledger = EventLedger(tmp_path / "state" / "events.jsonl")
    fake, host = _Run(), _HostGit()
    deps = _deps(ws, ledger, fake)
    deps.import_smoke = partial(_default_import_smoke, run=host)
    return ledger, fake, host, deps


def _host_imports(host) -> list[list[str]]:
    return [argv for argv in host.calls if "-c" in argv]


def test_mode_on_container_env_import_runs_in_container(tmp_path, monkeypatch):
    """E14/S1-7: AGENT_SANDBOX on with a container-built env — the import runs through the
    sandbox_run seam with the workspace interpreter path; the host sees only git reads."""
    _mode_on(monkeypatch)
    ws = _ws(tmp_path)
    _container_env(ws)
    ledger, fake, host, deps = _setup(tmp_path, ws)

    graph._import_smoke_runner(deps, _STATE, "s1")(str(ws), "BASE")

    assert fake.calls[-1][0][-3:] == [str(ws / ".venv" / "bin" / "python"), "-c", "import mod"]
    assert host.calls and all(argv[0] == "git" for argv in host.calls)
    ran = _rows(ledger, "sandboxed_check_ran")
    assert len(ran) == 1
    assert ran[0]["detail"]["label"] == "import_smoke"


def test_mode_off_no_host_interpreter_skips_as_today(tmp_path, monkeypatch):
    """E14/S1-7: AGENT_SANDBOX off, no .venv — the seam is the original object and the
    check skips with a bare return: no import, no container call, no sandbox event."""
    _mode_off(monkeypatch)
    ws = _ws(tmp_path)
    ledger, fake, host, deps = _setup(tmp_path, ws)

    runner = graph._import_smoke_runner(deps, _STATE, "s1")
    assert runner is deps.import_smoke
    assert runner(str(ws), "BASE") is None

    assert all(argv[0] == "git" for argv in host.calls)
    assert _host_imports(host) == []
    assert fake.calls == []
    assert not [r for r in ledger.read() if r["kind"] in _SANDBOX_KINDS]


def test_mode_off_container_only_env_still_skips(tmp_path, monkeypatch):
    """E14/S1-7: AGENT_SANDBOX off with only a container-built env — still skipped exactly
    as today (regression lock: a host-dangling link is never run)."""
    _mode_off(monkeypatch)
    ws = _ws(tmp_path)
    _container_env(ws)
    ledger, fake, host, deps = _setup(tmp_path, ws)

    runner = graph._import_smoke_runner(deps, _STATE, "s1")
    assert runner is deps.import_smoke
    assert runner(str(ws), "BASE") is None

    assert _host_imports(host) == []
    assert fake.calls == []
    assert not [r for r in ledger.read() if r["kind"] in _SANDBOX_KINDS]


def test_mode_off_host_interpreter_runs_as_today(tmp_path, monkeypatch):
    """E14/S1-7: AGENT_SANDBOX off with a host env — the import runs once on the host seam
    under the workspace interpreter, never through the container seam."""
    _mode_off(monkeypatch)
    ws = _ws(tmp_path)
    _host_env(ws)
    _ledger, fake, host, deps = _setup(tmp_path, ws)

    graph._import_smoke_runner(deps, _STATE, "s1")(str(ws), "BASE")

    assert _host_imports(host) == [[str(ws / ".venv" / "bin" / "python"), "-c", "import mod"]]
    assert fake.calls == []


def test_container_env_without_import_run_never_runs_on_host(tmp_path, monkeypatch):
    """E14/S1-7: AGENT_SANDBOX on but a direct call with no import_run — the container-built
    env is not recognised, so the dangling link is never executed on the host."""
    _mode_on(monkeypatch)
    ws = _ws(tmp_path)
    _container_env(ws)
    host = _HostGit()

    _default_import_smoke(str(ws), "BASE", run=host)

    assert _host_imports(host) == []
