"""program-scenario-regression-halt: after a
successful program issue the program's acceptance scenarios are re-run; a scenario
green at the prior red_status.jsonl checkpoint that now reports red halts the program
via the durable-halt substrate. Hermetic: FakePlane + sqlite tmp engines, real tmp
battery files, injectable seams — no model/network. SIMULATION nearest matrix row:
scenario 5 (wave/DAG composition)."""
from __future__ import annotations

import json

import pytest

from loom import config as config_mod
from loom.battery.scenario import ScenarioResult
from loom.core.events import (
    EventLedger,
    event_program_scenario_regression_cleared,
    event_program_scenario_regression_halt,
    event_program_scenario_regression_skipped,
)
from loom.plan.contracts import IssueSpec, ProgramBrief, ProgramPlan
from loom.plan.executor import LaunchOutcome, program_tick_drive
from loom.plan.persist import persist_plan
from loom.programs.regression_gate import detect_regression, regressed_after_success
from loom.storage import init_db, make_engine
from tests.fakes.plane import FakePlane

pytestmark = pytest.mark.unit

REPO = "https://example.com/r"
UC = "uc-glance"


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("LOOM_PROGRAM_LEASE_DIR", str(tmp_path / "leases"))
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "cp.sqlite"))
    monkeypatch.setenv("LOOM_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("PROGRAM_DURABLE_HALT", raising=False)
    monkeypatch.delenv("PROGRAM_SCENARIO_REGRESSION_HALT", raising=False)
    config_mod.reset_config()
    yield
    config_mod.reset_config()


def _on(monkeypatch, *knobs: str) -> None:
    for k in knobs:
        monkeypatch.setenv(k, "true")
    config_mod.reset_config()


def _result(sid: str, status: str) -> ScenarioResult:
    return ScenarioResult(
        program_id="p", scenario_id=sid, theme="t", status=status,
        detail=f"{sid}: check returned red (theme=t)" if status == "red" else "",
    )


class _SpyLedger:
    def __init__(self):
        self.events: list[dict] = []

    def append(self, *, kind, run_id, plan_slug=None, detail=None):
        self.events.append({"kind": kind, "run_id": run_id,
                            "plan_slug": plan_slug, "detail": detail or {}})

    def kinds(self, kind):
        return [e for e in self.events if e["kind"] == kind]


# ── pure-seam cases ────────────────────────────────────────────────────────────

def test_detect_regression_flags_only_previously_green_now_red():
    """B60: regression = exact baseline-green membership x exact fresh 'red' status;
    a red scenario absent from the baseline is never counted."""
    fresh = [_result("a", "red"), _result("b", "green"), _result("c", "red")]
    assert detect_regression({"a", "b"}, fresh) == ["a"]


def test_regressed_after_success_halts_and_emits_event():
    """B60: a baseline-green scenario now red reports a regression and emits exactly
    one typed _halt event carrying the regressed scenario_ids."""
    spy = _SpyLedger()
    regressed = regressed_after_success(
        "prog", "iss-1", checkout_path="x", battery_root="unused",
        run_all=lambda *a, **k: [_result("s1", "red")],
        read_baseline=lambda root, pid: {"s1"},
        ledger=spy,
    )
    assert regressed is True
    halts = spy.kinds(event_program_scenario_regression_halt)
    assert len(halts) == 1
    assert halts[0]["detail"]["regressed"] == ["s1"]
    assert spy.kinds(event_program_scenario_regression_cleared) == []


def test_regressed_after_success_continues_when_clean():
    """B60: no regression -> False, with exactly one typed _cleared event."""
    spy = _SpyLedger()
    regressed = regressed_after_success(
        "prog", "iss-1", checkout_path="x", battery_root="unused",
        run_all=lambda *a, **k: [_result("s1", "green")],
        read_baseline=lambda root, pid: {"s1"},
        ledger=spy,
    )
    assert regressed is False
    assert len(spy.kinds(event_program_scenario_regression_cleared)) == 1
    assert spy.kinds(event_program_scenario_regression_halt) == []


def test_regressed_after_success_skipped_without_checkout():
    """B60: feature on but no checkout threaded -> typed _skipped, never a silent
    return and never a run."""
    spy = _SpyLedger()

    def _boom(*a, **k):
        raise AssertionError("run_all must not be called without a checkout")

    regressed = regressed_after_success(
        "prog", "iss-1", checkout_path=None, battery_root="unused",
        run_all=_boom, read_baseline=_boom, ledger=spy,
    )
    assert regressed is False
    assert len(spy.kinds(event_program_scenario_regression_skipped)) == 1


# ── wired both-branch cases through program_tick_drive ─────────────────────────

def _engine(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path}/reg.db")
    init_db(engine)
    return engine


def _issue(t: str) -> IssueSpec:
    return IssueSpec(
        title=t, need=f"need-{t}", complexity="standard", model_hint="haiku",
        priority="none", acceptance=[f"acc-{t}"], estimate_pts=1, scope_tag="s",
    )


def _two_issue_program(engine, plane, slug="reg"):
    """A -> B: A is the sole ready root the tick launches."""
    plan = ProgramPlan(
        brief=ProgramBrief(goal=f"goal {slug}",
                           config_answers={"program": slug, "repo": REPO, "user_id": "u"}),
        issues=[_issue("A"), _issue("B")],
        edges=[(0, 1)],
    )
    res = persist_plan(plan, plane, engine)
    return res.program_id, res.issue_ids


def _seed_battery(tmp_path, program_id):
    """Committed-style battery dir: one scenario green iff checkout/'ok' exists,
    pre-seeded with a green baseline row (previously passed), plus a checkout
    holding the 'ok' observable."""
    battery_root = tmp_path / "battery"
    battery_dir = battery_root / program_id
    battery_dir.mkdir(parents=True)
    (battery_dir / f"scenario_01_{UC}.py").write_text(
        "from loom.battery.scenario import Scenario\n"
        f"SCENARIO = Scenario(program_id={program_id!r}, scenario_id={UC!r},\n"
        "                    theme='t', check=lambda p: (p / 'ok').exists())\n",
        encoding="utf-8",
    )
    (battery_dir / "red_status.jsonl").write_text(
        json.dumps({"program_id": program_id, "scenario_id": UC,
                    "theme": "t", "status": "green"}) + "\n",
        encoding="utf-8",
    )
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / "ok").write_text("", encoding="utf-8")
    return battery_root, checkout


