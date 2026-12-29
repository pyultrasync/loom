"""sandbox-unavailable-environment-hold: with AGENT_SANDBOX on, a missing container runtime
or image HOLDS the run (environment class, resource_paused + typed pending_gate) and the
agent never runs bare. Matrix: S1-4 (run_agent seam), E14 (environment hold)."""
import subprocess

import pytest
from sqlmodel import Session

from loom.config import Config, reset_config
from loom.core import transports
from loom.core.agent_sandbox import AgentSandboxUnavailableError
from loom.core.events import EventLedger
from loom.core.failures import classify_failure_with_rule
from loom.core.graph import GraphDeps
from loom.core.graph_main import main
from loom.resources import ResourceUnavailableError
from loom.storage import Run, RunStatus, init_db, make_engine
from tests.fakes.plane import FakePlane
from tests.test_transports import SAMPLE, FakeProc, FakeRun, FakeSleep, _ws

pytestmark = pytest.mark.unit

_TOKEN = "sk-ant-oat01-hold-test-token"
_IMAGE = "loom-agent-sandbox:latest"
_RUNTIME_PROBE = ["docker", "version"]
_IMAGE_PROBE = ["docker", "image", "inspect", _IMAGE]


def _gate(reason):
    return {"kind": "agent_sandbox_unavailable", "reason": reason, "failure_class": "environment"}


def _sandbox_on(monkeypatch):
    monkeypatch.setenv("AGENT_SANDBOX", "true")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", _TOKEN)
    return Config()


def _assert_no_agent_spawn(fake, cfg):
    for argv, _kw in fake.calls:
        assert argv[0] != cfg.claude_bin
        assert not (len(argv) > 1 and argv[1] == "run")


@pytest.mark.parametrize("result", [
    FileNotFoundError("docker"),
    FakeProc(1, "", "Cannot connect to the Docker daemon"),
    FakeProc(126, "", "permission denied"),
    FakeProc(1),
    subprocess.TimeoutExpired(["docker"], 30),
], ids=["not-found", "daemon-down", "permission-denied", "empty-reply", "timeout"])
def test_runtime_probe_failure_holds_runtime_missing(tmp_path, monkeypatch, result):
    """Matrix: S1-4, E14 — runtime probe fails: typed hold, one event, no agent spawn."""
    cfg = _sandbox_on(monkeypatch)
    fake = FakeRun(result)
    emitted = []
    with pytest.raises(AgentSandboxUnavailableError) as ei:
        transports.run_agent(_ws(tmp_path), "hi", model="m", run=fake, cfg=cfg,
                             emit=lambda k, d: emitted.append((k, d)))
    assert isinstance(ei.value, ResourceUnavailableError)
    assert ei.value.reason == "runtime_missing"
    assert ei.value.pending_gate == _gate("runtime_missing")
    assert len(fake.calls) == 1
    assert fake.calls[0][0] == _RUNTIME_PROBE
    assert [k for k, _ in emitted] == ["agent_sandbox_unavailable"]
    assert emitted[0][1]["failure_class"] == "environment"
    assert emitted[0][1]["reason"] == "runtime_missing"
    _assert_no_agent_spawn(fake, cfg)


@pytest.mark.parametrize("result", [
    FakeProc(1, "", f"Error: No such image: {_IMAGE}"),
    FakeProc(1),
    OSError("x"),
], ids=["no-such-image", "empty-reply", "oserror"])
def test_image_probe_failure_holds_image_missing(tmp_path, monkeypatch, result):
    """Matrix: S1-4, E14 — runtime present, image probe fails: image_missing hold, no spawn."""
    cfg = _sandbox_on(monkeypatch)
    fake = FakeRun(FakeProc(0), result)
    emitted = []
    with pytest.raises(AgentSandboxUnavailableError) as ei:
        transports.run_agent(_ws(tmp_path), "hi", model="m", run=fake, cfg=cfg,
                             emit=lambda k, d: emitted.append((k, d)))
    assert ei.value.reason == "image_missing"
    assert ei.value.pending_gate == _gate("image_missing")
    assert len(fake.calls) == 2
    assert fake.calls[1][0] == _IMAGE_PROBE
    assert [k for k, _ in emitted] == ["agent_sandbox_unavailable"]
    assert emitted[0][1]["reason"] == "image_missing"
    _assert_no_agent_spawn(fake, cfg)


