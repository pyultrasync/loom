"""run_agent() CLI wrapper. Matrix: S1-4 (run_agent, cwd=worktree; token usage), E9 (injectable backoff on retry). Tenancy hard rule: allowlist-injected agent env."""
import json
import subprocess
from pathlib import Path

import pytest

from loom.config import Config
from loom.core.agent_sandbox import AgentSandboxConfigError, build_sandbox_command
from loom.core.transports import (
    _ENV_ALLOWLIST,
    _RETRY_BACKOFF_SEC,
    AgentInvocationError,
    AgentResult,
    TokenUsage,
    _build_agent_env,
    run_agent,
)
from loom.resources import ResourceUnavailableError
from loom.workspace.isolation import Workspace

pytestmark = pytest.mark.unit

SAMPLE = (
    '{"type":"result","subtype":"success","is_error":false,'
    '"duration_ms":1234,"num_turns":1,"result":"done",'
    '"session_id":"sess-abc","total_cost_usd":0.0123,'
    '"usage":{"input_tokens":100,"output_tokens":50,'
    '"cache_creation_input_tokens":10,"cache_read_input_tokens":5}}'
)
DEGENERATE = '{"type":"result","subtype":"success","is_error":false,"result":"","session_id":"s2"}'

_FIX = json.loads((Path(__file__).parent / "fixtures" / "resource_limit_samples.json").read_text())
CAPTURED_LIMIT = _FIX["captured"][0]  # 'You've hit your session limit · resets 10:20am (America/Toronto)'
NON_MATCHING = _FIX["non_matching"][0]  # 'rate limit'


