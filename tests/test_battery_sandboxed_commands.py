"""battery-sandboxed-command-and-install: with AGENT_SANDBOX on, the battery's declared
command and its checkout installer probe the runtime, then run through the ONE shared check
route (check_sandbox.run_check) in a token-free container, one sandboxed_check_ran per call.
A missing runtime is an ENVIRONMENT hold (never work). Mode off is byte-identical and silent.

SIMULATION matrix: P-EXEC (finished program -> battery -> proof) and E14 (environment
failure is environment class, never work)."""
from __future__ import annotations

import subprocess
from contextlib import contextmanager
from pathlib import Path

import pytest

from loom.battery.command_runner import run_declared_command
from loom.config import config, reset_config
from loom.core.agent_sandbox import AgentSandboxUnavailableError
from loom.core.events import (
    EventLedger,
    event_agent_sandbox_unavailable,
    event_program_completion_battery_failed,
    event_sandboxed_check_ran,
)
from loom.programs import completion_on_idle
from loom.programs.completion_on_idle import RUN_FAILED, _battery_installer, read_attempt
from tests.test_completion_battery_on_idle import _PID, pin_idle_switches
from tests.test_workspace_env_provision import _make_repo

pytestmark = pytest.mark.unit

TOKEN_ENV = "CLAUDE_CODE_OAUTH_TOKEN"
TOKEN = "tok-SECRET-battery"


class FakeRun:
    """The ONE run fake: records (argv, kwargs); scripts an exit (or raise) per argv[1].
    Unscripted argv[1] (the mode-off direct call) exits 0."""

    def __init__(self, *, version=0, image=0, run=0, kill=0):
        self.calls = []
        self.script = {"version": version, "image": image, "run": run, "kill": kill}

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        outcome = self.script.get(argv[1], 0) if len(argv) > 1 else 0
        if isinstance(outcome, BaseException):
            raise outcome
        return subprocess.CompletedProcess(argv, outcome, "", "")


def _collector():
    emitted = []
    return emitted, lambda kind, detail: emitted.append((kind, detail))


def _after(argv, flag):
    return argv[argv.index(flag) + 1]


def _rows(ledger: EventLedger, kind: str) -> list[dict]:
    return [r for r in ledger.read() if r["kind"] == kind]


def _greet_checkout(root: Path) -> Path:
    co = root / "co"
    script = co / ".venv" / "bin" / "greet"
    script.parent.mkdir(parents=True)
    script.write_text("#!/bin/sh\necho hi\n")
    script.chmod(0o755)
    return co


@pytest.fixture(autouse=True)
def _pinned(tmp_path, monkeypatch):
    pin_idle_switches(monkeypatch)
    monkeypatch.setenv("BATTERY_DECLARED_COMMAND_RUNNER", "true")
    monkeypatch.setenv("BATTERY_DECLARED_COMMAND_WITHHELD_ENV", "false")
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "graph.db"))
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    reset_config()
    yield
    reset_config()


@pytest.fixture
def sandbox_on(monkeypatch):
    monkeypatch.setenv("AGENT_SANDBOX", "true")
    reset_config()


@pytest.fixture
def sandbox_off(monkeypatch):
    monkeypatch.setenv("AGENT_SANDBOX", "false")
    reset_config()


def test_declared_command_sandbox_on_prefixes_container(tmp_path, sandbox_on):
    """P-EXEC: the resolved argv runs inside the token-free check container."""
    co = _greet_checkout(tmp_path)
    fake = FakeRun()
    emitted, emit = _collector()
    out = run_declared_command(co, "greet", "Ada", run=fake, emit=emit)
    assert out.passed and out.exit_code == 0
    cfg = config()
    runtime, image = cfg.agent_sandbox_runtime, cfg.agent_sandbox_image
    argvs = [a for a, _ in fake.calls]
    assert argvs[0] == [runtime, "version"]
    assert argvs[1] == [runtime, "image", "inspect", image]
    assert len(argvs) == 3
    run_argv, run_kwargs = fake.calls[2]
    assert run_argv[:4] == [runtime, "run", "--rm", "--name"]
    assert "--mount" in run_argv
    assert f"type=bind,src={co},dst={co}" in run_argv
    assert run_argv[-3:] == [image, f"{co}/.venv/bin/greet", "Ada"]
    ran = [d for k, d in emitted if k == event_sandboxed_check_ran]
    assert len(ran) == 1 and ran[0]["label"] == "battery_declared_command"
    for argv, kwargs in fake.calls:
        assert not any(TOKEN_ENV in a or TOKEN in a for a in argv)
        assert TOKEN_ENV not in (kwargs.get("env") or {})
    assert TOKEN_ENV not in run_kwargs["env"]


