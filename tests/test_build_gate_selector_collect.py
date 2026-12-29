"""build-gate-pinned-selector-collect (DARK, BUILD_GATE_SELECTOR_COLLECT): before review the
build gate runs each recorded pytest battery command scoped to this node collect-only in the
worktree; an empty collection (exit 5, captured) feeds the bounded builder repair loop and
exhaustion blocks the plan; every other outcome is a typed skip.

SIMULATION coverage: build-gate-pinned-selector-collect, E14 (the program resolves inside the
workspace, never bare from ambient PATH). Hermetic: real git in tmpdirs, a real sqlite engine,
THE fakes for the run_lint/run_agent seams, injected clocks, no network.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlmodel import Session

import loom.core.graph as G
from loom.battery.authoring_gate import declared_command_tokens
from loom.battery.command_runner import resolve_declared_program
from loom.config import Config, reset_config
from loom.core.contracts import PlanContract
from loom.core.events import EventLedger, event_battery_declared_commands_recorded
from loom.core.graph import _LINT_REPAIR_MAX, GraphDeps, _selector_collect_gate, _wave_execute
from loom.plan.edges import set_issue_advances
from loom.storage import Run, RunStatus, init_db, make_engine
from loom.workspace.git import run_git
from loom.workspace.isolation import Workspace
from tests.fakes.prepush_gate import FakeRunLint, RecordingAgent

pytestmark = pytest.mark.unit

IDENT = ["-c", "user.name=loom-test", "-c", "user.email=t@loom.test", "-c", "commit.gpgsign=false"]
SAMPLES = json.loads(
    (Path(__file__).parent / "fixtures" / "pytest_collect_only_samples.json").read_text())
EMPTY = (SAMPLES["empty"]["exit_code"], SAMPLES["empty"]["output"])
COLLECTED = (SAMPLES["collected"]["exit_code"], SAMPLES["collected"]["output"])
CMD = "pytest -q -m unit -k uc_a_name"


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "ckpt.sqlite"))
    monkeypatch.delenv("BUILD_GATE_SELECTOR_COLLECT", raising=False)
    monkeypatch.delenv("SHIP_PREPUSH_BATTERY_COMMAND_TIMEOUT_SEC", raising=False)
    reset_config()
    yield monkeypatch
    reset_config()


def _on(env) -> None:
    env.setenv("BUILD_GATE_SELECTOR_COLLECT", "true")
    reset_config()


@pytest.fixture
def ws(tmp_path) -> Path:
    wt = tmp_path / "wt"
    run_git(["init", "--initial-branch=main", str(wt)])
    (wt / ".gitignore").write_text(".venv/\n")
    (wt / "a.py").write_text("x = 1\n")
    run_git(["-C", str(wt), "add", "-A"])
    run_git(["-C", str(wt), *IDENT, "commit", "-q", "-m", "seed"])
    pytest_bin = wt / ".venv" / "bin" / "pytest"
    pytest_bin.parent.mkdir(parents=True)
    pytest_bin.write_text("#!/bin/sh\nexit 0\n")
    os.chmod(pytest_bin, 0o755)
    return wt


@pytest.fixture
def engine(tmp_path):
    eng = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(eng)
    with Session(eng) as s:
        s.add(Run(run_id="r1", user_id="u1", need="build", repo_url="/local",
                  status=RunStatus.running, program_id="PG", plane_issue_id="N1"))
        s.commit()
        set_issue_advances(s, program_id="PG", issue_id="N1", advances=["uc-a"],
                           now=lambda: 0.0)
    return eng


def _record(tmp_path, uc: str = "uc-a", commands=(CMD,)) -> None:
    EventLedger(tmp_path / "events.jsonl", now=lambda: 0.0).append(
        kind=event_battery_declared_commands_recorded, run_id="greeter",
        detail={"use_case_id": uc, "declared_commands": list(commands)})


def _ledger(tmp_path) -> EventLedger:
    return EventLedger(tmp_path / "run-events.jsonl", now=lambda: 0.0)


def _deps(engine, lint, ledger, agent=None, **over) -> GraphDeps:
    kw = {"plane": None, "engine": engine, "run_agent": agent or RecordingAgent(),
          "run_lint": lint, "run_gate2": lambda workspace, contract: (0, ""),
          "head_sha": lambda path: "sha", "commit_workspace": lambda path, message: True,
          "sleep": lambda s: None, "monotonic": lambda: 0.0, "now": lambda: 0.0,
          "ledger": ledger}
    kw.update(over)
    return GraphDeps(**kw)


def _state() -> dict:
    return {"user_id": "u1", "run_id": "r1", "program_id": "PG",
            "brief": {"program": "greeter"}}


def _plan() -> PlanContract:
    return PlanContract(slug="p1", title="t", objective="o", allowed_files=["a.py"])


def _wsobj(wt: Path) -> Workspace:
    return Workspace(path=wt, branch="impl/x", mode="worktree", lease_id="L1")


def _gate(deps, wt: Path):
    return _selector_collect_gate(deps, _state(), _wsobj(wt), _plan(), "p1")


def _kind(ledger: EventLedger, kind: str) -> list[dict]:
    return [e["detail"] for e in ledger.read() if e["kind"] == kind]


def _skips(ledger: EventLedger) -> list[dict]:
    return [d for d in _kind(ledger, "build_selector_collect_skipped") if "source_kind" not in d]


def test_switch_off_is_inert(tmp_path, env, ws, engine):
    """build-gate-pinned-selector-collect: switch off -> [] before any scope read, seam call
    or event."""
    env.setenv("BUILD_GATE_SELECTOR_COLLECT", "false")
    reset_config()
    _record(tmp_path)

    def _boom(*a, **k):
        raise AssertionError("scope read with the switch off")

    env.setattr(G.prepush_battery, "scope_commands", _boom)
    lint, agent, ledger = FakeRunLint(), RecordingAgent(), _ledger(tmp_path)
    assert _gate(_deps(engine, lint, ledger, agent), ws) == []
    assert lint.calls == [] and agent.calls == []
    assert not [e for e in ledger.read() if e["kind"].startswith("build_selector_collect")]


def test_captured_samples_pin_exit_codes():
    """build-gate-pinned-selector-collect: the empty/collected classification is pinned to
    the captured pytest exit codes, not an assumed value."""
    assert SAMPLES["empty"]["exit_code"] == G._COLLECT_EMPTY_EXIT
    assert SAMPLES["collected"]["exit_code"] == 0
    assert "no tests collected" in SAMPLES["empty"]["output"]
    assert "tests collected" in SAMPLES["collected"]["output"]


@pytest.mark.slow
def test_pinned_name_present_passes(tmp_path, env, ws, engine):
    """build-gate-pinned-selector-collect: a selector that collects passes with one typed
    passed event; the argv is the battery resolver's plus --collect-only."""
    _on(env)
    _record(tmp_path)
    lint, agent, ledger = FakeRunLint(lambda c, w, kw: COLLECTED), RecordingAgent(), _ledger(
        tmp_path)
    assert _gate(_deps(engine, lint, ledger, agent), ws) == []
    passed = _kind(ledger, "build_selector_collect_passed")
    assert len(passed) == 1 and passed[0]["exit_code"] == 0 and passed[0]["round"] == 0
    expected = list(resolve_declared_program(ws, *declared_command_tokens(CMD),
                                             "--collect-only").argv)
    assert lint.calls[0][0] == expected
    assert expected[0] == str(ws / ".venv" / "bin" / "pytest")
    assert "timeout_sec" in lint.calls[0][2]
    assert agent.calls == []


