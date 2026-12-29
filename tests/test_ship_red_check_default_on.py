"""The two ship red-check switches ship ON by default.

SIMULATION coverage: S1 step 12 (push + PR + merge, GitHub ship dialogue) and E14
(environment/config resolution). With SHIP_RED_CHECK_LOG_TAIL and
SHIP_CI_WAIT_PUSHED_HEAD both unset, a red check at ship waits on the pushed head, runs
exactly ONE bounded same-branch repair round (max rounds stays 1) carrying the failing
job log tail, re-waits on the repaired head and then blocks with today's work failure;
one PR is opened, nothing merges. Each switch turned off by an explicit off word
restores its pre-flip behaviour.

Hermetic: THE fake (tests.fakes.github.FakeGitHub via _make_deps) only.
"""

from __future__ import annotations

import dataclasses

import pytest

from loom.config import config, reset_config
from loom.core import graph, ship
from loom.core.events import (
    event_ship_ci_wait_pushed_head_diverged,
    event_ship_red_repair_exhausted,
    event_ship_red_repair_pushed,
    event_ship_red_repair_round,
)
from loom.core.graph_main import main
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

SWITCHES = ("SHIP_RED_CHECK_LOG_TAIL", "SHIP_CI_WAIT_PUSHED_HEAD")
_ATTR = {name: name.lower() for name in SWITCHES}
_RR_PROMPT = "CI checks went red"
_TAIL_MARK = "Failing job log tail:"
RED = ("sha-p1-3", "sha-p1-4", "sha-p1-5", "sha-p1-6")


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "ckpt.sqlite"))
    for name in (*SWITCHES, "SHIP_APPROVAL", "CI_POLL_DEADLINE_SEC",
                 "SHIP_RED_REPAIR_MAX_ROUNDS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TERMINAL_STATUS_FROM_OUTCOME", "false")
    # Red-check scope: pin the default-on repair-head guard off.
    monkeypatch.setenv("REPAIR_HEAD_GUARD", "false")
    reset_config()
    yield monkeypatch
    reset_config()


def _rows(deps, kind: str) -> list[dict]:
    return [r for r in deps.ledger.read() if r.get("kind") == kind]


def _red_ship(tmp_path, env, monkeypatch, off=()):
    for name in off:
        env.setenv(name, "off")
    _auto(env)
    agent = FakeAgent([_roadmap_json(_plan("p1", ["a.py"]))])
    pushes: list[str] = []
    deps, plane, gh, engine = _make_deps(
        tmp_path, agent, push=lambda lease, url, token, **kw: pushes.append(lease["branch"]))
    for sha in RED:
        gh.set_checks(sha, ("completed", "failure"))

    waits: list[str] = []
    real_wait = deps.wait_ci_green

    def _wait(repo, sha, token, **kw):
        waits.append(sha)
        return real_wait(repo, sha, token, **kw)

    deps = dataclasses.replace(deps, wait_ci_green=_wait)

    gate_calls: list[int] = []
    real_gate = graph._prepush_gate

    def _spy(*args, **kw):
        gate_calls.append(len(_rows(deps, event_ship_red_repair_round)))
        return real_gate(*args, **kw)

    monkeypatch.setattr(graph, "_prepush_gate", _spy)
    _seed_run(engine)
    assert main(["--run", "r1"], deps=deps) == 0
    prompts = [p for p in agent.prompts if _RR_PROMPT in p]
    return deps, plane, gh, pushes, waits, prompts, gate_calls


def _work_failures(deps) -> list[dict]:
    return _rows(deps, "work_failure")


# ── reader units ──────────────────────────────────────────────────────


@pytest.mark.parametrize("name", SWITCHES)
def test_reader_unset_and_blank_read_on(env, name):
    """E14: each switch unset reads on; a blank value also reads on."""
    assert getattr(config(), _ATTR[name]) is True
    env.setenv(name, "")
    reset_config()
    assert getattr(config(), _ATTR[name]) is True


@pytest.mark.parametrize("value", ["false", "0", "no", "off", " OFF ", "False"])
@pytest.mark.parametrize("name", SWITCHES)
def test_reader_explicit_off_reads_off(env, name, value):
    """E14: an explicit off word (any case, padded) turns each switch off."""
    env.setenv(name, value)
    reset_config()
    assert getattr(config(), _ATTR[name]) is False