def test_env_install_sandbox_on_prefixes_container(tmp_path, sandbox_on):
    """P-EXEC: the locked installer keeps its argv and runs inside the check container."""
    ledger = EventLedger(tmp_path / "events.jsonl")
    ws = str(tmp_path / "ws")
    Path(ws).mkdir()
    fake = FakeRun()
    assert _battery_installer(ledger, "prog", run=fake)(ws) == (0, "")
    cfg = config()
    assert len(fake.calls) == 3
    run_argv, _ = fake.calls[2]
    assert run_argv[:2] == [cfg.agent_sandbox_runtime, "run"]
    assert run_argv[-6:] == [cfg.agent_sandbox_image, "uv", "sync", "--frozen", "--project", ws]
    assert _after(run_argv, "--workdir") == ws
    ran = _rows(ledger, event_sandboxed_check_ran)
    assert len(ran) == 1 and ran[0]["detail"]["label"] == "battery_env_install"


def _call_worker(tmp_path, ledger, path, *, run_battery, install_env=None):
    @contextmanager
    def checkout(_repo_url, _user_id):
        yield path

    return completion_on_idle._run_worker(
        ledger=ledger, pid=_PID, name="bat", repo_url="file:///x", user_id="u",
        declared=[], state_dir=tmp_path / "state", proof_dir=tmp_path / "proofs",
        battery_root=tmp_path / "battery", checkout=checkout, run_battery=run_battery,
        head_sha=lambda _p: "sha", now=lambda: 1.0, install_env=install_env)


def _assert_environment_hold(tmp_path, ledger):
    marker = read_attempt(tmp_path / "state", _PID)
    assert marker["outcome"] == RUN_FAILED
    assert marker["failure_class"] == "environment" and marker["stage"] == "sandbox"
    failed = _rows(ledger, event_program_completion_battery_failed)
    assert len(failed) == 1
    assert failed[0]["detail"]["failure_class"] == "environment"
    assert failed[0]["detail"]["pending_gate"]["kind"] == "agent_sandbox_unavailable"


def test_runtime_missing_takes_environment_hold(tmp_path, sandbox_on):
    """E14: no runtime -> typed refusal before any spawn, recorded environment class."""
    co = _greet_checkout(tmp_path)
    fake = FakeRun(version=1)
    emitted, emit = _collector()
    with pytest.raises(AgentSandboxUnavailableError) as exc:
        run_declared_command(co, "greet", "Ada", run=fake, emit=emit)
    assert exc.value.reason == "runtime_missing"
    assert [a for a, _ in fake.calls] == [[config().agent_sandbox_runtime, "version"]]
    assert [k for k, _ in emitted].count(event_agent_sandbox_unavailable) == 1

    ledger = EventLedger(tmp_path / "events.jsonl")
    fake2 = FakeRun(version=1)

    def run_battery(_name, path, *, battery_root):
        return [run_declared_command(path, "greet", run=fake2)]

    assert _call_worker(tmp_path, ledger, co, run_battery=run_battery) == RUN_FAILED
    assert all(a[1] == "version" for a, _ in fake2.calls)
    _assert_environment_hold(tmp_path, ledger)


def test_install_runtime_missing_is_environment(tmp_path, monkeypatch, sandbox_on):
    """E14: the sandboxed installer's missing runtime is environment class, never work."""
    (tmp_path / "src").mkdir()
    repo = _make_repo(tmp_path / "src")
    ledger = EventLedger(tmp_path / "events.jsonl")
    fake = FakeRun(version=1)
    ran: list = []

    def run_battery(*_a, **_k):
        ran.append(1)
        return []

    out = _call_worker(tmp_path, ledger, repo, run_battery=run_battery,
                       install_env=_battery_installer(ledger, _PID, run=fake))
    assert out == RUN_FAILED and ran == []
    assert [a for a, _ in fake.calls] == [[config().agent_sandbox_runtime, "version"]]
    assert len(_rows(ledger, event_agent_sandbox_unavailable)) == 1
    _assert_environment_hold(tmp_path, ledger)


def test_mode_off_byte_identical_and_silent(tmp_path, sandbox_off):
    """P-EXEC: AGENT_SANDBOX off -> unprefixed argv/kwargs and no sandbox event."""
    co = _greet_checkout(tmp_path)
    fake = FakeRun()
    emitted, emit = _collector()
    assert run_declared_command(co, "greet", "Ada", run=fake, emit=emit).passed
    assert len(fake.calls) == 1
    argv, kwargs = fake.calls[0]
    assert argv == [f"{co}/.venv/bin/greet", "Ada"]
    assert set(kwargs) == {"cwd", "capture_output", "text", "timeout", "check"}

    ledger = EventLedger(tmp_path / "events.jsonl")
    ws = str(tmp_path / "ws")
    Path(ws).mkdir()
    fake_install = FakeRun()
    assert _battery_installer(ledger, "prog", run=fake_install)(ws) == (0, "")
    assert len(fake_install.calls) == 1
    argv, kwargs = fake_install.calls[0]
    assert argv == ["uv", "sync", "--frozen", "--project", ws]
    assert "env" not in kwargs

    kinds = [k for k, _ in emitted] + [r["kind"] for r in ledger.read()]
    assert event_sandboxed_check_ran not in kinds
    assert not any(k.startswith("agent_sandbox") for k in kinds)
