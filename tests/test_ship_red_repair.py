"""Same-branch repair of a red check at ship.

SIMULATION coverage: S1 step 12 (push + PR + merge, GitHub ship dialogue) — the
red-check branch: a red check feeds its evidence to the implementer,
the repaired head re-runs the prepush gate, is pushed to the SAME branch (the
already-open PR picks it up) and CI is waited on again; exhaustion keeps today's
work failure with the last round's evidence.

Hermetic: THE fake (tests.fakes.github.FakeGitHub via _make_deps) only.
"""

from __future__ import annotations

import dataclasses
import stat

import pytest

from loom.config import config, reset_config
from loom.core import graph, ship, ship_repair
from loom.core.events import (
    event_ship_red_repair_exhausted,
    event_ship_red_repair_pushed,
    event_ship_red_repair_round,
)
from loom.core.graph_main import main
from loom.workspace.isolation import Workspace
from tests.test_graph_gates import (
    FakeAgent,
    _auto,
    _graph_values,
    _make_deps,
    _plan,
    _roadmap_json,
    _seed_run,
)
from tests.test_ship_red_check_log_tail import JOB, MSG, RAW

pytestmark = [pytest.mark.unit, pytest.mark.slow]


@pytest.fixture(autouse=True)
def _pin_unchanged_workspace_decision_off(monkeypatch):
    """Pin UNCHANGED_WORKSPACE_DECISION off (it defaults on): these tests drive fake
    implementers that leave the workspace unchanged and assert the switch-off path."""
    from loom.config import reset_config
    monkeypatch.setenv("UNCHANGED_WORKSPACE_DECISION", "false")
    reset_config()


@pytest.fixture(autouse=True)
def _pin_check_commands_withheld_env_off(monkeypatch):
    """Pin CHECK_COMMANDS_WITHHELD_ENV off (it defaults on): these tests assert the host-env
    run_lint / import-smoke call shape and event counts of the switch-off path."""
    from loom.config import reset_config
    monkeypatch.setenv("CHECK_COMMANDS_WITHHELD_ENV", "false")
    # Red-repair scope: pin the default-on repair-head guard off for tests that
    # call the repair round directly without the `env` fixture.
    monkeypatch.setenv("REPAIR_HEAD_GUARD", "false")
    reset_config()

_RR_PROMPT = "CI checks went red"


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "ckpt.sqlite"))
    for name in ("SHIP_APPROVAL", "CI_POLL_DEADLINE_SEC", "SHIP_RED_REPAIR_MAX_ROUNDS"):
        monkeypatch.delenv(name, raising=False)
    for name in ("SHIP_RED_CHECK_LOG_TAIL", "SHIP_CI_WAIT_PUSHED_HEAD",
                 "TERMINAL_STATUS_FROM_OUTCOME"):
        monkeypatch.setenv(name, "false")
    # Red-repair scope: pin the default-on repair-head guard off.
    monkeypatch.setenv("REPAIR_HEAD_GUARD", "false")
    reset_config()
    yield monkeypatch
    reset_config()


def _rr_set(env, **values: str) -> None:
    for name, value in values.items():
        env.setenv(name, value)
    reset_config()


def _rr_ship(tmp_path, env, red, green=()):
    _auto(env)
    agent = FakeAgent([_roadmap_json(_plan("p1", ["a.py"]))])
    pushes: list[str] = []
    deps, plane, gh, engine = _make_deps(
        tmp_path, agent, push=lambda lease, url, token, **kw: pushes.append(lease["branch"]))
    for s in red:
        gh.set_checks(s, ("completed", "failure"))
    for s in green:
        gh.set_checks(s, ("completed", "success"))
    _seed_run(engine)
    assert main(["--run", "r1"], deps=deps) == 0
    return deps, plane, gh, agent, pushes


def _rr_events(deps, kind: str) -> list[dict]:
    return [r for r in deps.ledger.read() if r.get("kind") == kind]


def _rr_repair_prompts(agent) -> list[str]:
    return [p for p in agent.prompts if _RR_PROMPT in p]


# ── round limit ───────────────────────────────────────────────────────


