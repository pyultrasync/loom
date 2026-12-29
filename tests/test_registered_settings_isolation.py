"""Regression lock for test-env-registered-settings-isolation: the root conftest autouse
fixture unsets every registered loom setting before each test, so an exported deployment
.env cannot reach a test, while a test's own monkeypatch.setenv still wins. Name source is
the settings registry (env-registry.yaml knobs + config.py _env reads), never a hand list.

SIMULATION matrix: E14 (environment failure never blamed on the work - ambient env)."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from loom.config import Config, config, reset_config
from loom.core.config_doctor import config_env_reads, registry_knobs
from tests.conftest import REGISTERED_SETTING_NAMES, TEST_DATABASE_SETTING, TEST_STATE_SETTING

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[1]
_SENTINEL = "ambient-sentinel"


def test_no_registered_setting_in_environ():
    # TEST_STATE_SETTING is re-pinned to the session tmp state dir (test-run-state-dir-isolation);
    # TEST_DATABASE_SETTING to a fresh per-test tmp SQLite file.
    pinned = {TEST_STATE_SETTING, TEST_DATABASE_SETTING}
    leaked = sorted((REGISTERED_SETTING_NAMES - pinned) & os.environ.keys())
    assert os.environ[TEST_STATE_SETTING] != _SENTINEL
    assert os.environ[TEST_DATABASE_SETTING] != _SENTINEL
    assert leaked == []
    Config()  # a leaked non-numeric sentinel would raise on an int field


@pytest.mark.slow
def test_exported_settings_do_not_reach_a_test():
    env = {**os.environ, **{name: _SENTINEL for name in REGISTERED_SETTING_NAMES}}
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
         "tests/test_registered_settings_isolation.py::test_no_registered_setting_in_environ"],
        cwd=_ROOT, env=env, capture_output=True, text=True, timeout=120, check=False)
    assert proc.returncode == 0, proc.stdout[-2000:] + proc.stderr[-2000:]


def test_monkeypatch_setenv_wins(monkeypatch):
    monkeypatch.setenv("SHIP_APPROVAL", "auto")
    reset_config()
    assert config().ship_approval == "auto"


def test_name_source_matches_registry():
    knobs = set(registry_knobs(_ROOT / "env-registry.yaml"))
    reads = config_env_reads(_ROOT / "loom" / "config.py")
    assert knobs and reads
    assert knobs <= REGISTERED_SETTING_NAMES
    assert reads <= REGISTERED_SETTING_NAMES
    expected = {"SHIP_APPROVAL", "LOOM_HOME", "RED_HOLD_RECHECK_ON_MAIN_MOVE"}
    assert expected <= REGISTERED_SETTING_NAMES


def test_non_loom_variables_untouched():
    assert "PATH" in os.environ
    assert "PATH" not in REGISTERED_SETTING_NAMES