@pytest.mark.slow
def test_empty_collection_repaired(tmp_path, env, ws, engine):
    """build-gate-pinned-selector-collect: an empty collection feeds the implementer repair
    loop with the evidence; a collecting re-run ends the loop."""
    _on(env)
    _record(tmp_path)
    lint, agent, ledger = FakeRunLint([EMPTY, COLLECTED]), RecordingAgent(), _ledger(tmp_path)
    logs = _gate(_deps(engine, lint, ledger, agent), ws)
    assert logs[-1] == "selector collect gate repaired at iteration 1 (p1)"
    assert len(agent.calls) == 1
    assert CMD in agent.prompts[0] and SAMPLES["empty"]["output"] in agent.prompts[0]
    assert _kind(ledger, "build_selector_collect_repair_iteration") == [{"iteration": 1}]
    assert [d["round"] for d in _kind(ledger, "build_selector_collect_empty")] == [0]
    assert [d["round"] for d in _kind(ledger, "build_selector_collect_passed")] == [1]


@pytest.mark.slow
def test_exhaustion_raises_typed_with_evidence(tmp_path, env, ws, engine):
    """build-gate-pinned-selector-collect: a selector that never collects exhausts the
    bounded budget and raises SelectorCollectExhausted carrying the final evidence."""
    _on(env)
    _record(tmp_path)
    lint, agent, ledger = FakeRunLint(lambda c, w, kw: EMPTY), RecordingAgent(), _ledger(
        tmp_path)
    with pytest.raises(G.SelectorCollectExhausted) as ei:
        _gate(_deps(engine, lint, ledger, agent), ws)
    assert CMD in ei.value.output
    assert len(agent.calls) == _LINT_REPAIR_MAX
    assert len(lint.calls) == _LINT_REPAIR_MAX + 1
    exhausted = _kind(ledger, "build_selector_collect_exhausted")
    assert len(exhausted) == 1 and exhausted[0]["output"] == ei.value.output


