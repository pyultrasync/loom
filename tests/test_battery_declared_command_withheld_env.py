"""battery-declared-command-withheld-env: declared commands run with the withheld env.

Hermetic surface for BATTERY_DECLARED_COMMAND_WITHHELD_ENV (default-on; explicit off word = off): when on,
run_declared_command runs the resolved program with transports.build_withheld_env() (OS
basics only), so loom settings and credentials in the server env never reach the target
repo's command; when off the run() call is byte-identical to today. A real executable
`scripts/envdump` (`exec env`) is resolved by the real checkout-first resolver and run by
the real subprocess. SIMULATION P-EXEC / E14.
"""

from __future__ import annotations

import subprocess
from contextlib import contextmanager
from pathlib import Path

import pytest

from loom.battery import command_runner
from loom.battery.__main__ import run_program
from loom.battery.command_runner import run_declared_command
from loom.battery.scenario import AttributedCheckout, BatteryCommandContext
from loom.config import Config, reset_config
from loom.core.events import (
    EventLedger,
    event_battery_declared_command_env_withheld,
    event_battery_declared_command_ran,
)
from loom.core.transports import build_withheld_env
from loom.programs.completion_on_idle import PROOF_WRITTEN, RED, _run_worker, read_attempt

pytestmark = pytest.mark.unit

PID = "prog-env"
KNOB = "BATTERY_DECLARED_COMMAND_WITHHELD_ENV"

SCENARIO_SRC = f'''from loom.battery.command_runner import run_declared_command
from loom.battery.scenario import Scenario, ScenarioOutcome


def _check(path):
    out = run_declared_command(path, "envdump")
    return ScenarioOutcome(
        passed=out.exit_code == 0 and "PATH=" in out.output
        and "PROGRAM_ADVANCE_NONBLOCKING=" not in out.output
        and "LOOM_SECRET_KEY=" not in out.output,
        exit_code=out.exit_code, output=out.output)


SCENARIO = Scenario(
    program_id="{PID}",
    scenario_id="uc-env",
    theme="declared command sees no loom settings or credentials",
    check=_check,
)
'''


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("BATTERY_DECLARED_COMMAND_RUNNER", "true")
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "checkpoints.sqlite"))
    monkeypatch.setenv("PROGRAM_ADVANCE_NONBLOCKING", "true")
    monkeypatch.setenv("LOOM_SECRET_KEY", "sentinel-credential-xyz")
    monkeypatch.setenv(KNOB, "false")
    reset_config()
    yield
    reset_config()


def _knob_on(monkeypatch) -> None:
    monkeypatch.setenv(KNOB, "true")
    reset_config()


def _checkout(tmp_path: Path) -> Path:
    root = tmp_path / "checkout"
    (root / "scripts").mkdir(parents=True)
    script = root / "scripts" / "envdump"
    script.write_text("#!/bin/sh\nexec env\n")
    script.chmod(0o755)
    return root


def _battery(tmp_path: Path) -> Path:
    root = tmp_path / "battery"
    (root / PID).mkdir(parents=True)
    (root / PID / "scenario_01_uc-env.py").write_text(SCENARIO_SRC)
    return root


def _attributed(co: Path) -> AttributedCheckout:
    return AttributedCheckout(co, context=BatteryCommandContext(program_id=PID,
                                                                program_slug=PID))


def _worker(tmp_path: Path, co: Path) -> str:
    @contextmanager
    def checkout(_repo_url, _user_id):
        yield co

    return _run_worker(ledger=EventLedger(tmp_path / "ledger.jsonl"), pid=PID, name=PID,
                       repo_url="/unused", user_id="", declared=["uc-env"],
                       state_dir=tmp_path / "state2", proof_dir=tmp_path / "proofs",
                       battery_root=_battery(tmp_path), checkout=checkout,
                       run_battery=run_program, head_sha=lambda _p: "a" * 40,
                       now=lambda: 0.0)


def test_switch_default_on(env, monkeypatch):
    """SIMULATION P-EXEC / E14: unset or blank -> on; an explicit off word -> off."""
    monkeypatch.delenv(KNOB, raising=False)
    assert Config().battery_declared_command_withheld_env is True
    for raw, expected in (("", True), ("true", True), ("false", False), ("0", False),
                          ("no", False), ("off", False), (" OFF ", False)):
        monkeypatch.setenv(KNOB, raw)
        assert Config().battery_declared_command_withheld_env is expected