def test_max_rounds_default_and_env_override(env):
    """S1 step 12: max rounds is 1 by default; env overrides."""
    assert config().ship_red_repair_max_rounds == 1
    _rr_set(env, SHIP_RED_REPAIR_MAX_ROUNDS="3")
    assert config().ship_red_repair_max_rounds == 3


# ── graph-level ship paths ────────────────────────────────────────────


def test_red_then_repair_then_green_ships_once(tmp_path, env):
    """S1 step 12: red -> one repair round -> same-branch push -> green -> one merge
    of the ONE already-open PR; the repaired sha is what shipped."""
    deps, _plane, gh, agent, pushes = _rr_ship(
        tmp_path, env, red=["sha-p1-3"], green=["sha-p1-4"])
    assert len(gh.opened) == 1
    assert gh.merged == [101]
    assert pushes == ["loom/p1", "loom/p1"]
    prompts = _rr_repair_prompts(agent)
    assert len(prompts) == 1
    assert MSG in prompts[0]
    rounds = _rr_events(deps, event_ship_red_repair_round)
    assert [(r["detail"]["round"], r["detail"]["sha"]) for r in rounds] == [(1, "sha-p1-3")]
    pushed = _rr_events(deps, event_ship_red_repair_pushed)
    assert [p["detail"] for p in pushed] == [{"round": 1, "sha": "sha-p1-4"}]
    assert _rr_events(deps, event_ship_red_repair_exhausted) == []
    assert _rr_events(deps, "work_failure") == []
    values = _graph_values(deps)
    assert values["shipped"] == ["p1"]
    assert values["commit_shas"]["p1"] == "sha-p1-4"


def test_red_every_round_exhausts_with_last_evidence(tmp_path, env):
    """S1 step 12: red every round -> exactly max_rounds repairs, then today's work
    failure carrying the LAST round's message and log tail; nothing merged."""
    _rr_set(env, SHIP_RED_REPAIR_MAX_ROUNDS="2", SHIP_RED_CHECK_LOG_TAIL="true")
    deps, _plane, gh, _agent, pushes = _rr_ship(
        tmp_path, env, red=["sha-p1-3", "sha-p1-4", "sha-p1-5"])
    assert len(_rr_events(deps, event_ship_red_repair_round)) == 2
    assert len(_rr_events(deps, event_ship_red_repair_pushed)) == 2
    exhausted = _rr_events(deps, event_ship_red_repair_exhausted)
    assert len(exhausted) == 1
    detail = exhausted[0]["detail"]
    assert (detail["reason"], detail["rounds"], detail["sha"]) == (
        "rounds_spent", 2, "sha-p1-5")
    assert gh.log_reads == [str(JOB)] * 3
    failures = _rr_events(deps, "work_failure")
    assert len(failures) == 1
    assert failures[0]["detail"]["error"] == MSG
    assert failures[0]["detail"]["log_tail"] == ship.sanitize_log_tail(RAW)
    assert len(gh.opened) == 1
    assert gh.merged == []
    assert pushes == ["loom/p1"] * 3
    assert "p1" in _graph_values(deps)["failed_plans"]


# ── pure loop units ───────────────────────────────────────────────────


def _rr_recorder():
    calls: dict[str, list] = {"repair": [], "push": [], "emit": []}
    return calls


def test_loop_refused_repair_never_pushed():
    """S1 step 12: a refused repair (None sha) is never pushed; the SAME CIBlocked
    re-raises after one round + one typed exhausted event carrying the gate output."""
    blocked = ship.CIBlocked(MSG)
    calls = _rr_recorder()

    def _rr_wait(sha):
        raise blocked

    with pytest.raises(ship.CIBlocked) as info:
        ship_repair.wait_green_with_repair(
            "s0", wait=_rr_wait,
            repair=lambda b: (None, ship_repair.REFUSED_PREPUSH, "gate out"),
            push=lambda: calls["push"].append(1),
            emit=lambda kind, detail: calls["emit"].append((kind, detail)),
            max_rounds=3)
    assert info.value is blocked
    assert calls["push"] == []
    assert [k for k, _ in calls["emit"]] == [event_ship_red_repair_round,
                                             event_ship_red_repair_exhausted]
    detail = calls["emit"][1][1]
    assert detail["reason"] == "prepush_gate_red"
    assert detail["output"] == "gate out"