@pytest.mark.slow
def test_non_pytest_command_skipped(tmp_path, env, ws, engine):
    """build-gate-pinned-selector-collect: a non-pytest recorded command is a typed
    not_pytest skip, never run."""
    _on(env)
    _record(tmp_path, commands=("greet Ada",))
    lint, ledger = FakeRunLint(), _ledger(tmp_path)
    assert _gate(_deps(engine, lint, ledger), ws) == []
    assert [d["reason"] for d in _skips(ledger)] == ["not_pytest"]
    assert lint.calls == []


@pytest.mark.slow
def test_tool_absent_unresolved_skipped(tmp_path, env, ws, engine):
    """build-gate-pinned-selector-collect: pytest absent from the workspace is a typed
    unresolved skip naming the searched locations, not a failure (E14: never host PATH)."""
    _on(env)
    _record(tmp_path)
    (ws / ".venv" / "bin" / "pytest").unlink()
    lint, ledger = FakeRunLint(), _ledger(tmp_path)
    assert _gate(_deps(engine, lint, ledger), ws) == []
    skips = _skips(ledger)
    assert [d["reason"] for d in skips] == ["unresolved"] and skips[0]["searched"]
    assert lint.calls == []


@pytest.mark.slow
def test_timeout_skipped(tmp_path, env, ws, engine):
    """build-gate-pinned-selector-collect: a hung collect is a typed timeout skip."""
    _on(env)
    _record(tmp_path)

    def _hang(cmd, cwd, kw):
        raise subprocess.TimeoutExpired(cmd, kw["timeout_sec"])

    lint, ledger = FakeRunLint(_hang), _ledger(tmp_path)
    assert _gate(_deps(engine, lint, ledger), ws) == []
    assert [d["reason"] for d in _skips(ledger)] == ["timeout"]


@pytest.mark.slow
def test_other_exit_skipped(tmp_path, env, ws, engine):
    """build-gate-pinned-selector-collect: a collection error (exit 2) is a typed
    collect_exit_nonzero skip, never a repair."""
    _on(env)
    _record(tmp_path)
    lint, agent, ledger = FakeRunLint([(2, "ERROR collecting")]), RecordingAgent(), _ledger(
        tmp_path)
    assert _gate(_deps(engine, lint, ledger, agent), ws) == []
    skips = _skips(ledger)
    assert [d["reason"] for d in skips] == ["collect_exit_nonzero"]
    assert skips[0]["exit_code"] == 2
    assert agent.calls == []


