"""check-commands-withheld-env for the B28 import smoke.

SIMULATION coverage: check-commands-withheld-env (B28 import smoke). With
CHECK_COMMANDS_WITHHELD_ENV on, the per-module import subprocess — the one that
executes work-repo code — gets the withheld agent env (transports.build_withheld_env,
the same allowlist the lint/prepush check commands get) and one typed
check_command_env_withheld event (gate="import_smoke") names the kept KEYS. Off, the
seam is called exactly as today. Hermetic: a recording subprocess.run fake, a .venv
stub, real sqlite in tmp_path, injected clocks — no real git, no real interpreter.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from loom.config import reset_config
from loom.core import graph as G
from loom.core.contracts import PlanContract
from loom.core.events import EventLedger, event_check_command_env_withheld
from loom.core.graph import GraphDeps
from loom.core.import_smoke import _default_import_smoke
from loom.core.transports import AgentResult, TokenUsage, build_withheld_env
from loom.storage import init_db, make_engine
from loom.workspace.isolation import Workspace

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _pin_unchanged_workspace_decision_off(monkeypatch):
    """Pin UNCHANGED_WORKSPACE_DECISION off (it defaults on): these tests drive fake
    implementers that leave the workspace unchanged and assert the switch-off path."""
    from loom.config import reset_config
    monkeypatch.setenv("UNCHANGED_WORKSPACE_DECISION", "false")
    reset_config()

_SERVER_VARS = ("PLANE_API_TOKEN", "LOOM_SECRET_KEY", "GRAPH_CHECKPOINT_PATH")


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "ckpt.sqlite"))
    monkeypatch.setenv("PLANE_API_TOKEN", "fake-plane-token")
    monkeypatch.setenv("LOOM_SECRET_KEY", "fake-secret")
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CHECK_COMMANDS_WITHHELD_ENV", "false")
    reset_config()
    yield monkeypatch
    reset_config()


def _on(env) -> None:
    env.setenv("CHECK_COMMANDS_WITHHELD_ENV", "true")
    reset_config()


class RecRun:
    """subprocess.run seam: records every (cmd, kwargs); git diff lists one touched
    module, git status lists nothing untracked, every import succeeds."""

    def __init__(self) -> None:
        self.calls: list[tuple[list[str], dict]] = []

    def __call__(self, cmd, **kwargs):
        self.calls.append((list(cmd), kwargs))
        if "diff" in cmd:
            return SimpleNamespace(returncode=0, stdout="mod.py\n", stderr="")
        if "status" in cmd:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def git_calls(self) -> list[dict]:
        return [kw for cmd, kw in self.calls if cmd[0] == "git"]

    def import_calls(self) -> list[dict]:
        return [kw for cmd, kw in self.calls if cmd[0] != "git"]


def _workspace(root: Path) -> Path:
    """A tmp dir with a ``.git/`` dir and an executable ``.venv/bin/python`` stub."""
    (root / ".git").mkdir(parents=True)
    venv = root / ".venv" / "bin"
    venv.mkdir(parents=True)
    python = venv / "python"
    python.write_text("#!/bin/sh\n")
    python.chmod(0o755)
    return root


def _result() -> AgentResult:
    return AgentResult(text="done", usage=TokenUsage(input_tokens=1, output_tokens=1))


def _deps(tmp_path, *, import_smoke, ledger) -> GraphDeps:
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    return GraphDeps(
        plane=None, engine=engine,
        run_agent=lambda workspace, prompt, *, model, **kwargs: _result(),
        head_sha=lambda path: f"sha-{Path(path).name}",
        run_lint=lambda cmd, cwd, **kw: (0, ""), import_smoke=import_smoke,
        run_gate2=lambda workspace, contract: (0, ""),
        commit_workspace=lambda path, message: True,
        sleep=lambda s: None, monotonic=lambda: 0.0, now=lambda: 0.0,
        ledger=ledger,
    )


def _state() -> dict:
    return {
        "user_id": "u1", "run_id": "r1", "repo_url": "https://x/y",
        "waves": [["p1"]], "wave_index": 0, "failed_plans": [],
        "plane_refs": {"p1": {"project_id": "P", "issue_id": "I"}},
        "plan_contracts": {"p1": PlanContract(
            slug="p1", title="t", objective="o", allowed_files=["a.py"]).model_dump()},
        "log": [],
    }


def _run_wave(tmp_path, monkeypatch, *, import_smoke) -> EventLedger:
    ws = tmp_path / "wt" / "p1"
    ledger = EventLedger(tmp_path / "ev.jsonl", now=lambda: 0.0)
    deps = _deps(tmp_path, import_smoke=import_smoke, ledger=ledger)
    monkeypatch.setattr(G, "_pl_transition", lambda *a, **k: None)
    monkeypatch.setattr(
        deps, "provision",
        lambda **kw: Workspace(path=ws, branch="impl/p1", mode="worktree", lease_id="L1"))
    G._wave_execute(deps, _state())
    return ledger


def _withheld(ledger: EventLedger) -> list[dict]:
    return [e["detail"] for e in ledger.read() if e["kind"] == event_check_command_env_withheld]


def test_seam_env_reaches_import_subprocess_only(tmp_path):
    """check-commands-withheld-env: env= lands on the import subprocess only; the
    git diff/status calls (loom machinery) never get it."""
    ws = str(_workspace(tmp_path / "ws"))
    rec = RecRun()
    _default_import_smoke(ws, "BASE", run=rec, env={"PATH": "/usr/bin:/bin"})
    imports = rec.import_calls()
    assert len(imports) == 1
    assert imports[0]["env"] == {"PATH": "/usr/bin:/bin"}
    git = rec.git_calls()
    assert len(git) == 2
    assert all("env" not in kw for kw in git)


def test_seam_without_env_is_byte_identical(tmp_path):
    """check-commands-withheld-env: no env arg -> today's import kwargs exactly."""
    ws = str(_workspace(tmp_path / "ws"))
    rec = RecRun()
    _default_import_smoke(ws, "BASE", run=rec)
    assert rec.import_calls() == [{"cwd": ws, "capture_output": True, "text": True}]