class _Launch:
    """Success launch seam; optionally breaks the checkout observable first (the
    issue 'shipped' a change that regressed the scenario)."""

    def __init__(self, break_checkout=None):
        self.break_checkout = break_checkout

    def __call__(self, issue_id, name, brief_html):
        if self.break_checkout is not None:
            (self.break_checkout / "ok").unlink()
        return LaunchOutcome(issue_id=issue_id, success=True)


def _kinds(ledger, kind):
    return [e for e in ledger.read() if e["kind"] == kind]


def test_program_tick_drive_halts_on_regression(tmp_path, monkeypatch):
    """B60: a successful issue whose change turns a previously-green scenario red
    halts the program (durable-halt substrate) with a typed _halt event."""
    _on(monkeypatch, "PROGRAM_SCENARIO_REGRESSION_HALT", "PROGRAM_DURABLE_HALT")
    engine, plane = _engine(tmp_path), FakePlane()
    pid, ids = _two_issue_program(engine, plane)
    battery_root, checkout = _seed_battery(tmp_path, pid)
    ledger = EventLedger(tmp_path / "state" / "events.jsonl")
    result = program_tick_drive(
        engine, plane, pid, launch=_Launch(break_checkout=checkout),
        ledger=ledger, checkout_path=str(checkout), battery_root=battery_root,
    )
    assert result.halted is True
    assert result.halt_issue == ids[0]
    assert len(_kinds(ledger, event_program_scenario_regression_halt)) == 1


def test_program_tick_drive_continues_when_no_regression(tmp_path, monkeypatch):
    """B60: a successful issue whose scenarios stay green does not halt; the check
    reports a typed _cleared event."""
    _on(monkeypatch, "PROGRAM_SCENARIO_REGRESSION_HALT", "PROGRAM_DURABLE_HALT")
    engine, plane = _engine(tmp_path), FakePlane()
    pid, ids = _two_issue_program(engine, plane)
    battery_root, checkout = _seed_battery(tmp_path, pid)
    ledger = EventLedger(tmp_path / "state" / "events.jsonl")
    result = program_tick_drive(
        engine, plane, pid, launch=_Launch(),
        ledger=ledger, checkout_path=str(checkout), battery_root=battery_root,
    )
    assert result.halted is False
    assert ids[0] in result.succeeded
    assert len(_kinds(ledger, event_program_scenario_regression_cleared)) == 1
    assert _kinds(ledger, event_program_scenario_regression_halt) == []


def test_program_tick_drive_inert_when_knob_off(tmp_path, monkeypatch):
    """Regression-lock: PROGRAM_SCENARIO_REGRESSION_HALT=false (the dark default) is
    byte-identical prior behavior — a broken checkout neither halts nor emits any
    regression event."""
    monkeypatch.setenv("PROGRAM_SCENARIO_REGRESSION_HALT", "false")
    _on(monkeypatch, "PROGRAM_DURABLE_HALT")
    engine, plane = _engine(tmp_path), FakePlane()
    pid, ids = _two_issue_program(engine, plane)
    battery_root, checkout = _seed_battery(tmp_path, pid)
    (checkout / "ok").unlink()  # broken checkout: a re-run WOULD regress
    ledger = EventLedger(tmp_path / "state" / "events.jsonl")
    result = program_tick_drive(
        engine, plane, pid, launch=_Launch(),
        ledger=ledger, checkout_path=str(checkout), battery_root=battery_root,
    )
    assert result.halted is False
    assert ids[0] in result.succeeded
    for kind in (event_program_scenario_regression_halt,
                 event_program_scenario_regression_cleared,
                 event_program_scenario_regression_skipped):
        assert _kinds(ledger, kind) == []
