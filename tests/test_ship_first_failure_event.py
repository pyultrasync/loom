"""Typed first-attempt event on the ship stage's environment retry-once (§6.1).

SIMULATION coverage: E14 (environment class: repair → retry once → pause, never
blamed on the work), E13/E8 (resource class pauses with no failure record), S1
step 12 (ship dialogue). The first attempt's error rides a typed event emitted
BEFORE the retry; a recovered ship has zero failure records.

Hermetic: the graph_gates harness (FakePlane/FakeGitHub, injected push seam).
"""

from __future__ import annotations

import pytest

from loom.config import reset_config
from loom.core.events import event_ship_first_attempt_failed
from loom.core.graph import EnvironmentFailureError, ResourceUnavailableError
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

pytestmark = [pytest.mark.unit, pytest.mark.slow]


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
    reset_config()
    yield monkeypatch
    reset_config()


def _first_failure_rows(deps) -> list[dict]:
    return [r for r in deps.ledger.read() if r["kind"] == event_ship_first_attempt_failed]


def _ship_with_push(tmp_path, ship_env, first_exc):
    """Drive one auto-approved plan; the push seam raises ``first_exc`` on its
    first call (None = never) and succeeds after, recording how many
    first-failure events existed when each later call started."""
    _auto(ship_env)
    agent = FakeAgent([_roadmap_json(_plan("p1", ["a.py"]))])
    deps, _plane, _gh, engine = _make_deps(tmp_path, agent)
    calls: list[int] = []

    def _push(lease, repo_url, token, **kwargs) -> None:
        calls.append(len(_first_failure_rows(deps)))
        if len(calls) == 1 and first_exc is not None:
            raise first_exc

    deps.push = _push
    _seed_run(engine)
    assert main(["--run", "r1"], deps=deps) == 0
    return deps, engine, calls


def test_env_first_failure_then_retry_success_emits_one_event(tmp_path, ship_env):
    """E14: env-class first attempt fails, retry ships → exactly one typed
    first-failure event (emitted before the retry) and zero failure records."""
    deps, engine, calls = _ship_with_push(
        tmp_path, ship_env, EnvironmentFailureError("git binary missing from PATH"))
    assert calls == [0, 1]  # the event existed before the retry's push ran
    assert _run_row(engine).status == RunStatus.done
    (row,) = _first_failure_rows(deps)
    assert row["run_id"] == "r1"
    assert row["plan_slug"] == "p1"
    assert row["detail"] == {"stage": "ship", "error": "git binary missing from PATH",
                             "error_truncated": False, "failure_class": "environment"}
    assert [r for r in deps.ledger.read()
            if r["kind"] in ("work_failure", "run_failure")] == []


def test_first_attempt_success_emits_no_first_failure_event(tmp_path, ship_env):
    """S1 step 12: a ship green on its first attempt emits zero events."""
    deps, engine, calls = _ship_with_push(tmp_path, ship_env, None)
    assert calls == [0]
    assert _run_row(engine).status == RunStatus.done
    assert _first_failure_rows(deps) == []


def test_long_first_error_is_bounded_with_marker(tmp_path, ship_env):
    """E14: a long first-attempt error is tail-truncated with the explicit marker."""
    deps, _engine, _calls = _ship_with_push(
        tmp_path, ship_env, EnvironmentFailureError("x" * 5000))
    (row,) = _first_failure_rows(deps)
    assert row["detail"]["error_truncated"] is True
    assert row["detail"]["error"].startswith("[truncated: kept last 4000 of 5000 chars]\n")


def test_resource_pause_emits_no_event_and_no_failure_record(tmp_path, ship_env):
    """E8/E13: resource-class ship failure pauses — no first-failure event, no retry,
    no failure record."""
    deps, engine, calls = _ship_with_push(
        tmp_path, ship_env, ResourceUnavailableError("github-push", "token expired"))
    assert calls == [0]
    assert _run_row(engine).status == RunStatus.resource_paused
    assert _first_failure_rows(deps) == []
    assert [r for r in deps.ledger.read()
            if r["kind"] in ("work_failure", "run_failure")] == []
