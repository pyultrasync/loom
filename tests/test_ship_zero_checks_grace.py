"""Ship waits for check runs to register (SHIP_ZERO_CHECKS_GRACE, default-on).

SIMULATION coverage: E13/E14 (resource/environment classes — a bounded wait, never an
unbounded loop; an unrecognized reply fails loud), S1 step 12 (ship dialogue). With the
knob on, ZERO check runs on the head sha opens a bounded grace window polled at poll_sec:
a check appearing falls into today's pending/green/red handling (typed checks_appeared),
an expired window ships as no-CI (typed expired). Unset or blank = on; an explicit off word is locked byte-identical:
zero checks is an immediate vacuous pass.

Hermetic: FakeGitHub transport, FakeClock / recording sleep seams, the graph_gates harness.
"""

from __future__ import annotations

import pytest

from loom import switch_registry
from loom.bool_settings import unrecognized_bool_settings
from loom.config import config, reset_config
from loom.core import ship
from loom.core.events import (
    event_ship_zero_checks_grace_checks_appeared,
    event_ship_zero_checks_grace_expired,
)
from loom.core.graph_main import main
from tests.conftest import FakeClock
from tests.fakes.github import FakeGitHub
from tests.test_graph_gates import (
    FakeAgent,
    _auto,
    _make_deps,
    _plan,
    _roadmap_json,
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

REPO, SHA = "acme/demo", "abc123"
CHECKS_PATH = f"/repos/{REPO}/commits/{SHA}/check-runs"


@pytest.fixture(autouse=True)
def grace_env(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "ckpt.sqlite"))
    for name in ("SHIP_ZERO_CHECKS_GRACE", "SHIP_ZERO_CHECKS_GRACE_SEC",
                 "CI_POLL_DEADLINE_SEC", "SHIP_RED_CHECK_LOG_TAIL",
                 "SHIP_APPROVAL", "SHIP_RETRY_REUSE_PR",
                 "SHIP_ADOPT_OPEN_PR"):
        monkeypatch.delenv(name, raising=False)
    reset_config()
    yield monkeypatch
    reset_config()


def _knob_on(env, grace_sec: int | None = None) -> None:
    env.setenv("SHIP_ZERO_CHECKS_GRACE", "true")
    if grace_sec is not None:
        env.setenv("SHIP_ZERO_CHECKS_GRACE_SEC", str(grace_sec))
    reset_config()


class _Recorder:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []

    def __call__(self, kind: str, detail: dict) -> None:
        self.events.append((kind, detail))

    def of(self, kind: str) -> list[dict]:
        return [d for k, d in self.events if k == kind]


def _check_gets(gh: FakeGitHub) -> list[int]:
    return [i for i, (m, p) in enumerate(gh.requests) if m == "GET" and "/check-runs" in p]


def _scripted_sleep(gh: FakeGitHub, clock: FakeClock, *steps):
    """Sleep seam: advances the clock and applies the next scripted check state."""
    sleeps: list[float] = []

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock.sleep(seconds)
        if len(sleeps) <= len(steps):
            gh.set_checks(SHA, steps[len(sleeps) - 1])

    return sleep, sleeps


def test_knob_default_on(grace_env):
    """E14/S1-12: SHIP_ZERO_CHECKS_GRACE unset or blank reads on; only an explicit off word reads off."""
    grace_env.delenv("SHIP_ZERO_CHECKS_GRACE", raising=False)
    reset_config()
    assert config().ship_zero_checks_grace is True
    assert config().ship_zero_checks_grace_sec == 120
    grace_env.setenv("SHIP_ZERO_CHECKS_GRACE", "")
    reset_config()
    assert config().ship_zero_checks_grace is True
    for word in ("false", "0", "no", "off", " OFF "):
        grace_env.setenv("SHIP_ZERO_CHECKS_GRACE", word)
        reset_config()
        assert config().ship_zero_checks_grace is False
    assert unrecognized_bool_settings({"SHIP_ZERO_CHECKS_GRACE": "off"}) == []
    assert "SHIP_ZERO_CHECKS_GRACE" not in switch_registry.SWITCH_REGISTRY