def test_max_rounds_default_stays_one(env):
    """S1 step 12: the flip leaves the repair bound at one round."""
    assert config().ship_red_repair_max_rounds == 1


# ── graph-level ship paths ────────────────────────────────────────────


def test_all_unset_red_check_one_bounded_repair_then_block(tmp_path, env, monkeypatch):
    """S1 step 12 / E14: both unset -> wait on the pushed head, one bounded repair
    round with the log tail, one same-branch push, one PR, then today's work failure."""
    deps, _plane, gh, pushes, waits, prompts, gate_calls = _red_ship(
        tmp_path, env, monkeypatch)
    diverged = _rows(deps, event_ship_ci_wait_pushed_head_diverged)
    assert [r["detail"] for r in diverged] == [
        {"recorded_sha": "sha-p1-3", "pushed_sha": "sha-p1-4"}]
    rounds = _rows(deps, event_ship_red_repair_round)
    assert [(r["detail"]["round"], r["detail"]["sha"]) for r in rounds] == [(1, "sha-p1-4")]
    pushed = _rows(deps, event_ship_red_repair_pushed)
    assert [p["detail"] for p in pushed] == [{"round": 1, "sha": "sha-p1-5"}]
    assert waits == ["sha-p1-4", "sha-p1-5"]
    assert len(gh.opened) == 1
    assert pushes == ["loom/p1", "loom/p1"]
    assert gh.opened[0]["head"] == "loom/p1"
    assert gh.merged == []
    assert len(prompts) == 1
    assert MSG in prompts[0]
    assert _TAIL_MARK in prompts[0]
    assert gh.log_reads == [str(JOB)] * 2
    assert gate_calls == [0, 0, 1]
    assert _rows(deps, "prepush_gate_repair_iteration") == []
    assert _rows(deps, "prepush_gate_exhausted") == []
    exhausted = _rows(deps, event_ship_red_repair_exhausted)
    assert [(e["detail"]["reason"], e["detail"]["rounds"], e["detail"]["sha"])
            for e in exhausted] == [("rounds_spent", 1, "sha-p1-5")]
    failures = _work_failures(deps)
    assert len(failures) == 1
    assert failures[0]["detail"]["error"] == MSG
    assert failures[0]["detail"]["log_tail"] == ship.sanitize_log_tail(RAW)
    values = _graph_values(deps)
    assert values["failed_plans"] == ["p1"]
    assert values["shipped"] == []


def test_log_tail_off_carries_no_tail(tmp_path, env, monkeypatch):
    """S1 step 12 / E14: SHIP_RED_CHECK_LOG_TAIL off -> no job-log read, the repair
    prompt and work failure carry no tail; the repair round still runs once."""
    deps, _plane, gh, pushes, waits, prompts, _gate_calls = _red_ship(
        tmp_path, env, monkeypatch, off=("SHIP_RED_CHECK_LOG_TAIL",))
    assert gh.log_reads == []
    assert len(prompts) == 1
    assert _TAIL_MARK not in prompts[0]
    failures = _work_failures(deps)
    assert len(failures) == 1
    assert failures[0]["detail"] == {"error": MSG, "failure_class": "work"}
    assert waits == ["sha-p1-4", "sha-p1-5"]
    assert pushes == ["loom/p1", "loom/p1"]


def test_ci_wait_pushed_head_off_waits_on_recorded_commit(tmp_path, env, monkeypatch):
    """S1 step 12 / E14: SHIP_CI_WAIT_PUSHED_HEAD off -> the first CI wait polls the
    recorded commit, no diverged row; the repair round still runs once."""
    deps, _plane, _gh, pushes, waits, prompts, _gate_calls = _red_ship(
        tmp_path, env, monkeypatch, off=("SHIP_CI_WAIT_PUSHED_HEAD",))
    assert _rows(deps, event_ship_ci_wait_pushed_head_diverged) == []
    assert waits == ["sha-p1-3", "sha-p1-4"]
    assert len(prompts) == 1
    assert pushes == ["loom/p1", "loom/p1"]
