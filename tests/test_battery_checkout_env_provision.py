"""Hermetic tests for battery-checkout-locked-env-provision: the completion-battery worker
always runs the build workspace's locked-install rule on the battery checkout before the
first scenario (one typed battery_env_provision{ed,_skipped,_failed} per attempt); an install
failure runs zero scenarios and records an ENVIRONMENT-class run_failed, never red.

SIMULATION program-execution matrix: P-EXEC (finished program -> battery -> proof) and
E14 (environment provisioning failure is environment class, never work)."""
from __future__ import annotations

import functools
import subprocess

import pytest

from loom.config import reset_config
from loom.core.events import (
    EventLedger,
    event_battery_env_provision_failed,
    event_battery_env_provision_skipped,
    event_battery_env_provisioned,
    event_program_completion_battery_failed,
    event_program_completion_battery_red,
    event_program_completion_proof_written,
)
from loom.programs import completion_on_idle
from loom.programs.completion_on_idle import read_attempt
from loom.workspace import env_provision
from loom.workspace.env_provision import provision_locked_env
from tests.test_completion_battery_on_idle import _PID, _Harness, pin_idle_switches
from tests.test_workspace_env_provision import FakeInstaller, _make_repo, _status

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _pinned_idle_switches(monkeypatch):
    pin_idle_switches(monkeypatch)

@pytest.fixture(autouse=True)
def _fresh_config():
    reset_config()
    yield
    reset_config()


def _setup(tmp_path, monkeypatch, *, lock=True, fake):
    """Seed the shared harness over a real git checkout at tmp/co, dispatch, run the worker.
    Returns (harness, checkout, env-present-at-run_battery list)."""
    monkeypatch.setenv("COMPLETION_BATTERY_ON_IDLE", "true")
    h = _Harness(tmp_path, monkeypatch)
    (tmp_path / "src").mkdir()
    co = _make_repo(tmp_path / "src", lock=lock).rename(tmp_path / "co")
    env_seen: list[bool] = []
    run_battery = h.run_battery

    def _recording_run_battery(name, repo, *, battery_root):
        env_seen.append((co / ".venv" / "bin" / "python").is_file())
        return run_battery(name, repo, battery_root=battery_root)

    h.run_battery = _recording_run_battery
    h.advance(completion_step=functools.partial(h.step(), install_env=fake))
    assert len(h.spawned) == 1
    h.spawned[0][1]()
    return h, co, env_seen


@pytest.mark.slow
def test_old_setting_off_still_provisions(tmp_path, monkeypatch):
    """P-EXEC/E14: a leftover BATTERY_ENV_PROVISION off value is ignored — the battery
    checkout is still provisioned before the first scenario."""
    monkeypatch.setenv("BATTERY_ENV_PROVISION", "false")
    fake = FakeInstaller()
    h, co, seen = _setup(tmp_path, monkeypatch, fake=fake)
    assert fake.calls == [str(co)]
    assert seen == [True]
    assert len(h.kinds(event_battery_env_provisioned)) == 1
    assert h.kinds(event_battery_env_provision_failed) == []


@pytest.mark.slow
def test_on_with_lock_markers_provisions_before_first_scenario(tmp_path, monkeypatch):
    """P-EXEC/E14: switch on + locked checkout -> one install on the checkout, the env is
    present when the first scenario runs, exactly one provisioned event, diff-invisible."""
    fake = FakeInstaller()
    h, co, seen = _setup(tmp_path, monkeypatch, fake=fake)
    assert fake.calls == [str(co)]
    assert seen == [True]
    provisioned = h.kinds(event_battery_env_provisioned)
    assert len(provisioned) == 1
    assert provisioned[0]["detail"]["env_path"] == str(co / ".venv")
    assert h.kinds(event_battery_env_provision_skipped) == []
    assert h.kinds(event_battery_env_provision_failed) == []
    assert _status(co) == ""


