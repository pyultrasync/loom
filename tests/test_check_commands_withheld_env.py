"""check-commands-withheld-env (DARK, CHECK_COMMANDS_WITHHELD_ENV): every target-repo
check command loom runs through the run_lint seam (lint gate, prepush full gate,
prepush battery commands) gets the withheld agent env (transports.build_withheld_env)
instead of inheriting the server env; one typed check_command_env_withheld per gate call.

SIMULATION coverage: check-commands-withheld-env. Hermetic: real git in tmpdirs, a real
sqlite engine, THE shared run_lint/run_agent fakes, fake credentials via monkeypatch,
injected clocks, no network. One real child process (sys.executable) in the seam test.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest
from sqlmodel import Session

import loom.core.graph as G
from loom.config import reset_config
from loom.core.contracts import PlanContract
from loom.core.events import (
    EventLedger,
    event_battery_declared_commands_recorded,
    event_check_command_env_withheld,
)
from loom.core.graph import GraphDeps, _default_run_lint, _lint_gate, _prepush_gate
from loom.core.transports import _build_agent_env, build_withheld_env
from loom.plan.edges import set_issue_advances
from loom.storage import Run, RunStatus, init_db, make_engine
from loom.workspace.git import run_git
from loom.workspace.isolation import Workspace
from tests.fakes.prepush_gate import FakeRunLint, RecordingAgent

pytestmark = pytest.mark.unit

IDENT = ["-c", "user.name=loom-test", "-c", "user.email=t@loom.test", "-c", "commit.gpgsign=false"]


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "ckpt.sqlite"))
    monkeypatch.setenv("PLANE_API_TOKEN", "fake-plane-token")
    monkeypatch.setenv("LOOM_SECRET_KEY", "fake-secret")
    monkeypatch.setenv("SHIP_APPROVAL", "auto")
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CHECK_COMMANDS_WITHHELD_ENV", "false")
    monkeypatch.delenv("SHIP_PREPUSH_BATTERY_COMMANDS", raising=False)
    reset_config()
    yield monkeypatch
    reset_config()


def _on(env, *names: str) -> None:
    for name in names:
        env.setenv(name, "true")
    reset_config()


@pytest.fixture
def ws(tmp_path) -> Path:
    # Requested BEFORE `env` so the repo is built with the ambient git, not /usr/bin's.
    wt = tmp_path / "wt"
    run_git(["init", "--initial-branch=main", str(wt)])
    (wt / ".gitignore").write_text(".venv/\n")
    (wt / "a.py").write_text("x = 1\n")
    run_git(["-C", str(wt), "add", "-A"])
    run_git(["-C", str(wt), *IDENT, "commit", "-q", "-m", "seed"])
    greet = wt / ".venv" / "bin" / "greet"
    greet.parent.mkdir(parents=True)
    greet.write_text("#!/bin/sh\necho hello\n")
    os.chmod(greet, 0o755)
    return wt


@pytest.fixture
def engine(tmp_path):
    eng = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(eng)
    with Session(eng) as s:
        s.add(Run(run_id="r1", user_id="u1", need="build", repo_url="/local",
                  status=RunStatus.running, program_id="PG", plane_issue_id="N1"))
        s.commit()
        set_issue_advances(s, program_id="PG", issue_id="N1", advances=["uc-greet"],
                           now=lambda: 0.0)
    return eng


def _record(tmp_path, commands=("greet Ada",)) -> None:
    EventLedger(tmp_path / "events.jsonl", now=lambda: 0.0).append(
        kind=event_battery_declared_commands_recorded, run_id="greeter",
        detail={"use_case_id": "uc-greet", "declared_commands": list(commands)})


def _deps(engine, lint, ledger) -> GraphDeps:
    return GraphDeps(plane=None, engine=engine, run_agent=RecordingAgent(), run_lint=lint,
                     run_gate2=lambda workspace, contract: (0, ""),
                     head_sha=lambda path: "sha",
                     commit_workspace=lambda path, message: True,
                     sleep=lambda s: None, monotonic=lambda: 0.0, now=lambda: 0.0,
                     ledger=ledger)


def _state() -> dict:
    return {"user_id": "u1", "run_id": "r1", "program_id": "PG",
            "brief": {"program": "greeter"}}


def _plan() -> PlanContract:
    return PlanContract(slug="p1", title="t", objective="o", allowed_files=["a.py"])


def _wsobj(wt: Path) -> Workspace:
    return Workspace(path=wt, branch="impl/x", mode="worktree", lease_id="L1")


def _ledger(tmp_path) -> EventLedger:
    return EventLedger(tmp_path / "run-events.jsonl", now=lambda: 0.0)


def _withheld(ledger: EventLedger) -> list[dict]:
    return [e["detail"] for e in ledger.read() if e["kind"] == event_check_command_env_withheld]


def _assert_withheld(kw: dict) -> None:
    e = kw["env"]
    assert "PLANE_API_TOKEN" not in e and "LOOM_SECRET_KEY" not in e
    assert "SHIP_APPROVAL" not in e and "GRAPH_CHECKPOINT_PATH" not in e
    assert "MODEL_GATE_EXEMPT" not in e
    assert e["PATH"] == "/usr/bin:/bin" and "HOME" in e


def _ref() -> dict[str, str]:
    return {"project_id": "P", "issue_id": "I"}


def _lint_engine(tmp_path):
    eng = make_engine(f"sqlite:///{tmp_path / 'lint.db'}")
    init_db(eng)
    return eng


def test_switch_default_on(env):
    """check-commands-withheld-env: unset or blank resolves on; only an explicit
    false/0/no/off (case- and space-insensitive) resolves off."""
    from loom.config import config
    env.delenv("CHECK_COMMANDS_WITHHELD_ENV", raising=False)
    reset_config()
    assert config().check_commands_withheld_env is True
    for raw, expected in (("", True), ("true", True), ("false", False), ("0", False),
                          ("no", False), ("off", False), (" OFF ", False)):
        env.setenv("CHECK_COMMANDS_WITHHELD_ENV", raw)
        reset_config()
        assert config().check_commands_withheld_env is expected, raw


def test_lint_gate_unset_withholds(env, tmp_path):
    """check-commands-withheld-env: with the switch unset (default-on) the lint gate
    autofix + check both get the withheld env; one check_command_env_withheld event."""
    env.delenv("CHECK_COMMANDS_WITHHELD_ENV", raising=False)
    reset_config()
    env.setattr(G, "_discover_lint_cmd", lambda p: ["ruff", "check", "."])
    lint, ledger = FakeRunLint(), _ledger(tmp_path)
    wt = tmp_path / "wt"
    wt.mkdir()
    _lint_gate(_deps(_lint_engine(tmp_path), lint, ledger), _state(), _wsobj(wt), _plan(), "p1")
    assert len(lint.calls) == 2
    for _cmd, _cwd, kw in lint.calls:
        _assert_withheld(kw)
    assert _withheld(ledger) == [{"gate": "lint", "kept": sorted(lint.calls[0][2]["env"])}]


def test_lint_gate_explicit_off_inherits(env, tmp_path):
    """check-commands-withheld-env: an explicit false keeps today's inherit path — no env
    kwarg on any run_lint call and no check_command_env_withheld event."""
    env.setenv("CHECK_COMMANDS_WITHHELD_ENV", "false")
    reset_config()
    env.setattr(G, "_discover_lint_cmd", lambda p: ["ruff", "check", "."])
    lint, ledger = FakeRunLint(), _ledger(tmp_path)
    wt = tmp_path / "wt"
    wt.mkdir()
    _lint_gate(_deps(_lint_engine(tmp_path), lint, ledger), _state(), _wsobj(wt), _plan(), "p1")
    assert lint.calls
    assert all(kw == {} for _cmd, _cwd, kw in lint.calls)
    assert _withheld(ledger) == []


def test_builder_shared_with_agent_env(env):
    """check-commands-withheld-env: agent env and check-command env share ONE allowlist;
    only the agent gets MODEL_GATE_EXEMPT; credentials never pass."""
    withheld = build_withheld_env()
    assert _build_agent_env() == {**withheld, "MODEL_GATE_EXEMPT": "1"}
    assert "PLANE_API_TOKEN" not in withheld
    assert "PATH" in withheld and "HOME" in withheld


def test_default_seam_env_reaches_child(env, tmp_path):
    """check-commands-withheld-env: the default run_lint seam passes env= to the real
    child; omitting env inherits the server env exactly as today (inert lock)."""
    cmd = [sys.executable, "-c", "import json,os;print(json.dumps(sorted(os.environ)))"]
    code, output = _default_run_lint(cmd, str(tmp_path), env=build_withheld_env())
    assert code == 0
    keys = json.loads(output)
    assert "PLANE_API_TOKEN" not in keys and "LOOM_SECRET_KEY" not in keys
    assert "PATH" in keys and "HOME" in keys
    code, output = _default_run_lint(cmd, str(tmp_path))
    assert code == 0
    assert "PLANE_API_TOKEN" in json.loads(output)


def test_lint_gate_on_withholds(env, tmp_path):
    """check-commands-withheld-env: lint gate autofix + check both get the withheld env;
    one check_command_env_withheld event (gate lint, kept key names)."""
    _on(env, "CHECK_COMMANDS_WITHHELD_ENV")
    env.setattr(G, "_discover_lint_cmd", lambda p: ["ruff", "check", "."])
    lint, ledger = FakeRunLint(), _ledger(tmp_path)
    wt = tmp_path / "wt"
    wt.mkdir()
    _lint_gate(_deps(_lint_engine(tmp_path), lint, ledger), _state(), _wsobj(wt), _plan(), "p1")
    assert len(lint.calls) == 2
    for _cmd, _cwd, kw in lint.calls:
        _assert_withheld(kw)
    assert _withheld(ledger) == [{"gate": "lint", "kept": sorted(lint.calls[0][2]["env"])}]


def test_prepush_full_gate_on_withholds(env, tmp_path, engine):
    """check-commands-withheld-env: every prepush full-gate command gets the withheld env;
    exactly one check_command_env_withheld event with gate prepush."""
    _on(env, "CHECK_COMMANDS_WITHHELD_ENV")
    env.setattr(G, "_discover_full_gate_cmds", lambda w: [["ruff", "check", "."], ["pytest"]])
    lint, ledger = FakeRunLint(), _ledger(tmp_path)
    wt = tmp_path / "wt"
    wt.mkdir()
    result = _prepush_gate(_deps(engine, lint, ledger), _state(), _wsobj(wt), _plan(), "p1",
                           _ref())
    assert result[0] is True
    assert len(lint.calls) == 2
    for _cmd, _cwd, kw in lint.calls:
        _assert_withheld(kw)
    events = _withheld(ledger)
    assert len(events) == 1 and events[0]["gate"] == "prepush"


@pytest.mark.slow
def test_prepush_battery_on_withholds(ws, engine, env, tmp_path):
    """check-commands-withheld-env: prepush battery commands keep their timeout and get the
    withheld env; one check_command_env_withheld event with gate prepush."""
    _on(env, "CHECK_COMMANDS_WITHHELD_ENV", "SHIP_PREPUSH_BATTERY_COMMANDS")
    _record(tmp_path)
    env.setattr(G, "_discover_full_gate_cmds", lambda w: [])
    lint, ledger = FakeRunLint(), _ledger(tmp_path)
    _prepush_gate(_deps(engine, lint, ledger), _state(), _wsobj(ws), _plan(), "p1", _ref())
    battery = lint.battery_calls()
    assert battery
    for _cmd, _cwd, kw in battery:
        assert "timeout_sec" in kw
        _assert_withheld(kw)
    events = _withheld(ledger)
    assert len(events) == 1 and events[0]["gate"] == "prepush"


@pytest.mark.slow
def test_switch_off_inert(ws, engine, env, tmp_path):
    """check-commands-withheld-env: setting off -> no env kwarg on any run_lint call (lint,
    full gate, battery) and no check_command_env_withheld event."""
    _on(env, "SHIP_PREPUSH_BATTERY_COMMANDS")
    _record(tmp_path)
    env.setattr(G, "_discover_lint_cmd", lambda p: ["ruff", "check", "."])
    lint, lint_ledger = FakeRunLint(), EventLedger(tmp_path / "lint-events.jsonl",
                                                   now=lambda: 0.0)
    _lint_gate(_deps(engine, lint, lint_ledger), _state(), _wsobj(ws), _plan(), "p1")
    assert lint.calls and all(kw == {} for _c, _w, kw in lint.calls)

    env.setattr(G, "_discover_full_gate_cmds", lambda w: [["ruff", "check", "."]])
    gate, ledger = FakeRunLint(), _ledger(tmp_path)
    _prepush_gate(_deps(engine, gate, ledger), _state(), _wsobj(ws), _plan(), "p1", _ref())
    battery = gate.battery_calls()
    assert battery and all(kw == {"timeout_sec": 60.0} for _c, _w, kw in battery)
    plain = [c for c in gate.calls if c not in battery]
    assert plain and all(kw == {} for _c, _w, kw in plain)

    assert _withheld(lint_ledger) == [] and _withheld(ledger) == []
