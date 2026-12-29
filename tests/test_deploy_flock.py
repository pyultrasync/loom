"""shared-deploy-flock (SIMULATION E13/E14 deployer serialization): one shared
fcntl lock makes the watchdog's check+kickstart atomic w.r.t. `make deploy-restart`.
Hermetic: a real lock file in a tmp dir, an injected `run=` seam (no subprocess, no
launchctl), and fcntl's immediate non-blocking refusal — so mutual exclusion is
proven with zero real sleeps."""
import os
import pathlib
import shutil
import subprocess

import pytest

from loom import liveness

pytestmark = pytest.mark.unit


def test_deploy_lock_path_is_a_single_stable_site():
    """Criterion 1: the lock path comes from one place (DEPLOY_LOCK_PATH)."""
    assert liveness.deploy_lock_path() == liveness.DEPLOY_LOCK_PATH
    assert liveness.DEPLOY_LOCK_PATH.name == "deploy.lock"


def test_second_entrant_skips_and_does_not_run_while_lock_held(tmp_path):
    """Criterion 3: while one holder owns the lock, the second entrant provably does
    NOT run its wrapped command and returns the busy code."""
    lock = tmp_path / "deploy.lock"
    fd = liveness.acquire_deploy_lock(lock)
    assert fd is not None
    calls, logs = [], []
    code = liveness.run_under_deploy_lock(
        ["launchctl", "kickstart"], path=lock,
        run=lambda argv: calls.append(argv) or 0, log=logs.append)
    assert code == liveness.DEPLOY_LOCK_BUSY_CODE
    assert calls == []  # the wrapped kickstart never ran
    assert any("another deployer" in m for m in logs)
    os.close(fd)


def test_lock_releases_and_next_entrant_runs(tmp_path):
    """After the holder releases, the next entrant acquires and runs — the skip is a
    single tick, self-healing (non-blocking policy)."""
    lock = tmp_path / "deploy.lock"
    fd = liveness.acquire_deploy_lock(lock)
    assert fd is not None
    os.close(fd)  # release
    calls = []
    code = liveness.run_under_deploy_lock(
        ["x"], path=lock, run=lambda argv: calls.append(argv) or 7)
    assert code == 7
    assert calls == [["x"]]


def test_uncontended_wrapper_runs_command_and_returns_its_code(tmp_path):
    """No contention: the command runs under the lock and its exit code is returned."""
    lock = tmp_path / "deploy.lock"
    calls = []
    code = liveness.run_under_deploy_lock(
        ["a", "b"], path=lock, run=lambda argv: calls.append(argv) or 0)
    assert code == 0
    assert calls == [["a", "b"]]


def test_make_deploy_restart_parses_under_dry_run():
    """Criterion 4: `make -n deploy-restart` parses and exits clean (literal `make`,
    not $(MAKE), so -n prints without executing the wrapper)."""
    if shutil.which("make") is None:
        pytest.skip("make not available")
    root = pathlib.Path(__file__).resolve().parents[1]
    r = subprocess.run(["make", "-n", "deploy-restart"], cwd=root,
                       capture_output=True, text=True, check=False)
    assert r.returncode == 0, r.stderr
