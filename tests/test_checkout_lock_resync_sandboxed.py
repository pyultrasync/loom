"""checkout-lock-resync-sandboxed: the planning checkout's lock resync runs in the token-free
check container when AGENT_SANDBOX is on, holds on a missing runtime, and is unchanged off."""
import subprocess
from functools import partial

import pytest

from loom.config import Config, reset_config
from loom.core import events
from loom.core.agent_sandbox import (
    SANDBOX_RUNTIME_MISSING,
    SANDBOX_UNAVAILABLE_HOLD_KIND,
    AgentSandboxUnavailableError,
    build_check_command,
)
from loom.plan import __main__ as plan_main
from loom.plan import checkout_sync
from loom.plan.checkout_sync import LOCK_RESYNC_LABEL, SYNCED, _default_resync, sync_checkout_ff
from loom.workspace import env_provision
from tests.test_planning_ff_lock_resync import _FakeGit, _run_main, guard_env  # noqa: F401

pytestmark = pytest.mark.unit


class _Run:
    """The ONE run-seam fake: records (argv, kwargs) and scripts a returncode or an
    exception per argv[1] ('version', 'image', 'run'); the default is 0."""

    def __init__(self, script: dict | None = None):
        self.script = script or {}
        self.calls: list[tuple[list[str], dict]] = []

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        outcome = self.script.get(argv[1], 0)
        if isinstance(outcome, BaseException):
            raise outcome
        return subprocess.CompletedProcess(argv, outcome, "", "")


def _collector():
    emitted: list[tuple[str, dict]] = []

    def emit(kind, detail):
        emitted.append((kind, detail))

    return emitted, emit


def test_mode_on_resync_runs_in_check_container(monkeypatch, tmp_path):
    """Mode on: probe version then image, then uv sync inside the check container with the
    installer's cwd/timeout, and ONE sandboxed_check_ran per call. SIMULATION E14 / scenario 5."""
    monkeypatch.setenv("AGENT_SANDBOX", "true")
    cfg = Config()
    fake = _Run()
    emitted, emit = _collector()
    uv = [*env_provision.INSTALL_CMD, "--project", str(tmp_path)]

    assert _default_resync(tmp_path, run=fake, cfg=cfg, emit=emit) == (0, "")

    assert [c[0][:2] for c in fake.calls[:2]] == [["docker", "version"], ["docker", "image"]]
    assert fake.calls[-1][0] == build_check_command(uv, tmp_path, cfg, base_env={}).argv
    assert fake.calls[-1][0][-5:] == uv
    assert fake.calls[-1][1]["cwd"] == str(tmp_path)
    assert fake.calls[-1][1]["timeout"] == env_provision.INSTALL_TIMEOUT_SEC
    assert [k for k, _ in emitted] == [events.event_sandboxed_check_ran]
    assert emitted[0][1]["label"] == LOCK_RESYNC_LABEL

    _default_resync(tmp_path, run=fake, cfg=cfg, emit=emit)
    assert [k for k, _ in emitted].count(events.event_sandboxed_check_ran) == 2


def test_mode_on_resync_through_guard(monkeypatch, tmp_path):
    """Mode on through sync_checkout_ff: one emit sees ff, the sandboxed check, then the
    resynced event. SIMULATION E14 / scenario 5."""
    monkeypatch.setenv("AGENT_SANDBOX", "true")
    cfg = Config()
    fake = _Run()
    emitted, emit = _collector()

    result = sync_checkout_ff(
        tmp_path, "main", run_git=_FakeGit(lock_changed=True), emit=emit, lock_resync=True,
        resync=partial(_default_resync, run=fake, cfg=cfg, emit=emit))

    assert result.outcome == SYNCED
    assert [k for k, _ in emitted] == [
        events.event_checkout_sync_ff,
        events.event_sandboxed_check_ran,
        events.event_checkout_lock_resynced,
    ]


@pytest.mark.parametrize("version_outcome", [FileNotFoundError("docker"), 127])
def test_mode_on_runtime_missing_holds(monkeypatch, tmp_path, version_outcome):
    """Mode on with no runtime: the probe emits agent_sandbox_unavailable and the hold
    propagates; no install, no container, no resync event. SIMULATION E14 / scenario 5."""
    monkeypatch.setenv("AGENT_SANDBOX", "true")
    cfg = Config()
    fake = _Run({"version": version_outcome})
    emitted, emit = _collector()

    with pytest.raises(AgentSandboxUnavailableError) as exc_info:
        sync_checkout_ff(
            tmp_path, "main", run_git=_FakeGit(lock_changed=True), emit=emit, lock_resync=True,
            resync=partial(_default_resync, run=fake, cfg=cfg, emit=emit))

    assert exc_info.value.reason == SANDBOX_RUNTIME_MISSING
    assert exc_info.value.pending_gate["kind"] == SANDBOX_UNAVAILABLE_HOLD_KIND
    assert len(fake.calls) == 1
    assert fake.calls[0][0][:2] == ["docker", "version"]
    kinds = [k for k, _ in emitted]
    assert kinds == [events.event_checkout_sync_ff, events.event_agent_sandbox_unavailable]
    for absent in (events.event_sandboxed_check_ran, events.event_checkout_lock_resynced,
                   events.event_checkout_lock_resync_failed):
        assert absent not in kinds


def test_mode_off_unprefixed_no_event(monkeypatch, tmp_path):
    """Mode off: the prior host installer call byte-for-byte, no event.
    SIMULATION E14 / scenario 5."""
    monkeypatch.delenv("AGENT_SANDBOX", raising=False)
    fake = _Run()
    emitted, emit = _collector()
    uv = [*env_provision.INSTALL_CMD, "--project", str(tmp_path)]

    _default_resync(tmp_path, run=fake, cfg=Config(), emit=emit)

    assert fake.calls == [(uv, {"cwd": str(tmp_path), "check": False, "capture_output": True,
                                "text": True, "timeout": env_provision.INSTALL_TIMEOUT_SEC})]
    assert emitted == []


def test_default_resync_receives_guard_emit(monkeypatch, tmp_path):
    """With no resync= the guard binds its own emit into the default resync.
    SIMULATION E14 / scenario 5."""
    recorded: dict = {}

    def recorder(_path, **kw):
        recorded.update(kw)
        return 0, ""

    monkeypatch.setattr(checkout_sync, "_default_resync", recorder)
    _emitted, emit = _collector()

    sync_checkout_ff(tmp_path, "main", run_git=_FakeGit(lock_changed=True), emit=emit,
                     lock_resync=True)

    assert recorded["emit"] is emit


@pytest.mark.usefixtures("plane_board")
def test_main_holds_on_sandbox_unavailable(guard_env, tmp_path):  # noqa: F811
    """A sandbox-unavailable hold from the guard exits 1 with nothing persisted and no
    planned-against event. SIMULATION E14 / scenario 5."""
    guard_env.setenv("PLANNING_CHECKOUT_LOCK_RESYNC", "true")
    reset_config()

    def stub(_checkout_path, _branch, **_kwargs):
        raise AgentSandboxUnavailableError(SANDBOX_RUNTIME_MISSING, {})

    guard_env.setattr(plan_main, "sync_checkout_ff", stub)
    code, captured, ledger = _run_main(tmp_path)

    assert code == 1
    assert captured == []
    assert events.event_planning_planned_against_commit not in [r["kind"] for r in ledger.read()]
