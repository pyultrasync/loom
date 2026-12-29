"""wire-ff-guard-into-planning — the planning entrypoint runs the fast-forward-or-
refuse checkout guard FIRST, stops with a typed event on refusal / non-repo, and
stamps the resolved HEAD as the planned-against commit. SIMULATION scenario 5."""

from __future__ import annotations

import pytest

import loom.plan.__main__ as plan_main
from loom.config import Config, reset_config
from loom.core.events import (
    EventLedger,
    event_checkout_sync_refused_diverged,
    event_planning_checkout_not_a_repo,
    event_planning_planned_against_commit,
)
from loom.plan.__main__ import main
from loom.plan.contracts import ProgramBrief
from loom.plan.persist import approved_plan_path, read_approved_plan
from loom.storage import init_db, make_engine
from loom.workspace.git import run_git
from tests.test_plan_cli import _approved_json, _plan_json, _transport
from tests.test_plan_persist import _client, _handler

pytestmark = pytest.mark.unit

_IDENT = ["-c", "user.name=loom-test", "-c", "user.email=t@loom.test",
          "-c", "commit.gpgsign=false"]


def _clone(origin, dest):
    run_git(["clone", str(origin), str(dest)])
    return dest


def _brief_file(tmp_path, checkout):
    p = tmp_path / "brief.json"
    p.write_text(
        ProgramBrief(
            goal="Ship the widget",
            config_answers={"program": "widget-program", "checkout": str(checkout)},
        ).model_dump_json()
    )
    return p


def _mk_engine(tmp_path):
    e = make_engine(f"sqlite:///{tmp_path}/cli.db")
    init_db(e)
    return e


@pytest.fixture
def knob(tmp_path, monkeypatch):
    monkeypatch.setenv("PLANNING_CHECKOUT_FF_GUARD", "true")
    monkeypatch.setenv(
        "GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "checkpoints.sqlite"))
    reset_config()
    yield
    reset_config()


@pytest.mark.usefixtures("plane_board")
def test_non_repo_checkout_stops_with_typed_event(knob, origin, tmp_path):
    """(a) A checkout path that is NOT a git repository emits the distinct not-a-repo
    event and stops planning (exit 1, nothing persisted). SIMULATION scenario 5."""
    not_repo = tmp_path / "plain"
    not_repo.mkdir()
    ledger = EventLedger(tmp_path / "events.jsonl")
    captured = []
    code = main(
        ["run", "--brief", str(_brief_file(tmp_path, not_repo))],
        transport=_transport(_plan_json(), _approved_json()),
        plane_client=_client(_handler(), captured),
        engine=_mk_engine(tmp_path),
        ledger=ledger,
    )
    assert code == 1
    assert captured == []
    assert event_planning_checkout_not_a_repo in [r["kind"] for r in ledger.read()]


@pytest.mark.usefixtures("plane_board")
@pytest.mark.slow
def test_diverged_checkout_refuses(knob, origin, tmp_path):
    """(a) A checkout with a local-only commit is not fast-forward: the guard's typed
    refusal event lands and planning stops (exit 1, nothing persisted). Scenario 5."""
    clone = _clone(origin, tmp_path / "clone")
    (clone / "local.txt").write_text("x\n")
    run_git(["-C", str(clone), "add", "local.txt"])
    run_git(["-C", str(clone), *_IDENT, "commit", "-m", "local only"])
    ledger = EventLedger(tmp_path / "events.jsonl")
    captured = []
    code = main(
        ["run", "--brief", str(_brief_file(tmp_path, clone))],
        transport=_transport(_plan_json(), _approved_json()),
        plane_client=_client(_handler(), captured),
        engine=_mk_engine(tmp_path),
        ledger=ledger,
    )
    assert code == 1
    assert captured == []
    assert event_checkout_sync_refused_diverged in [r["kind"] for r in ledger.read()]


@pytest.mark.usefixtures("plane_board")
@pytest.mark.slow
def test_fast_forward_records_planned_against_commit(knob, origin, tmp_path):
    """(b) A fast-forwardable checkout syncs: the resolved HEAD is recorded as the
    planned-against commit in a planning event AND on the persisted approved plan.
    SIMULATION scenario 5."""
    clone = _clone(origin, tmp_path / "clone")  # at old HEAD
    other = _clone(origin, tmp_path / "other")
    (other / "ahead.txt").write_text("y\n")
    run_git(["-C", str(other), "add", "ahead.txt"])
    run_git(["-C", str(other), *_IDENT, "commit", "-m", "advance"])
    run_git(["-C", str(other), "push", "origin", "main"])
    ledger = EventLedger(tmp_path / "events.jsonl")
    captured = []
    code = main(
        ["run", "--brief", str(_brief_file(tmp_path, clone))],
        transport=_transport(_plan_json(), _approved_json()),
        plane_client=_client(_handler(), captured),
        engine=_mk_engine(tmp_path),
        ledger=ledger,
    )
    assert code == 0
    head = run_git(["-C", str(clone), "rev-parse", "HEAD"]).stdout.strip()
    events = [r for r in ledger.read()
              if r["kind"] == event_planning_planned_against_commit]
    assert events and events[0]["detail"]["sha"] == head
    plan = read_approved_plan(approved_plan_path("widget-program"))
    assert plan.planned_against_commit == head


@pytest.fixture
def unset_knob(tmp_path, monkeypatch):
    monkeypatch.delenv("PLANNING_CHECKOUT_FF_GUARD", raising=False)
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "checkpoints.sqlite"))
    reset_config()
    yield monkeypatch
    reset_config()