def test_knob_off_zero_checks_is_immediate_pass_inert(grace_env):
    """E14/S1-12 inertness regression-lock: knob off, zero checks -> one check-runs
    read, no sleep, no event (byte-identical vacuous pass)."""
    grace_env.setenv("SHIP_ZERO_CHECKS_GRACE", "false")
    reset_config()
    gh, clock, emit = FakeGitHub(), FakeClock(), _Recorder()
    sleeps: list[float] = []
    ticks: list[float] = []

    def monotonic() -> float:
        ticks.append(clock.t)
        return clock.monotonic()

    ship.wait_ci_green(REPO, SHA, "tok", sleep=sleeps.append, monotonic=monotonic,
                       transport=gh.transport, emit=emit)
    assert gh.requests == [("GET", CHECKS_PATH)]
    assert sleeps == []
    assert len(ticks) == 1
    assert emit.events == []


def test_knob_on_late_check_waits_for_green(grace_env):
    """E14/S1-12: zero checks, then a queued check, then green -> waits, reports one
    checks_appeared, and the merge follows the last check-runs read."""
    _knob_on(grace_env)
    gh, clock, emit = FakeGitHub(), FakeClock(), _Recorder()
    sleep, _sleeps = _scripted_sleep(gh, clock, ("queued", None), ("completed", "success"))
    ship.wait_ci_green(REPO, SHA, "tok", sleep=sleep, monotonic=clock.monotonic,
                       transport=gh.transport, emit=emit)
    gets = _check_gets(gh)
    assert len(gets) == 3
    (appeared,) = emit.of(event_ship_zero_checks_grace_checks_appeared)
    assert appeared == {"sha": SHA, "empty_polls": 1, "reason": "check_runs_registered"}
    assert emit.of(event_ship_zero_checks_grace_expired) == []
    ship.merge_pr(REPO, 101, "tok", transport=gh.transport)
    assert gh.merged == [101]
    assert gh.requests.index(("PUT", f"/repos/{REPO}/pulls/101/merge")) > gets[-1]


def test_knob_unset_never_any_checks_ships_after_bound(grace_env):
    """E13/E14/S1-12: SHIP_ZERO_CHECKS_GRACE unset applies the grace window."""
    grace_env.delenv("SHIP_ZERO_CHECKS_GRACE", raising=False)
    grace_env.setenv("SHIP_ZERO_CHECKS_GRACE_SEC", "60")
    reset_config()
    gh, clock, emit = FakeGitHub(), FakeClock(), _Recorder()
    ship.wait_ci_green(REPO, SHA, "tok", poll_sec=30, sleep=clock.sleep,
                       monotonic=clock.monotonic, transport=gh.transport, emit=emit)
    assert clock.t >= 60
    (expired,) = emit.of(event_ship_zero_checks_grace_expired)
    assert expired["reason"] == "no_check_runs_registered"
    assert expired["grace_sec"] == 60
    assert expired["sha"] == SHA
    assert emit.of(event_ship_zero_checks_grace_checks_appeared) == []


def test_knob_on_never_any_checks_ships_after_bound(grace_env):
    """E13/E14/S1-12: no check ever registers -> the window expires at its bound and
    ships as no-CI with exactly one expired event."""
    _knob_on(grace_env, grace_sec=60)
    gh, clock, emit = FakeGitHub(), FakeClock(), _Recorder()
    ship.wait_ci_green(REPO, SHA, "tok", poll_sec=30, sleep=clock.sleep,
                       monotonic=clock.monotonic, transport=gh.transport, emit=emit)
    assert clock.t >= 60
    (expired,) = emit.of(event_ship_zero_checks_grace_expired)
    assert expired["reason"] == "no_check_runs_registered"
    assert expired["grace_sec"] == 60
    assert expired["sha"] == SHA
    assert emit.of(event_ship_zero_checks_grace_checks_appeared) == []


