"""Hermetic tests for battery-installer-withheld-env: with BATTERY_DECLARED_COMMAND_WITHHELD_ENV
on, the completion-battery checkout's default locked-env installer runs with
transports.build_withheld_env() (server-only variables withheld) and emits one typed
battery_env_install_env_withheld per install; off, the installer call is byte-identical to
env_provision._default_install_locked_env(ws, run=subprocess.run).

SIMULATION program-execution matrix: P-EXEC (finished program -> battery -> proof);
E14 (environment provisioning stays environment-class)."""
from __future__ import annotations

import os
import subprocess

import pytest

from loom.config import reset_config
from loom.core.events import (
    EventLedger,
    event_battery_env_install_env_withheld,
    event_battery_env_provisioned,
)
from loom.core.transports import build_withheld_env
from loom.programs import completion_on_idle
from loom.programs.completion_on_idle import read_attempt
from loom.workspace import env_provision
from tests.test_completion_battery_on_idle import _PID, _Harness, pin_idle_switches
from tests.test_workspace_env_provision import _make_repo

pytestmark = pytest.mark.unit

KNOB = "BATTERY_DECLARED_COMMAND_WITHHELD_ENV"


@pytest.fixture(autouse=True)
def _pinned(monkeypatch):
    pin_idle_switches(monkeypatch)
    reset_config()
    yield
    reset_config()


def _recorder():
    seen: dict = {}

    def fake_run(argv, **kw):
        seen["argv"] = argv
        seen.update(kw)
        seen["kwargs"] = dict(kw)
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
    return seen, fake_run


def _withheld_rows(ledger):
    return [r for r in ledger.read() if r["kind"] == event_battery_env_install_env_withheld]


def test_switch_on_withholds_server_only_var(tmp_path, monkeypatch):
    """P-EXEC/E14: switch on -> the installer subprocess gets build_withheld_env() (no loom
    secrets, OS basics kept), the same argv, and exactly one typed withheld event."""
    monkeypatch.setenv("LOOM_SECRET_KEY", "s3cret")
    monkeypatch.setenv("PLANE_API_TOKEN", "tok")
    monkeypatch.setenv(KNOB, "true")
    reset_config()
    seen, fake_run = _recorder()
    ledger = EventLedger(tmp_path / "e.jsonl")
    install = completion_on_idle._battery_installer(ledger, "prog", run=fake_run)
    assert install(str(tmp_path)) == (0, "")
    assert seen["env"] == build_withheld_env()
    assert "LOOM_SECRET_KEY" not in seen["env"]
    assert "PLANE_API_TOKEN" not in seen["env"]
    assert seen["env"]["PATH"] == os.environ["PATH"]
    assert seen["env"]["HOME"] == os.environ["HOME"]
    assert seen["argv"] == [*env_provision.INSTALL_CMD, "--project", str(tmp_path)]
    rows = ledger.read()
    assert len(rows) == 1
    assert rows[0]["kind"] == event_battery_env_install_env_withheld
    assert rows[0]["detail"]["kept"] == sorted(seen["env"])


def test_switch_off_is_byte_identical(tmp_path, monkeypatch):
    """P-EXEC/E14: switch off -> the installer call equals today's
    _default_install_locked_env(ws, run=...) exactly: no env kwarg, no withheld event."""
    monkeypatch.setenv(KNOB, "false")
    monkeypatch.setenv("LOOM_SECRET_KEY", "s3cret")
    reset_config()
    ledger = EventLedger(tmp_path / "e.jsonl")
    ws = str(tmp_path)
    seen_a, fake_a = _recorder()
    seen_b, fake_b = _recorder()
    assert completion_on_idle._battery_installer(ledger, "prog", run=fake_a)(ws) == (0, "")
    assert env_provision._default_install_locked_env(ws, run=fake_b) == (0, "")
    assert seen_a["argv"] == seen_b["argv"]
    assert seen_a["kwargs"] == seen_b["kwargs"]
    assert "env" not in seen_a["kwargs"]
    assert _withheld_rows(ledger) == []


def test_worker_default_installer_runs_withheld(tmp_path, monkeypatch):
    """P-EXEC/E14: the on-idle worker's DEFAULT installer (none injected) runs the real
    subprocess with the withheld env; the env is provisioned and the proof is written."""
    monkeypatch.setenv("COMPLETION_BATTERY_ON_IDLE", "true")
    monkeypatch.setenv(KNOB, "true")
    monkeypatch.setenv("LOOM_SECRET_KEY", "s3cret")
    h = _Harness(tmp_path, monkeypatch)
    (tmp_path / "src").mkdir()
    _make_repo(tmp_path / "src", lock=True).rename(tmp_path / "co")
    monkeypatch.setattr(env_provision, "INSTALL_CMD", (
        "sh", "-c",
        'env > "$1/../installer-env.txt"; mkdir -p .venv/bin; : > .venv/bin/python'))
    h.advance()
    assert len(h.spawned) == 1
    h.spawned[0][1]()
    dump = (tmp_path / "installer-env.txt").read_text()
    assert "PATH=" in dump
    assert "LOOM_SECRET_KEY=" not in dump
    assert len(h.kinds(event_battery_env_install_env_withheld)) == 1
    assert len(h.kinds(event_battery_env_provisioned)) == 1
    assert read_attempt(h.state_dir, _PID)["outcome"] == "proof_written"
