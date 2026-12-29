"""agent-sandbox-command-builder: the pure container-command builder. Matrix: S1-4
(run_agent spawn shape); tenancy hard rule (token never on argv); E14 (environment-class
refusal)."""
import pytest

from loom.config import Config
from loom.core.agent_sandbox import AgentSandboxConfigError, build_sandbox_command
from loom.core.failures import classify_failure_with_rule

pytestmark = pytest.mark.unit

TOKEN = "tok-SECRET-123"
CMD = ["/h/claude", "-p", "hi", "--model", "m"]


@pytest.fixture
def cfg(monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", TOKEN)
    return Config()


def _after(argv, flag):
    return argv[argv.index(flag) + 1]


def test_defaults_off_and_documented():
    """Matrix: S1-4 — the switch is dark by default and every knob default is pinned."""
    c = Config()
    assert c.agent_sandbox is False
    assert c.agent_sandbox_runtime == "docker"
    assert c.agent_sandbox_image == "loom-agent-sandbox:latest"
    assert c.agent_sandbox_proxy == "http://host.docker.internal:3128"
    assert c.agent_sandbox_memory == "4g"
    assert c.agent_sandbox_cpus == "2"
    assert c.agent_sandbox_pids == 512
    assert c.agent_sandbox_user == "1000:1000"
    assert c.agent_sandbox_agent_bin == "claude"
    assert c.claude_code_oauth_token == ""


def test_command_shape_pinned(tmp_path, cfg):
    """Matrix: S1-4 — one checkout mount, non-root, cap-drop ALL, limits, proxy env."""
    sc = build_sandbox_command(CMD, tmp_path, cfg, base_env={"PATH": "/usr/bin"})
    argv = sc.argv
    assert argv[:2] == ["docker", "run"]
    assert "--rm" in argv
    assert argv.count("--mount") == 1
    assert _after(argv, "--mount") == f"type=bind,src={tmp_path},dst={tmp_path}"
    for banned in ("-v", "--volume", "--privileged", "--cap-add"):
        assert banned not in argv
    assert not any(a.startswith("--network") for a in argv)
    assert _after(argv, "--user") == "1000:1000"
    assert _after(argv, "--cap-drop") == "ALL"
    assert _after(argv, "--security-opt") == "no-new-privileges"
    assert _after(argv, "--memory") == "4g"
    assert _after(argv, "--cpus") == "2"
    assert _after(argv, "--pids-limit") == "512"
    assert "HTTPS_PROXY=http://host.docker.internal:3128" in argv
    assert "HTTP_PROXY=http://host.docker.internal:3128" in argv
    assert argv[-6:] == ["loom-agent-sandbox:latest", "claude", "-p", "hi", "--model", "m"]
    assert _after(argv, "--name") == sc.name
    assert sc.kill_argv == ["docker", "kill", sc.name]


def test_name_deterministic_and_input_sensitive(tmp_path, cfg):
    """Matrix: S1-4 — the container name is a pure function of checkout + command."""
    a = build_sandbox_command(CMD, tmp_path, cfg, base_env={}).name
    assert a == build_sandbox_command(CMD, tmp_path, cfg, base_env={}).name
    assert a.startswith("loom-agent-") and len(a) == len("loom-agent-") + 16
    assert all(ch in "0123456789abcdef" for ch in a[len("loom-agent-"):])
    other_prompt = [*CMD[:2], "bye", *CMD[3:]]
    assert build_sandbox_command(other_prompt, tmp_path, cfg, base_env={}).name != a
    assert build_sandbox_command(CMD, tmp_path / "x", cfg, base_env={}).name != a


def test_token_value_never_on_argv(tmp_path, cfg):
    """Matrix: S1-4; tenancy hard rule — the token rides argv by NAME, value in env only."""
    sc = build_sandbox_command(CMD, tmp_path, cfg, base_env={"PATH": "/usr/bin"})
    assert all(TOKEN not in a for a in sc.argv)
    assert "CLAUDE_CODE_OAUTH_TOKEN" in sc.argv
    assert not any(a.startswith("CLAUDE_CODE_OAUTH_TOKEN=") for a in sc.argv)
    assert sc.env["CLAUDE_CODE_OAUTH_TOKEN"] == TOKEN
    assert sc.env["PATH"] == "/usr/bin"


def test_token_absent_refuses_typed(tmp_path):
    """Matrix: S1-4, E14 — a blank token is a typed refusal naming the setting."""
    with pytest.raises(AgentSandboxConfigError) as ei:
        build_sandbox_command(CMD, tmp_path, Config(), base_env={})
    assert ei.value.setting == "CLAUDE_CODE_OAUTH_TOKEN"


@pytest.mark.parametrize(
    "knob", ["AGENT_SANDBOX_RUNTIME", "AGENT_SANDBOX_IMAGE", "AGENT_SANDBOX_PROXY"])
def test_blank_required_setting_refuses(tmp_path, monkeypatch, knob):
    """Matrix: S1-4, E14 — a blank required knob refuses, never silently defaults."""
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", TOKEN)
    monkeypatch.setenv(knob, "")
    with pytest.raises(AgentSandboxConfigError) as ei:
        build_sandbox_command(CMD, tmp_path, Config(), base_env={})
    assert ei.value.setting == knob


def test_comma_checkout_refuses(tmp_path, cfg):
    """Matrix: S1-4 — a ',' in the checkout path would corrupt --mount; typed refusal."""
    with pytest.raises(AgentSandboxConfigError) as ei:
        build_sandbox_command(CMD, tmp_path / "a,b", cfg, base_env={})
    assert ei.value.setting == "checkout_path"


def test_refusal_classified_environment():
    """Matrix: S1-4, E14 — the refusal is ENVIRONMENT class, never blamed on the work."""
    exc = AgentSandboxConfigError("CLAUDE_CODE_OAUTH_TOKEN", "blank")
    assert classify_failure_with_rule(exc) == ("environment", "isinstance:agent-sandbox-config")


def test_runtime_setting_not_branched(tmp_path, monkeypatch, cfg):
    """Matrix: S1-4 — the runtime is a setting: podman gets the identical flag set."""
    docker = build_sandbox_command(CMD, tmp_path, cfg, base_env={})
    monkeypatch.setenv("AGENT_SANDBOX_RUNTIME", "podman")
    podman = build_sandbox_command(CMD, tmp_path, Config(), base_env={})
    assert podman.argv[0] == "podman"
    assert podman.kill_argv[0] == "podman"
    assert podman.argv == ["podman", *docker.argv[1:]]