def test_probes_use_withheld_env_and_no_wait(tmp_path, monkeypatch):
    """Matrix: S1-4, E14 — probes never carry the token, use the fixed timeout, never sleep."""
    cfg = _sandbox_on(monkeypatch)
    ws = _ws(tmp_path)
    fake = FakeRun(FakeProc(0), FakeProc(0), FakeProc(0, SAMPLE))
    sleep = FakeSleep()
    transports.run_agent(ws, "hi", model="m", run=fake, cfg=cfg, sleep=sleep,
                         emit=lambda k, d: None)
    assert [c[0] for c in fake.calls[:2]] == [_RUNTIME_PROBE, _IMAGE_PROBE]
    for _argv, kw in fake.calls[:2]:
        assert "CLAUDE_CODE_OAUTH_TOKEN" not in kw["env"]
        assert kw["timeout"] == 30.0
    assert sleep.calls == []
    cmd = [cfg.claude_bin, "-p", "hi", "--output-format", "json", "--model", "m"]
    expected = transports.build_sandbox_command(cmd, ws.path, cfg,
                                                base_env=transports._build_agent_env())
    assert fake.calls[2][0] == expected.argv


def test_sandbox_off_runs_no_probe(tmp_path, monkeypatch):
    """Matrix: S1-4, E14 — knob off: exactly one bare call, no probe, no event."""
    monkeypatch.delenv("AGENT_SANDBOX", raising=False)
    cfg = Config()
    fake = FakeRun(FakeProc(0, SAMPLE))
    emitted = []
    transports.run_agent(_ws(tmp_path), "hi", model="m", run=fake, cfg=cfg,
                         emit=lambda k, d: emitted.append((k, d)))
    assert len(fake.calls) == 1
    assert fake.calls[0][0][0] == cfg.claude_bin
    assert emitted == []
    assert not any("version" in argv or "inspect" in argv for argv, _ in fake.calls)


def test_unavailable_classified_environment():
    """Matrix: S1-4, E14 — a catch-all classifier sees the hold as environment, never work."""
    assert classify_failure_with_rule(AgentSandboxUnavailableError("image_missing", {})) == (
        "environment", "isinstance:agent-sandbox-unavailable")


class _SandboxedAgent:
    """run_agent seam routed through the REAL transports.run_agent with the knob on."""

    def __init__(self, cfg, fake, collect):
        self.cfg, self.fake, self.collect = cfg, fake, collect

    def __call__(self, workspace, prompt, *, model, **kwargs):
        return transports.run_agent(workspace, prompt, model=model, cfg=self.cfg,
                                    run=self.fake, emit=self.collect)


def test_graph_main_holds_run_resource_paused(tmp_path, monkeypatch):
    """Matrix: S1-4, E14 — through graph_main the hold lands as resource_paused with the
    typed pending_gate; no failure record, no agent spawn, one unavailable event."""
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "ckpt.sqlite"))
    reset_config()
    try:
        cfg = _sandbox_on(monkeypatch)
        fake = FakeRun(FileNotFoundError("docker"))
        collected = []
        engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
        init_db(engine)
        ledger = EventLedger(tmp_path / "events.jsonl", now=lambda: 111.0)
        deps = GraphDeps(plane=FakePlane(), engine=engine,
                         run_agent=_SandboxedAgent(cfg, fake, lambda k, d: collected.append((k, d))),
                         ledger=ledger, sleep=lambda s: None, monotonic=lambda: 1.0,
                         now=lambda: 1000.0)
        with Session(engine) as session:
            session.add(Run(run_id="r1", user_id="u1", need="build",
                            repo_url="https://github.com/acme/demo",
                            status=RunStatus.running))
            session.commit()

        assert main(["--run", "r1"], deps=deps) == 0

        with Session(engine) as session:
            run = session.get(Run, "r1")
        assert run.status == RunStatus.resource_paused
        assert run.pending_gate == _gate("runtime_missing")
        assert [e for e in ledger.read() if e["kind"] in ("run_failure", "work_failure")] == []
        assert [c[0] for c in fake.calls] == [_RUNTIME_PROBE]
        assert [k for k, _ in collected] == ["agent_sandbox_unavailable"]
    finally:
        reset_config()