def test_unset_runner_withholds_server_settings(env, monkeypatch, tmp_path):
    """SIMULATION P-EXEC / E14: knob unset (default-on) -> the declared command sees PATH
    but no loom setting or credential, and one typed env_withheld event fires."""
    monkeypatch.delenv(KNOB, raising=False)
    reset_config()
    co = _checkout(tmp_path)
    events: list[tuple[str, dict]] = []

    out = run_declared_command(_attributed(co), "envdump",
                               emit=lambda kind, detail: events.append((kind, detail)))

    assert out.exit_code == 0
    assert "PATH=" in out.output
    assert "LOOM_SECRET_KEY=" not in out.output
    assert [k for k, _ in events] == [event_battery_declared_command_env_withheld,
                                      event_battery_declared_command_ran]


def test_on_runner_withholds_server_settings(env, monkeypatch, tmp_path):
    """SIMULATION P-EXEC / E14: knob on -> the declared command sees PATH but no loom
    setting or credential, and one typed env_withheld event names kept keys only."""
    _knob_on(monkeypatch)
    co = _checkout(tmp_path)
    events: list[tuple[str, dict]] = []

    out = run_declared_command(_attributed(co), "envdump",
                               emit=lambda kind, detail: events.append((kind, detail)))

    assert out.exit_code == 0
    assert out.passed is True
    assert "PATH=" in out.output
    assert "PROGRAM_ADVANCE_NONBLOCKING=" not in out.output
    assert "LOOM_SECRET_KEY=" not in out.output
    assert "sentinel-credential-xyz" not in out.output
    assert [k for k, _ in events] == [event_battery_declared_command_env_withheld,
                                      event_battery_declared_command_ran]
    kept = events[0][1]["kept"]
    assert "PATH" in kept
    assert not [k for k in kept
                if k.startswith("LOOM_") or k == "PROGRAM_ADVANCE_NONBLOCKING"]


def test_on_completion_worker_green_and_builder_reached(env, monkeypatch, tmp_path):
    """SIMULATION P-EXEC / E14: knob on -> the on-idle completion worker's battery runs
    the declared command through the shared builder exactly once and writes the proof."""
    _knob_on(monkeypatch)
    calls: list[int] = []

    def counting():
        calls.append(1)
        return build_withheld_env()

    monkeypatch.setattr(command_runner, "build_withheld_env", counting)
    co = _checkout(tmp_path)

    assert _worker(tmp_path, co) == PROOF_WRITTEN
    assert read_attempt(tmp_path / "state2", PID)["outcome"] == PROOF_WRITTEN
    assert len(calls) == 1


def test_off_inherits_server_env_regression_lock(env, tmp_path):
    """SIMULATION P-EXEC / E14: knob off -> unchanged behaviour: the server env (settings
    and credential) reaches the command, no env_withheld event, and the battery is RED."""
    co = _checkout(tmp_path)
    events: list[tuple[str, dict]] = []

    out = run_declared_command(_attributed(co), "envdump",
                               emit=lambda kind, detail: events.append((kind, detail)))

    assert out.exit_code == 0
    assert "PROGRAM_ADVANCE_NONBLOCKING=true" in out.output
    assert "LOOM_SECRET_KEY=sentinel-credential-xyz" in out.output
    assert event_battery_declared_command_env_withheld not in [k for k, _ in events]
    assert _worker(tmp_path, co) == RED


def test_off_run_call_shape_byte_identical(env, monkeypatch, tmp_path):
    """SIMULATION P-EXEC / E14: knob off -> run() gets exactly today's kwargs (no env);
    knob on -> env is exactly build_withheld_env()."""
    co = _checkout(tmp_path)
    recorded: list[dict] = []

    def spy(argv, **kwargs):
        recorded.append(kwargs)
        return subprocess.run(argv, **kwargs)  # noqa: PLW1510 — check= arrives in kwargs

    def noop(_kind, _detail):
        return None

    run_declared_command(_attributed(co), "envdump", run=spy, emit=noop)
    assert set(recorded[0]) == {"cwd", "capture_output", "text", "timeout", "check"}

    _knob_on(monkeypatch)
    run_declared_command(_attributed(co), "envdump", run=spy, emit=noop)
    assert recorded[1]["env"] == build_withheld_env()
