"""sandbox-workspace-gate-preflight-hold: ONE sandbox probe per wave before any gate.

Hermetic: the GraphDeps.sandbox_run seam is the ONE fake; no docker, network or sleeps.
"""

from __future__ import annotations

import subprocess
from typing import Any

import pytest

from loom.config import reset_config
from loom.core import graph
from loom.core.agent_sandbox import (
    SANDBOX_IMAGE_MISSING,
    SANDBOX_RUNTIME_MISSING,
    SANDBOX_UNAVAILABLE_HOLD_KIND,
    AgentSandboxUnavailableError,
)
from loom.core.events import EventLedger
from loom.core.graph import GraphDeps
from loom.resources import ResourceUnavailableError

pytestmark = pytest.mark.unit

_SANDBOX_KINDS = {"agent_sandbox_unavailable", "sandboxed_check_ran", "agent_sandbox_call_built"}


@pytest.fixture(autouse=True)
def _fresh_config():
    reset_config()
    yield
    reset_config()


class _Run:
    """THE fake for GraphDeps.sandbox_run: records (argv, kwargs); exit code scripted by argv[1]."""

    def __init__(self, codes: dict[str, int] | None = None) -> None:
        self.codes = codes or {}
        self.calls: list[tuple[list[str], dict[str, Any]]] = []

    def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append((list(argv), kwargs))
        code = self.codes.get(argv[1], 0)
        return subprocess.CompletedProcess(argv, code, stdout="", stderr="")


def _deps(ledger: EventLedger, fake: _Run, provisions: list[dict[str, Any]]) -> GraphDeps:
    return GraphDeps(
        plane=None, engine=None, run_agent=lambda *_a, **_k: None,
        provision=lambda **kw: provisions.append(kw) or (_ for _ in ()).throw(
            AssertionError("provisioned")),
        ledger=ledger, sandbox_run=fake)


def _state(wave: list[str]) -> dict[str, Any]:
    return {"run_id": "r1", "repo_url": "/x", "user_id": "u", "waves": [wave],
            "wave_index": 0, "plane_refs": {}, "plan_contracts": {}, "log": []}


def _mode_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_SANDBOX", "true")
    reset_config()


def _ledger(tmp_path) -> EventLedger:
    return EventLedger(tmp_path / "state" / "events.jsonl")


def _rows(ledger: EventLedger, kind: str) -> list[dict[str, Any]]:
    return [r for r in ledger.read() if r["kind"] == kind]


def test_runtime_missing_holds_before_any_gate(tmp_path, monkeypatch):
    """E14/S1-7: runtime missing -> environment hold before transition/provision/gates."""
    _mode_on(monkeypatch)
    ledger, fake, provisions = _ledger(tmp_path), _Run(codes={"version": 1}), []
    deps = _deps(ledger, fake, provisions)
    with pytest.raises(AgentSandboxUnavailableError) as info:
        graph._wave_execute(deps, _state(["s1"]))
    exc = info.value
    assert exc.reason == SANDBOX_RUNTIME_MISSING
    assert isinstance(exc, ResourceUnavailableError)
    assert exc.pending_gate["failure_class"] == "environment"
    assert exc.pending_gate["kind"] == SANDBOX_UNAVAILABLE_HOLD_KIND
    assert provisions == []
    assert [argv[1] for argv, _ in fake.calls] == ["version"]
    rows = _rows(ledger, "agent_sandbox_unavailable")
    assert len(rows) == 1
    assert rows[0]["detail"]["reason"] == "runtime_missing"
    assert rows[0]["detail"]["stage"] == "workspace_gate_preflight"
    assert _rows(ledger, "work_failure") == []
    assert _rows(ledger, "sandboxed_check_ran") == []


def test_image_missing_holds_before_any_gate(tmp_path, monkeypatch):
    """E14/S1-7: image missing -> environment hold after exactly version + image inspect."""
    _mode_on(monkeypatch)
    ledger, fake, provisions = _ledger(tmp_path), _Run(codes={"image": 1}), []
    deps = _deps(ledger, fake, provisions)
    with pytest.raises(AgentSandboxUnavailableError) as info:
        graph._wave_execute(deps, _state(["s1"]))
    assert info.value.reason == SANDBOX_IMAGE_MISSING
    assert [argv[:2] for argv, _ in fake.calls] == [["docker", "version"], ["docker", "image"]]
    rows = _rows(ledger, "agent_sandbox_unavailable")
    assert len(rows) == 1
    assert rows[0]["detail"]["reason"] == "image_missing"
    assert rows[0]["detail"]["stage"] == "workspace_gate_preflight"
    assert provisions == []
    assert _rows(ledger, "work_failure") == []


def test_mode_off_no_probe_no_event(tmp_path, monkeypatch):
    """E14/S1-7: AGENT_SANDBOX off -> no probe call and no sandbox event (inertness lock)."""
    monkeypatch.delenv("AGENT_SANDBOX", raising=False)
    reset_config()
    ledger, fake, provisions = _ledger(tmp_path), _Run(), []
    deps = _deps(ledger, fake, provisions)
    assert graph._sandbox_gate_preflight(deps, _state([])) is None
    assert isinstance(graph._wave_execute(deps, _state([])), dict)
    assert fake.calls == []
    assert [r for r in ledger.read() if r["kind"] in _SANDBOX_KINDS] == []


def test_mode_on_present_probes_once_per_wave(tmp_path, monkeypatch):
    """E14/S1-7: sandbox present -> exactly one version + one image probe per wave, no hold."""
    _mode_on(monkeypatch)
    ledger, fake, provisions = _ledger(tmp_path), _Run(), []
    deps = _deps(ledger, fake, provisions)
    graph._wave_execute(deps, _state([]))
    assert len(fake.calls) == 2
    assert _rows(ledger, "agent_sandbox_unavailable") == []
