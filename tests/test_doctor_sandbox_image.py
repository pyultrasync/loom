"""Hermetic tests for the operator doctor's agent sandbox image line (SIMULATION E14).

No real docker/podman is invoked: every case injects ``run`` or patches
``loom.core.agent_sandbox.subprocess.run``.
"""
from __future__ import annotations

import subprocess

import pytest

from loom import liveness
from loom.config import config, reset_config
from loom.core.agent_sandbox import sandbox_image_line

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _sandbox_env(monkeypatch):
    """SIMULATION E14: hermetic env — no .env load, fixed runtime and image settings."""
    monkeypatch.setattr("loom.config.load_dotenv", lambda *a, **k: None)
    monkeypatch.setenv("AGENT_SANDBOX_RUNTIME", "docker")
    monkeypatch.setenv("AGENT_SANDBOX_IMAGE", "custom-sandbox:9")
    reset_config()
    yield
    reset_config()


class FakeRun:
    """SIMULATION E14: records (argv, kwargs); returns a CompletedProcess or raises."""

    def __init__(self, returncode: int = 0, exc: BaseException | None = None):
        self.returncode = returncode
        self.exc = exc
        self.calls: list[tuple[list[str], dict]] = []

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        if self.exc is not None:
            raise self.exc
        return subprocess.CompletedProcess(argv, self.returncode, "[]", "")


def test_present_line():
    """SIMULATION E14: exit 0 reads present; argv derives from the sandbox settings."""
    cfg = config()
    fake = FakeRun(returncode=0)
    line = sandbox_image_line(cfg, run=fake)
    assert line == "  [OK] agent-sandbox-image: present (custom-sandbox:9)"
    assert len(fake.calls) == 1
    argv, kwargs = fake.calls[0]
    assert argv == ["docker", "image", "inspect", "custom-sandbox:9"]
    assert argv == [cfg.agent_sandbox_runtime, "image", "inspect", cfg.agent_sandbox_image]
    assert kwargs["timeout"] == 10.0


def test_absent_line():
    """SIMULATION E14: a non-zero exit reads absent with the exit code."""
    line = sandbox_image_line(config(), run=FakeRun(returncode=1))
    assert line == ("  [WARN] agent-sandbox-image: absent "
                    "(custom-sandbox:9 not found locally (docker image inspect exit 1))")


def test_no_runtime_line():
    """SIMULATION E14: a missing runtime binary reads absent; no exception escapes."""
    line = sandbox_image_line(config(), run=FakeRun(exc=FileNotFoundError("docker")))
    assert line == "  [WARN] agent-sandbox-image: absent (no container runtime found: docker)"


def test_timeout_line():
    """SIMULATION E14: a runtime that does not answer reads absent with the timeout."""
    exc = subprocess.TimeoutExpired(["docker", "image", "inspect", "custom-sandbox:9"], 10.0)
    line = sandbox_image_line(config(), run=FakeRun(exc=exc))
    assert "absent (docker did not answer within 10s)" in line


def test_blank_setting_line(monkeypatch):
    """SIMULATION E14: a blank image setting reads absent without probing."""
    monkeypatch.setenv("AGENT_SANDBOX_IMAGE", "")
    reset_config()
    fake = FakeRun(returncode=0)
    line = sandbox_image_line(config(), run=fake)
    assert line == ("  [WARN] agent-sandbox-image: absent "
                    "(AGENT_SANDBOX_RUNTIME or AGENT_SANDBOX_IMAGE is blank)")
    assert fake.calls == []


def test_liveness_doctor_cli(monkeypatch, capsys):
    """SIMULATION E14: `liveness doctor` prints the image line then the egress-proxy line and always exits 0."""
    monkeypatch.setenv("AGENT_SANDBOX_PROXY", "")
    reset_config()
    fake = FakeRun(exc=FileNotFoundError("docker"))
    monkeypatch.setattr("loom.core.agent_sandbox.subprocess.run", fake)
    rc = liveness.main(["doctor"])
    assert rc == 0
    out = capsys.readouterr().out
    assert [ln.strip() for ln in out.strip().splitlines()] == [
        "[WARN] agent-sandbox-image: absent (no container runtime found: docker)",
        "[WARN] agent-sandbox-egress-proxy: unset (AGENT_SANDBOX_PROXY is blank)",
    ]
    assert len(fake.calls) == 1