def test_reader_defaults_on(monkeypatch):
    """default-on: unset/blank resolves on; explicit off words resolve off. SIMULATION scenario 5."""
    monkeypatch.delenv("PLANNING_CHECKOUT_FF_GUARD", raising=False)
    assert Config().planning_checkout_ff_guard is True
    for v in ("", "  ", "true", "1", "yes", "on"):
        monkeypatch.setenv("PLANNING_CHECKOUT_FF_GUARD", v)
        assert Config().planning_checkout_ff_guard is True, v
    for v in ("false", "0", "no", "off", "OFF", " False "):
        monkeypatch.setenv("PLANNING_CHECKOUT_FF_GUARD", v)
        assert Config().planning_checkout_ff_guard is False, v


@pytest.mark.usefixtures("plane_board")
def test_unset_knob_runs_guard(unset_knob, tmp_path):
    """default-on: with the knob unset the guard runs, so a non-repo checkout emits the
    not-a-repo event and stops planning (exit 1, nothing persisted). SIMULATION scenario 5."""
    not_repo = tmp_path / "plain"
    not_repo.mkdir()
    ledger = EventLedger(tmp_path / "events.jsonl")
    captured = []
    code = main(
        ["run", "--brief", str(_brief_file(tmp_path, not_repo))],
        transport=_transport(_plan_json(), _approved_json()),
        plane_client=_client(_handler(), captured),
        engine=_mk_engine(tmp_path),
        ledger=ledger,
    )
    assert code == 1
    assert captured == []
    assert event_planning_checkout_not_a_repo in [r["kind"] for r in ledger.read()]


@pytest.mark.usefixtures("plane_board")
def test_knob_off_regression_lock_guard_never_runs(unset_knob, tmp_path):
    """Off regression-lock: PLANNING_CHECKOUT_FF_GUARD=false keeps today's unguarded path,
    so the guard is never called and no guard event is written. SIMULATION scenario 5."""
    unset_knob.setenv("PLANNING_CHECKOUT_FF_GUARD", "false")
    reset_config()
    calls = []
    unset_knob.setattr(plan_main, "sync_checkout_ff", lambda *a, **k: calls.append(a))
    not_repo = tmp_path / "plain"
    not_repo.mkdir()
    ledger = EventLedger(tmp_path / "events.jsonl")
    code = main(
        ["run", "--brief", str(_brief_file(tmp_path, not_repo)), "--dry-run"],
        transport=_transport(_plan_json(), _approved_json()),
        engine=_mk_engine(tmp_path),
        ledger=ledger,
    )
    assert code == 0
    assert calls == []
    kinds = [r["kind"] for r in ledger.read()]
    assert event_planning_checkout_not_a_repo not in kinds
    assert event_planning_planned_against_commit not in kinds