@pytest.mark.slow
def test_only_this_nodes_commands_run(tmp_path, env, ws, engine):
    """build-gate-pinned-selector-collect: scope is this node's use cases only."""
    _on(env)
    with Session(engine) as s:
        set_issue_advances(s, program_id="PG", issue_id="N2", advances=["uc-b"],
                           now=lambda: 0.0)
    _record(tmp_path, "uc-a", ("pytest -q -k aaa",))
    _record(tmp_path, "uc-b", ("pytest -q -k bbb",))
    lint, ledger = FakeRunLint(lambda c, w, kw: COLLECTED), _ledger(tmp_path)
    assert _gate(_deps(engine, lint, ledger), ws) == []
    assert len(lint.calls) == 1
    assert "aaa" in lint.calls[0][0]
    assert not [c for c in lint.calls if "bbb" in c[0]]


@pytest.mark.slow
def test_wave_execute_blocks_on_exhaustion(tmp_path, env, ws, engine):
    """build-gate-pinned-selector-collect: exhaustion fails the PLAN via the Blocked
    disposition -- Implementing->Blocked, in failed_plans, never committed, and the comment
    carries the final collect evidence."""
    transitions: list = []
    comments: list = []
    env.setattr(G, "_pl_transition",
                lambda deps, pid, iid, frm, to: transitions.append((iid, frm, to)))
    env.setattr(G, "_lint_gate", lambda *a, **k: [])

    def _exhaust(*a, **k):
        raise G.SelectorCollectExhausted("p1", "FINAL COLLECT EVIDENCE")

    env.setattr(G, "_selector_collect_gate", _exhaust)
    deps = _deps(engine, FakeRunLint(), _ledger(tmp_path),
                 plane=SimpleNamespace(
                     create_comment=lambda pid, iid, html: comments.append((iid, html))),
                 provision=lambda **kw: _wsobj(ws),
                 import_smoke=lambda *a, **k: None)
    state = {
        "user_id": "u1", "run_id": "r1", "repo_url": "https://x/y",
        "waves": [["p1"]], "wave_index": 0, "failed_plans": [],
        "plane_refs": {"p1": {"project_id": "P", "issue_id": "I"}},
        "plan_contracts": {"p1": _plan().model_dump()},
        "log": [],
    }
    delta = _wave_execute(deps, state)
    assert delta["failed_plans"] == ["p1"]
    assert "p1" not in delta["commit_shas"]
    assert ("I", "Implementing", "Blocked") in transitions
    assert comments and "FINAL COLLECT EVIDENCE" in comments[0][1]


@pytest.mark.parametrize("raw", [None, "", "  ", "true", "1", "on"])
def test_knob_default_on(monkeypatch, raw):
    """build-gate-pinned-selector-collect: BUILD_GATE_SELECTOR_COLLECT is default-on; unset,
    blank or an explicit on word reads on."""
    if raw is None:
        monkeypatch.delenv("BUILD_GATE_SELECTOR_COLLECT", raising=False)
    else:
        monkeypatch.setenv("BUILD_GATE_SELECTOR_COLLECT", raw)
    assert Config().build_gate_selector_collect is True


@pytest.mark.parametrize("raw", ["0", "false", "no", "off", " OFF ", "False"])
def test_knob_explicit_off(monkeypatch, raw):
    """build-gate-pinned-selector-collect: an explicit falsy word turns the knob off."""
    monkeypatch.setenv("BUILD_GATE_SELECTOR_COLLECT", raw)
    assert Config().build_gate_selector_collect is False


@pytest.mark.slow
def test_default_on_runs_collect_when_unset(tmp_path, env, ws, engine):
    """build-gate-pinned-selector-collect: with the switch UNSET the gate runs the scoped
    pytest command collect-only and records one typed passed event."""
    _record(tmp_path)
    lint, agent, ledger = FakeRunLint(lambda c, w, kw: COLLECTED), RecordingAgent(), _ledger(
        tmp_path)
    assert _gate(_deps(engine, lint, ledger, agent), ws) == []
    assert len(lint.calls) == 1 and "--collect-only" in lint.calls[0][0]
    assert len(_kind(ledger, "build_selector_collect_passed")) == 1
    assert agent.calls == []
