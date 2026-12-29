"""Ship same-step retry reuses the first attempt's PR (SHIP_RETRY_REUSE_PR, dark).

SIMULATION coverage: E14 (environment class: repair → retry once → pause, never
blamed on the work), S1 step 12 (ship dialogue). With the knob on, the one
environment-class retry reuses the PR number the first attempt's open_pr
returned instead of POSTing a duplicate GitHub refuses (422 → pause). Knob off is
locked byte-identical to today.

Hermetic: the graph_gates harness (FakePlane/FakeGitHub with opt-in
duplicate-head refusal, injected push/CI-wait seams).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from loom.bool_settings import unrecognized_bool_settings
from loom.config import config, reset_config
from loom.core import ship
from loom.core.events import event_ship_retry_reuse_unavailable, event_ship_retry_reused_pr
from loom.core.graph import EnvironmentFailureError
from loom.core.graph_main import main
from loom.storage import RunStatus
from tests.test_graph_gates import (
    FakeAgent,
    _auto,
    _make_deps,
    _plan,
    _roadmap_json,
    _run_row,
    _seed_run,
)

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _pin_unchanged_workspace_decision_off(monkeypatch):
    """Pin UNCHANGED_WORKSPACE_DECISION off (it defaults on): these tests drive fake
    implementers that leave the workspace unchanged and assert the switch-off path."""
    from loom.config import reset_config
    monkeypatch.setenv("UNCHANGED_WORKSPACE_DECISION", "false")
    reset_config()


@pytest.fixture
def ship_env(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "ckpt.sqlite"))
    monkeypatch.delenv("SHIP_APPROVAL", raising=False)
    monkeypatch.delenv("CI_POLL_DEADLINE_SEC", raising=False)
    monkeypatch.delenv("SHIP_RETRY_REUSE_PR", raising=False)
    monkeypatch.setenv("SHIP_ADOPT_OPEN_PR", "false")
    reset_config()
    yield monkeypatch
    reset_config()


def _rows(deps, kind: str) -> list[dict]:
    return [r for r in deps.ledger.read() if r["kind"] == kind]


def _drive(tmp_path: Path, env, *, knob: bool, fail_wait_first: bool = False,
           fail_push_first: bool = False):
    """Drive one auto-approved plan through ship against a FakeGitHub that refuses
    a duplicate head; optionally fail the first push or first CI wait."""
    _auto(env)
    if not knob:
        env.setenv("SHIP_RETRY_REUSE_PR", "false")
    reset_config()
    agent = FakeAgent([_roadmap_json(_plan("p1", ["a.py"]))])
    deps, _plane, gh, engine = _make_deps(tmp_path, agent)
    gh.refuse_duplicate_head = True
    calls: list[str] = []
    original_wait = deps.wait_ci_green

    def _push(lease, repo_url, token, **kwargs) -> None:
        calls.append("push")
        if fail_push_first and calls.count("push") == 1:
            raise EnvironmentFailureError("git binary missing from PATH")

    def _wait(*args, **kwargs) -> None:
        calls.append("wait")
        if fail_wait_first and calls.count("wait") == 1:
            raise ship.GitHubAPIError(502, "bad gateway")
        return original_wait(*args, **kwargs)

    deps.push = _push
    deps.wait_ci_green = _wait
    _seed_run(engine)
    assert main(["--run", "r1"], deps=deps) == 0
    return deps, gh, engine, calls


def test_knob_default_on(ship_env):
    """E14: SHIP_RETRY_REUSE_PR unset or blank reads on; only an explicit off word reads off."""
    from loom import switch_registry

    assert config().ship_retry_reuse_pr is True
    for raw in ("", " "):
        ship_env.setenv("SHIP_RETRY_REUSE_PR", raw)
        reset_config()
        assert config().ship_retry_reuse_pr is True
    for raw in ("0", "false", "no", "off", " OFF "):
        ship_env.setenv("SHIP_RETRY_REUSE_PR", raw)
        reset_config()
        assert config().ship_retry_reuse_pr is False
    assert unrecognized_bool_settings({"SHIP_RETRY_REUSE_PR": "off"}) == []
    assert "SHIP_RETRY_REUSE_PR" not in switch_registry.SWITCH_REGISTRY


@pytest.mark.slow
def test_on_open_then_env_fail_retry_reuses_and_merges(tmp_path, ship_env):
    """E14: PR opened, CI wait env-fails, retry reuses PR 101 (no second create) and merges."""
    deps, gh, engine, _calls = _drive(tmp_path, ship_env, knob=True, fail_wait_first=True)
    assert len(gh.create_attempts) == 1
    assert gh.merged == [101]
    assert _run_row(engine).status == RunStatus.done
    (row,) = _rows(deps, event_ship_retry_reused_pr)
    assert row["detail"]["pr_number"] == 101
    assert row["detail"]["reason"] == "same_step_retry_after_environment_failure"
    assert "repo" in row["detail"]
    assert _rows(deps, event_ship_retry_reuse_unavailable) == []


@pytest.mark.slow
def test_on_first_attempt_success_matches_off(tmp_path, ship_env):
    """S1 step 12: a first-attempt-green ship is identical with the knob on or off."""
    off_dir, on_dir = tmp_path / "off", tmp_path / "on"
    off_dir.mkdir()
    on_dir.mkdir()
    ship_env.setenv("GRAPH_CHECKPOINT_PATH", str(off_dir / "ckpt.sqlite"))
    d_off, gh_off, e_off, c_off = _drive(off_dir, ship_env, knob=False)
    ship_env.setenv("GRAPH_CHECKPOINT_PATH", str(on_dir / "ckpt.sqlite"))
    d_on, gh_on, e_on, c_on = _drive(on_dir, ship_env, knob=True)
    assert c_off == c_on
    assert gh_off.create_attempts == gh_on.create_attempts
    assert gh_off.merged == gh_on.merged
    assert [r["kind"] for r in d_off.ledger.read()] == [r["kind"] for r in d_on.ledger.read()]
    assert _run_row(e_off).status == RunStatus.done
    assert _run_row(e_on).status == RunStatus.done


@pytest.mark.slow
def test_off_open_then_env_fail_pauses_as_today(tmp_path, ship_env):
    """E14 inertness regression-lock: knob off, the retry re-POSTs, GitHub 422s the
    duplicate head and the run pauses — no new event kinds."""
    deps, gh, engine, _calls = _drive(tmp_path, ship_env, knob=False, fail_wait_first=True)
    assert len(gh.create_attempts) == 2
    assert gh.merged == []
    assert _run_row(engine).status == RunStatus.resource_paused
    assert _rows(deps, event_ship_retry_reused_pr) == []
    assert _rows(deps, event_ship_retry_reuse_unavailable) == []


@pytest.mark.slow
def test_on_env_fail_before_pr_still_opens_once(tmp_path, ship_env):
    """E14: push env-fails before any PR exists → retry opens one as today and the
    typed unavailable event says why."""
    deps, gh, engine, _calls = _drive(tmp_path, ship_env, knob=True, fail_push_first=True)
    assert len(gh.create_attempts) == 1
    assert gh.merged == [101]
    assert _run_row(engine).status == RunStatus.done
    (row,) = _rows(deps, event_ship_retry_reuse_unavailable)
    assert row["detail"]["reason"] == "no_pr_recorded_by_first_attempt"
    assert _rows(deps, event_ship_retry_reused_pr) == []