def test_knob_on_late_red_check_raises_blocked_and_reports_appeared(grace_env):
    """E14/S1-12: a late check that concludes failure raises CIBlocked as today and
    still reports the one checks_appeared outcome."""
    _knob_on(grace_env)
    gh, clock, emit = FakeGitHub(), FakeClock(), _Recorder()
    sleep, _sleeps = _scripted_sleep(gh, clock, ("completed", "failure"))
    with pytest.raises(ship.CIBlocked):
        ship.wait_ci_green(REPO, SHA, "tok", sleep=sleep, monotonic=clock.monotonic,
                           transport=gh.transport, emit=emit)
    assert len(emit.of(event_ship_zero_checks_grace_checks_appeared)) == 1
    assert emit.of(event_ship_zero_checks_grace_expired) == []


def test_knob_on_unparseable_body_fails_loud(grace_env):
    """E14/S1-12: a check-runs body without a check_runs list is never read as zero
    checks — it raises before any wait."""
    _knob_on(grace_env)
    gh, clock, emit = FakeGitHub(), FakeClock(), _Recorder()
    gh.check_runs_body[SHA] = {"total_count": 0}
    sleeps: list[float] = []
    with pytest.raises(ship.UnrecognizedCIConclusion):
        ship.wait_ci_green(REPO, SHA, "tok", sleep=sleeps.append,
                           monotonic=clock.monotonic, transport=gh.transport, emit=emit)
    assert sleeps == []
    assert emit.events == []


def _drive_graph(tmp_path, env, *, knob: bool):
    _auto(env)
    if knob:
        env.delenv("SHIP_ZERO_CHECKS_GRACE", raising=False)
    else:
        env.setenv("SHIP_ZERO_CHECKS_GRACE", "false")
    reset_config()
    agent = FakeAgent([_roadmap_json(_plan("p1", ["a.py"]))])
    deps, _plane, gh, engine = _make_deps(tmp_path, agent)
    inner_sleep = deps.sleep

    def sleep(seconds: float) -> None:
        last = next(p for m, p in reversed(gh.requests) if "/check-runs" in p)
        gh.set_checks(last.split("/commits/")[1].split("/")[0], ("completed", "success"))
        inner_sleep(seconds)

    deps.sleep = sleep
    _seed_run(engine)
    assert main(["--run", "r1"], deps=deps) == 0
    return deps, gh


def _grace_rows(deps) -> list[dict]:
    kinds = (event_ship_zero_checks_grace_checks_appeared, event_ship_zero_checks_grace_expired)
    return [r for r in deps.ledger.read() if r["kind"] in kinds]


def test_graph_ship_knob_on_late_check_merges_once(tmp_path, grace_env):
    """E14/S1-12: through the graph ship step, a check registering after the first
    empty poll is waited for, the PR merges once, and one checks_appeared row lands."""
    deps, gh = _drive_graph(tmp_path, grace_env, knob=True)
    assert len(gh.merged) == 1
    rows = _grace_rows(deps)
    assert [r["kind"] for r in rows] == [event_ship_zero_checks_grace_checks_appeared]
    assert rows[0]["plan_slug"] == "p1"


def test_graph_ship_knob_off_single_check_poll(tmp_path, grace_env):
    """E14/S1-12 inertness regression-lock: knob off, one check-runs read precedes the
    merge PUT and no grace event row is written."""
    deps, gh = _drive_graph(tmp_path, grace_env, knob=False)
    merge_at = next(i for i, (m, p) in enumerate(gh.requests)
                    if m == "PUT" and p.endswith("/merge"))
    assert len([i for i in _check_gets(gh) if i < merge_at]) == 1
    assert len(gh.merged) == 1
    assert _grace_rows(deps) == []