def test_loop_green_first_poll_no_repair():
    """S1 step 12: green on the first poll returns the sha; no repair, push or emit."""
    calls = _rr_recorder()
    out = ship_repair.wait_green_with_repair(
        "s0", wait=lambda sha: None,
        repair=lambda b: calls["repair"].append(b) or ("x", "", ""),
        push=lambda: calls["push"].append(1),
        emit=lambda kind, detail: calls["emit"].append(kind),
        max_rounds=1)
    assert out == "s0"
    assert calls == {"repair": [], "push": [], "emit": []}


def test_loop_non_blocked_error_propagates():
    """S1 step 12: only CIBlocked triggers repair; CIPollDeadline propagates untouched."""
    calls = _rr_recorder()

    def _rr_wait(sha):
        raise ship.CIPollDeadline("x")

    with pytest.raises(ship.CIPollDeadline):
        ship_repair.wait_green_with_repair(
            "s0", wait=_rr_wait,
            repair=lambda b: calls["repair"].append(b) or ("x", "", ""),
            push=lambda: calls["push"].append(1),
            emit=lambda kind, detail: calls["emit"].append(kind),
            max_rounds=1)
    assert calls == {"repair": [], "push": [], "emit": []}


# ── repair-round helper units ─────────────────────────────────────────


def _rr_round(tmp_path, blocked, *, gate_red=False, commit=True, head=None,
              prior_sha="sha-p1-0"):
    ws_path = tmp_path / "wt" / "p1"
    ws_path.mkdir(parents=True)
    if gate_red:
        (ws_path / "pyproject.toml").write_text("[tool.pytest.ini_options]\n")
        pytest_bin = ws_path / ".venv" / "bin" / "pytest"
        pytest_bin.parent.mkdir(parents=True)
        pytest_bin.write_text("#!/bin/sh\nexit 0\n")
        pytest_bin.chmod(pytest_bin.stat().st_mode | stat.S_IXUSR)
    agent = FakeAgent([])
    base, _plane, _gh, engine = _make_deps(tmp_path, agent)
    deps = dataclasses.replace(
        base, run_lint=lambda cmd, cwd: (1, "E boom"),
        commit_workspace=lambda p, m: commit,
        head_sha=head or base.head_sha)
    _seed_run(engine)
    out = graph._ship_red_repair_round(
        deps, {"run_id": "r1", "user_id": "u1"},
        Workspace(path=ws_path, branch="loom/p1", mode="worktree", lease_id="L1"),
        _plan("p1", ["a.py"]), "p1", {"project_id": "P", "issue_id": "I"}, blocked,
        prior_sha=prior_sha)
    return out, agent


def test_repair_round_prepush_red_is_refused(tmp_path):
    """S1 step 12: a repaired head whose prepush gate stays red is refused, never pushed."""
    out, agent = _rr_round(tmp_path, ship.CIBlocked(MSG), gate_red=True)
    assert out == (None, ship_repair.REFUSED_PREPUSH, "E boom")
    assert MSG in agent.prompts[0]


def test_repair_round_no_change_is_refused(tmp_path):
    """S1 step 12: a repair that commits nothing is refused (repair_no_change)."""
    out, _agent = _rr_round(tmp_path, ship.CIBlocked(MSG), commit=False,
                            head=lambda p: "sha-same", prior_sha="sha-same")
    assert out == (None, ship_repair.REFUSED_NO_CHANGE, "")


def test_repair_round_carries_log_tail_and_returns_head(tmp_path):
    """S1 step 12: the carried job-log tail reaches the implementer prompt and an
    accepted repair returns the committed head sha."""
    blocked = ship.CIBlocked(MSG)
    blocked.log_tail = "TAIL-X"
    (sha, reason, output), agent = _rr_round(tmp_path, blocked)
    assert sha is not None
    assert (reason, output) == ("", "")
    assert "TAIL-X" in agent.prompts[0]