class FakeProc:
    def __init__(self, returncode, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class FakeRun:
    def __init__(self, *results):
        self.results = list(results)
        self.calls = []

    def __call__(self, cmd, **kwargs):
        self.calls.append((cmd, kwargs))
        r = self.results.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


class FakeSleep:
    def __init__(self):
        self.calls = []

    def __call__(self, s):
        self.calls.append(s)


def _ws(tmp_path):
    return Workspace(path=tmp_path, branch="impl/x", mode="worktree", lease_id="L1")


def test_token_usage_captured(tmp_path):
    """Matrix: S1-4 — token usage fields from SAMPLE are captured in AgentResult."""
    fake = FakeRun(FakeProc(0, SAMPLE))
    res = run_agent(_ws(tmp_path), "hi", model="m", run=fake, cfg=Config())
    assert isinstance(res, AgentResult)
    assert res.usage == TokenUsage(
        input_tokens=100,
        output_tokens=50,
        cache_creation_input_tokens=10,
        cache_read_input_tokens=5,
    )
    assert res.text == "done"
    assert res.session_id == "sess-abc"


def test_degenerate_usage_zeros(tmp_path):
    """Matrix: S1-4 — missing usage key yields all-zero TokenUsage."""
    fake = FakeRun(FakeProc(0, DEGENERATE))
    res = run_agent(_ws(tmp_path), "hi", model="m", run=fake, cfg=Config())
    assert res.usage == TokenUsage()
    assert res.text == ""


def test_cwd_is_workspace_path(tmp_path):
    """Matrix: S1-4 — subprocess is invoked with cwd set to workspace.path."""
    ws = _ws(tmp_path)
    fake = FakeRun(FakeProc(0, SAMPLE))
    run_agent(ws, "hi", model="m", run=fake, cfg=Config())
    assert fake.calls[0][1]["cwd"] == str(ws.path)


def test_env_allowlist_excludes_secrets(tmp_path, monkeypatch):
    """Tenancy hard rule — secret vars seeded in parent env do not appear in child env."""
    monkeypatch.setenv("PLANE_API_TOKEN", "secret-plane")
    monkeypatch.setenv("GITHUB_CLIENT_SECRET", "secret-gh")
    monkeypatch.setenv("LOOM_SECRET_KEY", "secret-loom")
    monkeypatch.setenv("PATH", "/usr/bin")
    monkeypatch.setenv("HOME", str(tmp_path))
    fake = FakeRun(FakeProc(0, SAMPLE))
    run_agent(_ws(tmp_path), "hi", model="m", run=fake, cfg=Config())
    env = fake.calls[0][1]["env"]
    assert "PLANE_API_TOKEN" not in env
    assert "GITHUB_CLIENT_SECRET" not in env
    assert "LOOM_SECRET_KEY" not in env
    assert env["PATH"] == "/usr/bin"
    assert env["HOME"] == str(tmp_path)


def test_timeout_value_from_config(tmp_path, monkeypatch):
    """Matrix: S1-4 — cli_call_timeout_sec from Config flows through to subprocess."""
    monkeypatch.setenv("CLI_CALL_TIMEOUT_SEC", "7")
    cfg = Config()
    fake = FakeRun(FakeProc(0, SAMPLE))
    run_agent(_ws(tmp_path), "hi", model="m", run=fake, cfg=cfg)
    assert fake.calls[0][1]["timeout"] == 7


def test_timeout_propagates(tmp_path):
    """Matrix: S1-4 — TimeoutExpired from the run seam propagates uncaught."""
    fake = FakeRun(subprocess.TimeoutExpired(cmd=["claude"], timeout=1))
    with pytest.raises(subprocess.TimeoutExpired):
        run_agent(_ws(tmp_path), "hi", model="m", run=fake, cfg=Config())


def test_retry_uses_sleep_seam(tmp_path):
    """Matrix: E9 — first non-zero exit triggers sleep then retry; second succeeds."""
    fake = FakeRun(FakeProc(1, "", "transient"), FakeProc(0, SAMPLE))
    sleep = FakeSleep()
    res = run_agent(_ws(tmp_path), "hi", model="m", run=fake, sleep=sleep, cfg=Config(), max_attempts=2)
    assert res.text == "done"
    assert sleep.calls == [_RETRY_BACKOFF_SEC]
    assert len(fake.calls) == 2


def test_exhausted_retries_raise(tmp_path):
    """Matrix: E9 — all attempts fail raises AgentInvocationError without sleeping."""
    fake = FakeRun(FakeProc(2, "", "boom"))
    sleep = FakeSleep()
    with pytest.raises(AgentInvocationError):
        run_agent(_ws(tmp_path), "hi", model="m", run=fake, sleep=sleep, cfg=Config(), max_attempts=1)
    assert sleep.calls == []


def test_build_env_is_fresh_dict(monkeypatch):
    """Tenancy — _build_agent_env returns fresh dict excluding non-allowlisted vars."""
    monkeypatch.setenv("LOOM_SECRET_KEY", "x")
    monkeypatch.setenv("PATH", "/p")
    env = _build_agent_env()
    assert "LOOM_SECRET_KEY" not in env
    assert env.get("PATH") == "/p"


def test_session_limit_raises_resource_unavailable(tmp_path):
    """Matrix: E13 — captured session-limit marker in CLI output raises typed ResourceUnavailable with parsed resume_after."""
    fake = FakeRun(FakeProc(1, "", CAPTURED_LIMIT))
    sleep = FakeSleep()
    with pytest.raises(ResourceUnavailableError) as ei:
        run_agent(_ws(tmp_path), "hi", model="m", run=fake, sleep=sleep, cfg=Config(), max_attempts=3)
    assert ei.value.resource == "claude-cli"
    assert ei.value.resume_after_ts is not None and ei.value.resume_after_ts > 0
    assert len(fake.calls) == 1  # bypassed retry
    assert sleep.calls == []     # never slept


def test_session_limit_marker_in_stdout_also_raises(tmp_path):
    """Matrix: E13 — marker on stdout (not only stderr) still short-circuits."""
    fake = FakeRun(FakeProc(0, CAPTURED_LIMIT))
    with pytest.raises(ResourceUnavailableError):
        run_agent(_ws(tmp_path), "hi", model="m", run=fake, cfg=Config())


def test_session_limit_unparseable_reset_still_raises(tmp_path):
    """Matrix: E13 — marker present but no parseable reset time still raises (resume_after None), never falls through to retry."""
    fake = FakeRun(FakeProc(1, "", "you've hit your session limit"))
    sleep = FakeSleep()
    with pytest.raises(ResourceUnavailableError) as ei:
        run_agent(_ws(tmp_path), "hi", model="m", run=fake, sleep=sleep, cfg=Config(), max_attempts=2)
    assert ei.value.resume_after_ts is None
    assert len(fake.calls) == 1
    assert sleep.calls == []


def test_non_marker_failure_unchanged(tmp_path):
    """Matrix: E9 — a normal work failure (no marker) does NOT raise ResourceUnavailable; keeps retry+AgentInvocationError path."""
    fake = FakeRun(FakeProc(1, "", NON_MATCHING), FakeProc(2, "", NON_MATCHING))
    sleep = FakeSleep()
    with pytest.raises(AgentInvocationError):
        run_agent(_ws(tmp_path), "hi", model="m", run=fake, sleep=sleep, cfg=Config(), max_attempts=2)
    assert sleep.calls == [_RETRY_BACKOFF_SEC]
    assert len(fake.calls) == 2


# ── agent-sandbox-command-builder (DARK, AGENT_SANDBOX) ─────────────────

_TOKEN = "tok-SECRET-123"
_EXPECTED_CMD = ["/opt/claude", "-p", "hi", "--output-format", "json", "--model", "m"]


def _golden_env(monkeypatch, tmp_path):
    for key in _ENV_ALLOWLIST:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("PATH", "/usr/bin")
    monkeypatch.setenv("HOME", str(tmp_path))


def _sandbox_on(monkeypatch, *, token=True):
    monkeypatch.setenv("AGENT_SANDBOX", "true")
    if token:
        monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", _TOKEN)
    return Config()


def _expected_sandbox(cfg, ws):
    cmd = [cfg.claude_bin, "-p", "hi", "--output-format", "json", "--model", "m"]
    return build_sandbox_command(cmd, ws.path, cfg, base_env=_build_agent_env())


@pytest.mark.parametrize("value", [None, "false"])
def test_sandbox_off_seam_args_golden(tmp_path, monkeypatch, value):
    """Matrix: S1-4 — off-mode regression lock: the seam sees LITERAL golden cmd/kwargs."""
    if value is not None:
        monkeypatch.setenv("AGENT_SANDBOX", value)
    monkeypatch.setenv("CLAUDE_BIN", "/opt/claude")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", _TOKEN)
    _golden_env(monkeypatch, tmp_path)
    ws = _ws(tmp_path)
    fake = FakeRun(FakeProc(0, SAMPLE))
    run_agent(ws, "hi", model="m", run=fake, cfg=Config())
    assert len(fake.calls) == 1
    assert fake.calls[0][0] == ["/opt/claude", "-p", "hi", "--output-format", "json", "--model", "m"]
    assert fake.calls[0][1] == {
        "cwd": str(ws.path),
        "env": {"PATH": "/usr/bin", "HOME": str(tmp_path), "MODEL_GATE_EXEMPT": "1"},
        "capture_output": True,
        "text": True,
        "timeout": 1800,
    }


def test_sandbox_on_seam_receives_builder_command(tmp_path, monkeypatch):
    """Matrix: S1-4; tenancy hard rule — knob on: the ONE seam gets the builder's argv/env."""
    cfg = _sandbox_on(monkeypatch)
    ws = _ws(tmp_path)
    fake = FakeRun(FakeProc(0), FakeProc(0), FakeProc(0, SAMPLE))
    emitted = []
    run_agent(ws, "hi", model="m", run=fake, cfg=cfg, emit=lambda k, d: emitted.append((k, d)))
    expected = _expected_sandbox(cfg, ws)
    assert fake.calls[0][0] == ["docker", "version"]
    assert fake.calls[1][0] == ["docker", "image", "inspect", "loom-agent-sandbox:latest"]
    assert fake.calls[2][0] == expected.argv
    assert fake.calls[2][1]["env"] == expected.env
    assert fake.calls[2][1]["cwd"] == str(ws.path)
    assert fake.calls[2][1]["timeout"] == cfg.cli_call_timeout_sec
    assert all(_TOKEN not in a for a in fake.calls[2][0])
    assert emitted == [("agent_sandbox_call_built", {
        "container": expected.name, "runtime": "docker", "image": "loom-agent-sandbox:latest"})]


def test_sandbox_on_timeout_kills_container(tmp_path, monkeypatch):
    """Matrix: S1-4, E9 — a timed-out sandboxed call kills its container by name, no sleep."""
    cfg = _sandbox_on(monkeypatch)
    ws = _ws(tmp_path)
    fake = FakeRun(FakeProc(0), FakeProc(0), subprocess.TimeoutExpired(cmd=["docker"], timeout=1),
                   FakeProc(0))
    sleep = FakeSleep()
    emitted = []
    with pytest.raises(subprocess.TimeoutExpired):
        run_agent(ws, "hi", model="m", run=fake, cfg=cfg, sleep=sleep,
                  emit=lambda k, d: emitted.append((k, d)))
    expected_name = _expected_sandbox(cfg, ws).name
    assert len(fake.calls) == 4
    assert fake.calls[3][0] == ["docker", "kill", expected_name]
    assert fake.calls[3][1]["timeout"] == 30.0
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in fake.calls[3][1]["env"]
    assert sleep.calls == []
    assert [k for k, _ in emitted] == ["agent_sandbox_call_built", "agent_sandbox_container_killed"]


def test_sandbox_on_kill_nonzero_still_times_out(tmp_path, monkeypatch):
    """Matrix: S1-4 — a failed kill is typed; the original timeout still propagates."""
    cfg = _sandbox_on(monkeypatch)
    ws = _ws(tmp_path)
    fake = FakeRun(FakeProc(0), FakeProc(0), subprocess.TimeoutExpired(cmd=["docker"], timeout=1),
                   FakeProc(1, "", "no such container"))
    emitted = []
    with pytest.raises(subprocess.TimeoutExpired):
        run_agent(ws, "hi", model="m", run=fake, cfg=cfg, emit=lambda k, d: emitted.append((k, d)))
    name = _expected_sandbox(cfg, ws).name
    assert emitted[-1] == ("agent_sandbox_kill_failed",
                           {"container": name, "runtime": "docker", "returncode": 1})


def test_sandbox_on_kill_raises_still_times_out(tmp_path, monkeypatch):
    """Matrix: S1-4 — a kill that raises is typed; TimeoutExpired (not OSError) propagates."""
    cfg = _sandbox_on(monkeypatch)
    fake = FakeRun(FakeProc(0), FakeProc(0), subprocess.TimeoutExpired(cmd=["docker"], timeout=1),
                   OSError("boom"))
    emitted = []
    with pytest.raises(subprocess.TimeoutExpired):
        run_agent(_ws(tmp_path), "hi", model="m", run=fake, cfg=cfg,
                  emit=lambda k, d: emitted.append((k, d)))
    kind, detail = emitted[-1]
    assert kind == "agent_sandbox_kill_failed"
    assert detail["error"].startswith("OSError")


def test_sandbox_on_token_absent_refuses_before_spawn(tmp_path, monkeypatch):
    """Matrix: S1-4, E14 — knob on, token blank: typed refusal, nothing spawned."""
    cfg = _sandbox_on(monkeypatch, token=False)
    fake = FakeRun()
    with pytest.raises(AgentSandboxConfigError):
        run_agent(_ws(tmp_path), "hi", model="m", run=fake, cfg=cfg, emit=lambda k, d: None)
    assert fake.calls == []


def test_sandbox_off_timeout_issues_no_kill(tmp_path):
    """Matrix: S1-4 — knob off: a timeout propagates with no extra seam call."""
    fake = FakeRun(subprocess.TimeoutExpired(cmd=["claude"], timeout=1))
    with pytest.raises(subprocess.TimeoutExpired):
        run_agent(_ws(tmp_path), "hi", model="m", run=fake, cfg=Config())
    assert len(fake.calls) == 1
