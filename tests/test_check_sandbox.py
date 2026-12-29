"""gate-check-sandbox-runner: the token-free check builder and the ONE shared check route.
Matrix: S1-4 (sandbox mode); tenancy hard rule (token never reaches a check); E14
(environment-class refusal)."""
import subprocess

import pytest

from loom.config import Config
from loom.core import events
from loom.core.agent_sandbox import (
    AgentSandboxConfigError,
    build_check_command,
    build_sandbox_command,
    container_name,
)
from loom.core.check_sandbox import run_check
from loom.core.transports import _ENV_ALLOWLIST

pytestmark = pytest.mark.unit

TOKEN = "tok-SECRET-123"
TOKEN_ENV = "CLAUDE_CODE_OAUTH_TOKEN"
CHECK = ["uv", "run", "ruff", "check", "."]


@pytest.fixture
def cfg_on(monkeypatch):
    monkeypatch.setenv("AGENT_SANDBOX", "true")
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    return Config()


class FakeRun:
    """The ONE run fake: records (argv, kwargs); scripts a return or raise per argv[1]."""

    def __init__(self, *, run=0, kill=0):
        self.calls = []
        self.script = {"run": run, "kill": kill}

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        outcome = self.script[argv[1]]
        if isinstance(outcome, BaseException):
            raise outcome
        return subprocess.CompletedProcess(argv, outcome, "", "")


def _clock():
    ticks = iter([10.0, 12.5])
    return lambda: next(ticks)


def _collector():
    emitted = []
    return emitted, lambda kind, detail: emitted.append((kind, detail))


def _after(argv, flag):
    return argv[argv.index(flag) + 1]


def test_check_prefix_reuses_agent_mounts_and_limits(tmp_path, cfg_on):
    """Matrix: S1-4 — the check container shares the agent call's mounts, caps and limits."""
    sc = build_check_command(CHECK, tmp_path, cfg_on, base_env={})
    agent = build_sandbox_command(["/h/claude", "-p", "hi"], tmp_path, cfg_on, base_env={})
    argv = sc.argv
    assert argv[:2] == ["docker", "run"]
    for flag in ("--mount", "--workdir", "--user", "--cap-drop", "--security-opt",
                 "--memory", "--cpus", "--pids-limit"):
        assert _after(argv, flag) == _after(agent.argv, flag)
    for proxy in ("HTTPS_PROXY=http://host.docker.internal:3128",
                  "HTTP_PROXY=http://host.docker.internal:3128"):
        assert proxy in argv and proxy in agent.argv
    assert argv[-6:] == ["loom-agent-sandbox:latest", *CHECK]
    assert sc.name.startswith("loom-check-")
    assert _after(argv, "--name") == sc.name
    assert sc.kill_argv == ["docker", "kill", sc.name]


def test_check_command_carries_no_token(tmp_path, cfg_on, monkeypatch):
    """Matrix: S1-4; tenancy hard rule — no token on argv (by name or value) nor in env."""
    sc = build_check_command(CHECK, tmp_path, cfg_on,
                             base_env={TOKEN_ENV: TOKEN, "PATH": "/usr/bin"})
    assert TOKEN_ENV not in sc.argv
    assert all(TOKEN not in a for a in sc.argv)
    assert TOKEN_ENV not in sc.env
    assert sc.env["PATH"] == "/usr/bin"
    monkeypatch.setenv(TOKEN_ENV, "")
    blank = Config()
    assert blank.agent_sandbox is True and blank.claude_code_oauth_token == ""
    assert build_check_command(CHECK, tmp_path, blank, base_env={}).argv[-5:] == CHECK


def test_timeout_kills_named_container(tmp_path, cfg_on):
    """Matrix: S1-4 — a timed-out check kills its container by name, then one typed event."""
    fake = FakeRun(run=subprocess.TimeoutExpired(CHECK, 5), kill=0)
    emitted, emit = _collector()
    with pytest.raises(subprocess.TimeoutExpired):
        run_check(CHECK, tmp_path, label="lint", cfg=cfg_on, run=fake, emit=emit,
                  monotonic=_clock(), timeout=5)
    sc = build_check_command(CHECK, tmp_path, cfg_on, base_env={})
    assert fake.calls[1][0] == sc.kill_argv
    assert [k for k, _ in emitted] == [events.event_agent_sandbox_container_killed,
                                       events.event_sandboxed_check_ran]
    assert emitted[-1][1]["outcome"] == "timed_out"
    assert emitted[-1][1]["elapsed_sec"] == 2.5