def test_on_without_lock_markers_skips_typed(tmp_path, monkeypatch):
    """P-EXEC/E14: switch on, no uv.lock -> typed skip naming the missing marker, no
    install, the battery still runs and writes its proof."""
    fake = FakeInstaller()
    h, _co, _seen = _setup(tmp_path, monkeypatch, lock=False, fake=fake)
    assert fake.calls == []
    skipped = h.kinds(event_battery_env_provision_skipped)
    assert len(skipped) == 1
    assert skipped[0]["detail"]["reason"] == "no_locked_env"
    assert skipped[0]["detail"]["missing"] == ["uv.lock"]
    assert h.kinds(event_battery_env_provisioned) == []
    assert h.kinds(event_battery_env_provision_failed) == []
    assert h.battery_calls == 1
    assert read_attempt(h.state_dir, _PID)["outcome"] == "proof_written"


def test_failing_installer_is_environment_class_not_red(tmp_path, monkeypatch):
    """E14/P-EXEC: a non-zero install runs zero scenarios and records an environment-class
    run_failed at stage provision carrying the installer output — never red, no proof."""
    fake = FakeInstaller(code=1, output="boom-out", make_env=False)
    h, _co, _seen = _setup(tmp_path, monkeypatch, fake=fake)
    assert h.battery_calls == 0
    failed = h.kinds(event_battery_env_provision_failed)
    assert len(failed) == 1
    assert failed[0]["detail"]["failure_class"] == "environment"
    assert failed[0]["detail"]["reason"] == "install_nonzero_exit"
    assert failed[0]["detail"]["output_tail"] == "boom-out"
    attempt = read_attempt(h.state_dir, _PID)
    assert attempt["outcome"] == "run_failed"
    assert attempt["stage"] == "provision"
    assert attempt["failure_class"] == "environment"
    assert attempt["output_tail"] == "boom-out"
    battery_failed = h.kinds(event_program_completion_battery_failed)
    assert len(battery_failed) == 1
    assert battery_failed[0]["detail"]["failure_class"] == "environment"
    assert h.kinds(event_program_completion_battery_red) == []
    assert h.kinds(event_program_completion_proof_written) == []


@pytest.mark.parametrize(("exc", "reason"), [
    (FileNotFoundError("uv"), "installer_absent"),
    (subprocess.TimeoutExpired("uv", 1), "install_timeout"),
])
@pytest.mark.slow
def test_installer_raise_is_environment_class(tmp_path, monkeypatch, exc, reason):
    """E14/P-EXEC: an absent or timed-out installer is typed environment class; zero
    scenarios run."""
    fake = FakeInstaller(raises=exc)
    h, _co, _seen = _setup(tmp_path, monkeypatch, fake=fake)
    assert h.battery_calls == 0
    failed = h.kinds(event_battery_env_provision_failed)
    assert len(failed) == 1 and failed[0]["detail"]["reason"] == reason
    assert read_attempt(h.state_dir, _PID)["failure_class"] == "environment"


@pytest.mark.slow
def test_lock_rule_parity_with_build_workspace(tmp_path, monkeypatch):
    """E14/P-EXEC: the build workspace and the battery checkout follow the ONE lock-marker
    predicate — same install count per twin repo, and a patched predicate moves both."""
    for lock in (True, False):
        root = tmp_path / f"lock-{lock}"
        (root / "build").mkdir(parents=True)
        (root / "bat").mkdir(parents=True)
        repo = _make_repo(root / "build", lock=lock)
        repo2 = _make_repo(root / "bat", lock=lock)
        fb, fbat = FakeInstaller(), FakeInstaller()
        provision_locked_env(str(repo), install=fb,
                             ledger=EventLedger(root / "l.jsonl"), run_id="r", plan_slug="s")
        completion_on_idle._provision_checkout(EventLedger(root / "l2.jsonl"), "p", repo2,
                                               fbat)
        assert len(fb.calls) == len(fbat.calls) == (1 if lock else 0)
    monkeypatch.setattr(env_provision, "missing_lock_markers", lambda _ws: ["forced"])
    root = tmp_path / "forced"
    (root / "build").mkdir(parents=True)
    (root / "bat").mkdir(parents=True)
    repo = _make_repo(root / "build")
    repo2 = _make_repo(root / "bat")
    fb, fbat = FakeInstaller(), FakeInstaller()
    provision_locked_env(str(repo), install=fb,
                         ledger=EventLedger(root / "l.jsonl"), run_id="r", plan_slug="s")
    completion_on_idle._provision_checkout(EventLedger(root / "l2.jsonl"), "p", repo2, fbat)
    assert fb.calls == [] and fbat.calls == []
