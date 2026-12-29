"""ship-prepush-battery-command-check (default-on, SHIP_PREPUSH_BATTERY_COMMANDS): before
push the prepush gate runs the recorded battery commands of each use case this program
node is the last pending node advancing, through the EXISTING run_lint seam; failures
feed the bounded repair loop, command writes never ship.

SIMULATION coverage: ship-prepush-battery-command-check. Hermetic: real git in tmpdirs,
a real sqlite engine, a local fake for the run_lint seam, injected clocks, no network.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
from sqlmodel import Session

import loom.core.graph as G
from loom.battery.authoring_gate import declared_command_tokens, scan_declared_programs
from loom.battery.command_runner import resolve_declared_program
from loom.config import config, reset_config
from loom.core.contracts import PlanContract
from loom.core.events import EventLedger, event_battery_declared_commands_recorded
from loom.core.graph import _LINT_REPAIR_MAX, GraphDeps, _prepush_gate, _wave_ship
from loom.gate2 import evidence as gate2_evidence
from loom.plan.edges import set_issue_advances, upsert_program_node
from loom.ship.merge_policy import TIER_AUTO_MERGE, TIER_OPERATOR_GATE, TierConfig, decide
from loom.storage import Run, RunStatus, init_db, make_engine
from loom.workspace.git import run_git
from loom.workspace.isolation import Workspace
from tests.fakes.prepush_gate import FakeRunLint, RecordingAgent

pytestmark = [pytest.mark.unit, pytest.mark.slow]


@pytest.fixture(autouse=True)
def _pin_check_commands_withheld_env_off(monkeypatch):
    """Pin CHECK_COMMANDS_WITHHELD_ENV off (it defaults on): these tests assert the host-env
    run_lint / import-smoke call shape and event counts of the switch-off path."""
    from loom.config import reset_config
    monkeypatch.setenv("CHECK_COMMANDS_WITHHELD_ENV", "false")
    reset_config()

IDENT = ["-c", "user.name=loom-test", "-c", "user.email=t@loom.test", "-c", "commit.gpgsign=false"]
SIM = "ship-prepush-battery-command-check"


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "ckpt.sqlite"))
    monkeypatch.delenv("SHIP_PREPUSH_BATTERY_COMMANDS", raising=False)
    monkeypatch.delenv("SHIP_PREPUSH_BATTERY_COMMAND_TIMEOUT_SEC", raising=False)
    reset_config()
    monkeypatch.setattr(G, "_discover_full_gate_cmds", lambda ws: [])
    yield monkeypatch
    reset_config()


def _on(env) -> None:
    """Default-on: leave SHIP_PREPUSH_BATTERY_COMMANDS unset."""
    env.delenv("SHIP_PREPUSH_BATTERY_COMMANDS", raising=False)
    reset_config()


def test_switch_default_on(env):
    """ship-prepush-battery-command-check: unset or blank reads on; only an explicit
    off word reads off; no longer an off-by-default switch."""
    from loom import switch_registry
    from loom.bool_settings import unrecognized_bool_settings
    assert config().ship_prepush_battery_commands is True
    env.setenv("SHIP_PREPUSH_BATTERY_COMMANDS", "")
    reset_config()
    assert config().ship_prepush_battery_commands is True
    for word in ("false", "0", "no", "off", " OFF "):
        env.setenv("SHIP_PREPUSH_BATTERY_COMMANDS", word)
        reset_config()
        assert config().ship_prepush_battery_commands is False, word
    assert unrecognized_bool_settings({"SHIP_PREPUSH_BATTERY_COMMANDS": "off"}) == []
    assert "SHIP_PREPUSH_BATTERY_COMMANDS" not in switch_registry.SWITCH_REGISTRY


@pytest.fixture
def ws(tmp_path) -> Path:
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


def _gate(deps, wt: Path):
    return _prepush_gate(deps, _state(), Workspace(path=wt, branch="impl/x", mode="worktree",
                                                   lease_id="L1"),
                         _plan(), "p1", {"project_id": "P", "issue_id": "I"})


def _kind(ledger: EventLedger, kind: str) -> list[dict]:
    return [e["detail"] for e in ledger.read() if e["kind"] == kind]


def test_switch_off_is_inert(tmp_path, env, ws, engine):
    """ship-prepush-battery-command-check: switch off -> run_lint called once for the
    full gate with no kwargs, no ship_prepush_battery_* event, byte-identical return."""
    env.setenv("SHIP_PREPUSH_BATTERY_COMMANDS", "false")
    reset_config()
    _record(tmp_path)
    env.setattr(G, "_discover_full_gate_cmds", lambda w: [["ruff", "check", "."]])
    lint, ledger = FakeRunLint(), _ledger(tmp_path)
    result = _gate(_deps(engine, lint, ledger), ws)
    assert lint.calls == [(["ruff", "check", "."], str(ws), {})]
    assert not [e for e in ledger.read() if e["kind"].startswith("ship_prepush_battery")]
    assert result == (True, None, "", ["prepush gate passed (p1)"])


def test_nonzero_exit_refused_with_every_round(tmp_path, env, ws, engine):
    """ship-prepush-battery-command-check: a nonzero battery command feeds the bounded
    repair loop; every round re-runs it and exhaustion refuses the push."""
    _on(env)
    _record(tmp_path)
    lint, ledger = FakeRunLint(lambda c, w, kw: (3, "boom")), _ledger(tmp_path)
    ok, sha, out, _logs = _gate(_deps(engine, lint, ledger), ws)
    assert ok is False and sha is None
    assert "exit 3" in out and "boom" in out
    ran = _kind(ledger, "ship_prepush_battery_command_ran")
    assert [r["round"] for r in ran] == list(range(_LINT_REPAIR_MAX + 1))
    assert all(r["exit_code"] == 3 for r in ran)
    kinds = [e["kind"] for e in ledger.read()]
    assert kinds.count("prepush_gate_repair_iteration") == 3
    assert kinds.count("prepush_gate_exhausted") == 1


def test_wave_ship_blocks_node_on_exhaustion(tmp_path, env, ws, engine):
    """ship-prepush-battery-command-check: through _wave_ship a still-failing battery
    command blocks the node — no push, Approved->Blocked, Blocked comment has output."""
    _on(env)
    _record(tmp_path)
    push_calls, transitions, comments = [], [], []
    env.setattr(G, "_issue_state_name", lambda deps, pid, iid: "Approved")
    env.setattr(G, "_pl_transition",
                lambda deps, pid, iid, frm, to: transitions.append((iid, frm, to)))
    env.setattr(G, "_diff_changed_files", lambda path, base, head: [])

    class _Plane:
        def create_comment(self, pid, iid, html):
            comments.append((iid, html))

    lint = FakeRunLint(lambda c, w, kw: (3, "boom"))
    deps = _deps(engine, lint, _ledger(tmp_path), plane=_Plane(),
                 push=lambda lease, url, token, **kw: push_calls.append(url),
                 ship_token=lambda u: "", integrate_local=lambda *a: None)
    state = {
        "waves": [["p1"]], "wave_index": 0, "failed_plans": [], "shipped": [],
        "plane_refs": {"p1": {"project_id": "P", "issue_id": "I"}},
        "plan_contracts": {"p1": _plan().model_dump()},
        "worktree_paths": {"p1": {"path": str(ws), "branch": "impl/p1",
                                  "mode": "worktree", "lease_id": "L1"}},
        "base_shas": {"p1": "base"}, "commit_shas": {"p1": "head"},
        "repo_url": "/local", **_state(),
    }
    result = _wave_ship(deps, state)
    assert push_calls == []
    assert result["failed_plans"] == ["p1"]
    assert ("I", "Approved", "Blocked") in transitions
    assert any("boom" in html for _, html in comments)


def test_hung_command_times_out_and_refused(tmp_path, env, ws, engine):
    """ship-prepush-battery-command-check: a hung command (TimeoutExpired through the
    seam) is recorded as a typed timeout and refused before push."""
    _on(env)
    _record(tmp_path)

    def _hang(cmd, cwd, kw):
        raise subprocess.TimeoutExpired(cmd, 60.0)

    lint, ledger = FakeRunLint(_hang), _ledger(tmp_path)
    ok, _sha, out, _logs = _gate(_deps(engine, lint, ledger), ws)
    assert ok is False and "timeout" in out
    timed = _kind(ledger, "ship_prepush_battery_command_timed_out")
    assert timed and timed[0]["timeout_sec"] == config().ship_prepush_battery_command_timeout_sec
    assert lint.calls[0][2] == {"timeout_sec": config().ship_prepush_battery_command_timeout_sec}


def test_program_name_resolved_by_battery_rule(tmp_path, env, ws, engine):
    """ship-prepush-battery-command-check: the argv run is the battery resolver's argv for
    the battery token rule, the same program name scan_declared_programs checks."""
    _on(env)
    _record(tmp_path)
    lint = FakeRunLint()
    ok, *_ = _gate(_deps(engine, lint, _ledger(tmp_path)), ws)
    assert ok is True
    expected = list(resolve_declared_program(ws, *declared_command_tokens("greet Ada")).argv)
    assert [c[0] for c in lint.battery_calls()] == [expected]
    assert scan_declared_programs("x = 1", ["greet Ada"]).missing == (
        declared_command_tokens("greet Ada")[0],)


def test_other_pending_node_skips_use_case(tmp_path, env, ws, engine):
    """ship-prepush-battery-command-check: another not-done node advancing the use case
    skips it with a typed reason; once that node is done the command runs."""
    _on(env)
    _record(tmp_path)
    with Session(engine) as s:
        set_issue_advances(s, program_id="PG", issue_id="N2", advances=["uc-greet"],
                           now=lambda: 0.0)
    lint, ledger = FakeRunLint(), _ledger(tmp_path)
    _gate(_deps(engine, lint, ledger), ws)
    skipped = _kind(ledger, "ship_prepush_battery_skipped")
    assert skipped == [{"use_case_id": "uc-greet", "reason": "advanced_by_other_pending_node",
                        "pending_nodes": ["N2"]}]
    assert lint.battery_calls() == []
    with Session(engine) as s:
        upsert_program_node(s, program_id="PG", issue_id="N2", need="", status="done",
                            pr_url="", now=lambda: 0.0)
    _gate(_deps(engine, lint, ledger), ws)
    assert len(lint.battery_calls()) == 1


def test_no_recorded_commands_skips_with_reason(tmp_path, env, ws, engine):
    """ship-prepush-battery-command-check: no recorded row -> typed skip, gate passes."""
    _on(env)
    lint, ledger = FakeRunLint(), _ledger(tmp_path)
    ok, *_ = _gate(_deps(engine, lint, ledger), ws)
    assert ok is True
    skipped = _kind(ledger, "ship_prepush_battery_skipped")
    assert len(skipped) == 1
    assert skipped[0]["use_case_id"] == "uc-greet"
    assert skipped[0]["reason"] == "no_recorded_commands_for_use_case"
    assert lint.calls == []


def test_command_writes_never_ship(tmp_path, env, ws, engine):
    """ship-prepush-battery-command-check: files a command writes or modifies are
    restored before ship; nothing is left to commit and HEAD is unchanged."""
    _on(env)
    _record(tmp_path)
    head = run_git(["-C", str(ws), "rev-parse", "HEAD"]).stdout.strip()

    def _write(cmd, cwd, kw):
        (Path(cwd) / "out.txt").write_text("junk\n")
        (Path(cwd) / "a.py").write_text("x = 2\n")
        return 0, ""

    ok, *_ = _gate(_deps(engine, FakeRunLint(_write), _ledger(tmp_path)), ws)
    assert ok is True
    assert run_git(["-C", str(ws), "status", "--porcelain"]).stdout == ""
    assert G._default_commit_workspace(str(ws), "m") is False
    assert run_git(["-C", str(ws), "rev-parse", "HEAD"]).stdout.strip() == head


def test_unrestorable_write_is_loud(tmp_path, env, ws, engine):
    """ship-prepush-battery-command-check: a command that re-modifies an already-dirty
    file cannot be restored -> typed tree_dirty event and the gate is red."""
    _on(env)
    _record(tmp_path)
    (ws / "a.py").write_text("x = 'pre-existing edit'\n")

    def _write(cmd, cwd, kw):
        (Path(cwd) / "a.py").write_text("x = 'command write'\n")
        return 0, ""

    lint, ledger = FakeRunLint(_write), _ledger(tmp_path)
    ok, *_ = _gate(_deps(engine, lint, ledger), ws)
    assert ok is False
    dirty = _kind(ledger, "ship_prepush_battery_tree_dirty")
    assert dirty and dirty[0]["paths"] == ["a.py"]
    # sticky across repair rounds: every round stays red, so the write never ships
    assert [d["round"] for d in dirty] == list(range(_LINT_REPAIR_MAX + 1))


def test_unresolved_program_is_refused(tmp_path, env, ws, engine):
    """ship-prepush-battery-command-check: a program the battery resolver cannot find is
    a typed unresolved refusal (exit 127), never a host-PATH fallback."""
    _on(env)
    _record(tmp_path)
    (ws / ".venv" / "bin" / "greet").unlink()
    lint, ledger = FakeRunLint(), _ledger(tmp_path)
    ok, _sha, out, _logs = _gate(_deps(engine, lint, ledger), ws)
    assert ok is False and "exit 127" in out
    assert _kind(ledger, "ship_prepush_battery_command_unresolved")
    assert lint.calls == []


OUTCOME_SIM = "ship-evidence-records-battery-outcome"


def _seed_bundle(ws: Path, battery_preset=None) -> None:
    gate2_evidence.write_bundle(ws, contract={"allowed_files": ["docs/x.md"]}, code=0,
                                report="", clock=lambda: "t", tool_versions={},
                                run_git=lambda w, *a: "sha")
    gate2_evidence.append_ship_facts(ws, review_notes=[], changed_files=["docs/x.md"],
                                     diff_text="")
    if battery_preset is not None:
        gate2_evidence.append_battery_outcome(ws, battery_preset)


def test_battery_pass_records_no_regression_and_tier_auto_merges(tmp_path, env, ws, engine):
    """ship-evidence-records-battery-outcome: a passing battery records regressed=False
    in the bundle and the merge tier reads it as auto_merge."""
    _on(env)
    _record(tmp_path)
    _seed_bundle(ws)
    ok, *_ = _gate(_deps(engine, FakeRunLint(), _ledger(tmp_path)), ws)
    assert ok is True
    bundle = gate2_evidence.read_bundle(ws)
    assert bundle["battery"] == {"ran": True, "regressed": False, "exit_code": 0}
    assert decide(bundle, TierConfig()).tier == TIER_AUTO_MERGE


def test_no_battery_leaves_field_null_and_routes_to_person(tmp_path, env, ws, engine):
    """ship-evidence-records-battery-outcome: no scoped battery writes nothing; the
    field stays null and the tier routes to a person; no unrecorded event."""
    _on(env)
    _seed_bundle(ws)
    ledger = _ledger(tmp_path)
    _gate(_deps(engine, FakeRunLint(), ledger), ws)
    bundle = gate2_evidence.read_bundle(ws)
    assert bundle.get("battery") is None
    assert decide(bundle, TierConfig()).tier == TIER_OPERATOR_GATE
    assert _kind(ledger, "ship_battery_outcome_unrecorded") == []


def test_battery_regression_recorded_and_routes_to_person(tmp_path, env, ws, engine):
    """ship-evidence-records-battery-outcome: a nonzero battery records regressed=True
    with its exit code and the tier routes to a person."""
    _on(env)
    _record(tmp_path)
    _seed_bundle(ws)
    ok, *_ = _gate(_deps(engine, FakeRunLint(lambda c, w, kw: (3, "boom")),
                         _ledger(tmp_path)), ws)
    assert ok is False
    bundle = gate2_evidence.read_bundle(ws)
    assert bundle["battery"]["regressed"] is True
    assert bundle["battery"]["exit_code"] == 3
    decision = decide(bundle, TierConfig())
    assert decision.tier == TIER_OPERATOR_GATE
    assert [c.passed for c in decision.rationale if c.name == "battery"] == [False]


def test_battery_timeout_never_recorded_as_no_regression(tmp_path, env, ws, engine):
    """ship-evidence-records-battery-outcome: a hung battery command (TimeoutExpired
    through the seam) is recorded as regressed, never as no regression."""
    _on(env)
    _record(tmp_path)
    _seed_bundle(ws)

    def _hang(cmd, cwd, kw):
        raise subprocess.TimeoutExpired(cmd, 60.0)

    _gate(_deps(engine, FakeRunLint(_hang), _ledger(tmp_path)), ws)
    assert gate2_evidence.read_bundle(ws)["battery"]["regressed"] is True


def test_full_gate_red_before_battery_clears_stale_outcome(tmp_path, env, ws, engine):
    """ship-evidence-records-battery-outcome: a round where the full gate goes red
    before the battery runs overwrites a stale outcome with null."""
    _on(env)
    _record(tmp_path)
    env.setattr(G, "_discover_full_gate_cmds", lambda w: [["ruff", "check", "."]])
    lint = FakeRunLint(lambda c, w, kw: (1, "lint") if not kw else (0, ""))
    _seed_bundle(ws, {"ran": True, "regressed": False, "exit_code": 0})
    ok, *_ = _gate(_deps(engine, lint, _ledger(tmp_path)), ws)
    assert ok is False
    assert gate2_evidence.read_bundle(ws)["battery"] is None


def test_missing_bundle_emits_unrecorded_event(tmp_path, env, ws, engine):
    """ship-evidence-records-battery-outcome: with no evidence bundle the outcome cannot
    be recorded -> a typed unrecorded event, never a silent skip, and no bundle is made."""
    _on(env)
    _record(tmp_path)
    ledger = _ledger(tmp_path)
    ok, *_ = _gate(_deps(engine, FakeRunLint(), ledger), ws)
    assert ok is True
    unrecorded = _kind(ledger, "ship_battery_outcome_unrecorded")
    assert {"reason": "evidence_bundle_absent", "round": 0} in unrecorded
    assert not (ws / gate2_evidence.EVIDENCE_FILENAME).exists()