def test_setting_on_withholds_server_vars_end_to_end(tmp_path, env, monkeypatch):
    """check-commands-withheld-env: setting on -> _wave_execute's B28 smoke runs the
    import with build_withheld_env() and ledgers ONE event naming kept keys only."""
    _on(env)
    _workspace(tmp_path / "wt" / "p1")
    rec = RecRun()
    ledger = _run_wave(
        tmp_path, monkeypatch,
        import_smoke=lambda ws, base, **kw: _default_import_smoke(ws, base, run=rec, **kw))
    imports = rec.import_calls()
    assert len(imports) == 1
    child_env = imports[0]["env"]
    for var in _SERVER_VARS:
        assert var not in child_env
    assert child_env == build_withheld_env()
    assert child_env["PATH"] == "/usr/bin:/bin"
    withheld = _withheld(ledger)
    assert withheld == [{"gate": "import_smoke", "kept": sorted(build_withheld_env())}]
    rendered = json.dumps(withheld)
    for value in [*child_env.values(), "fake-plane-token", "fake-secret"]:
        assert value not in rendered


def test_setting_off_is_todays_behaviour(tmp_path, env, monkeypatch):
    """check-commands-withheld-env: setting off -> the import call carries no env
    kwarg (the child inherits the parent env exactly as today), zero events, and a
    2-positional-arg seam is called with exactly (ws_path, base_sha)."""
    _workspace(tmp_path / "wt" / "p1")
    rec = RecRun()
    ledger = _run_wave(
        tmp_path, monkeypatch,
        import_smoke=lambda ws, base, **kw: _default_import_smoke(ws, base, run=rec, **kw))
    imports = rec.import_calls()
    assert len(imports) == 1
    assert "env" not in imports[0]
    assert _withheld(ledger) == []

    calls: list[tuple] = []
    (tmp_path / "two" / "wt" / "p1").mkdir(parents=True)
    _run_wave(tmp_path / "two", monkeypatch,
              import_smoke=lambda ws_path, base_sha: calls.append((ws_path, base_sha)))
    ws2 = tmp_path / "two" / "wt" / "p1"
    assert calls == [(str(ws2), f"sha-{ws2.name}")]


def test_runner_reuses_shared_builder(tmp_path, env, monkeypatch):
    """check-commands-withheld-env: the env comes from the ONE shared builder
    (graph's build_withheld_env), never a second allowlist copy."""
    _on(env)
    monkeypatch.setattr(G, "build_withheld_env", lambda: {"PATH": "X"})
    _workspace(tmp_path / "wt" / "p1")
    rec = RecRun()
    _run_wave(
        tmp_path, monkeypatch,
        import_smoke=lambda ws, base, **kw: _default_import_smoke(ws, base, run=rec, **kw))
    assert [kw["env"] for kw in rec.import_calls()] == [{"PATH": "X"}]