@pytest.mark.parametrize(("rc", "outcome"), [(0, "passed"), (1, "failed")])
def test_exactly_one_event_per_call(tmp_path, cfg_on, rc, outcome):
    """Matrix: S1-4 — exactly one sandboxed_check_ran per call, outcome from returncode only."""
    fake = FakeRun(run=rc)
    emitted, emit = _collector()
    proc = run_check(CHECK, tmp_path, label="lint", cfg=cfg_on, run=fake, emit=emit,
                     monotonic=_clock(), env={TOKEN_ENV: TOKEN, "PATH": "/usr/bin"},
                     timeout=5)
    assert proc.returncode == rc
    assert len(emitted) == 1
    kind, detail = emitted[0]
    assert kind == events.event_sandboxed_check_ran
    assert detail["label"] == "lint"
    assert detail["container"] == container_name(CHECK, str(tmp_path), prefix="loom-check-")
    assert detail["outcome"] == outcome
    assert detail["returncode"] == rc
    (_argv, kwargs), = fake.calls
    assert TOKEN_ENV not in kwargs["env"]
    assert kwargs["timeout"] == 5


def test_mode_off_passthrough_no_event(monkeypatch):
    """Matrix: S1-4 — mode off: one byte-identical passthrough call, no event."""
    monkeypatch.delenv("AGENT_SANDBOX", raising=False)
    fake = FakeRun(run=0)
    emitted, emit = _collector()
    proc = run_check(CHECK, "x", label="lint", cfg=Config(), run=fake, emit=emit,
                     monotonic=_clock(), cwd="x", env={"A": "1"}, timeout=5)
    assert fake.calls == [(CHECK, {"cwd": "x", "env": {"A": "1"}, "timeout": 5})]
    assert proc.args == CHECK and proc.returncode == 0
    assert emitted == []


def test_env_none_becomes_withheld(tmp_path, cfg_on, monkeypatch):
    """Matrix: S1-4; tenancy hard rule — env=None never inherits the server env."""
    monkeypatch.setenv("SECRET_X", "s3cret")
    fake = FakeRun(run=0)
    _emitted, emit = _collector()
    run_check(CHECK, tmp_path, label="lint", cfg=cfg_on, run=fake, emit=emit,
              monotonic=_clock())
    env = fake.calls[0][1]["env"]
    assert set(env) <= set(_ENV_ALLOWLIST)
    assert TOKEN_ENV not in env and "SECRET_X" not in env


def test_blank_runtime_refuses_typed(tmp_path, monkeypatch):
    """Matrix: E14 — a blank runtime is a typed environment refusal before any spawn."""
    monkeypatch.setenv("AGENT_SANDBOX", "true")
    monkeypatch.setenv("AGENT_SANDBOX_RUNTIME", "")
    fake = FakeRun(run=0)
    _emitted, emit = _collector()
    with pytest.raises(AgentSandboxConfigError) as ei:
        run_check(CHECK, tmp_path, label="lint", cfg=Config(), run=fake, emit=emit,
                  monotonic=_clock())
    assert ei.value.setting == "AGENT_SANDBOX_RUNTIME"
    assert fake.calls == []


def test_run_oserror_emits_error_outcome(tmp_path, cfg_on):
    """Matrix: S1-4 — a spawn OSError re-raises with exactly one 'error' event."""
    fake = FakeRun(run=FileNotFoundError("docker"))
    emitted, emit = _collector()
    with pytest.raises(FileNotFoundError):
        run_check(CHECK, tmp_path, label="lint", cfg=cfg_on, run=fake, emit=emit,
                  monotonic=_clock())
    assert len(emitted) == 1
    assert emitted[0][0] == events.event_sandboxed_check_ran
    assert emitted[0][1]["outcome"] == "error"
