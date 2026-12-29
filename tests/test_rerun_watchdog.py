"""Hermetic unit tests for loom.rerun_watchdog.watchdog_tick.

All tests cite SIMULATION E14 (resource/environment-pause + resume) and use
injected seams only: no git, no network, no subprocess.
"""
from __future__ import annotations

import pytest

from loom import config as config_mod
from loom.battery import __main__ as battery_runner
from loom.battery.fixture import build_fixture_repo
from loom.battery.scenario import ScenarioResult
from loom.plan.proof import CompletionProof
from loom.probe_ledger import ProbeLedger
from loom.rerun_bindings import prior_battery_binding
from loom.rerun_watchdog import (
    COMPLETED_STOP,
    HALT_SEVERITY,
    HOLD_BATTERY_RED,
    HOLD_BATTERY_REGRESSION,
    HOLD_BOUND_EXHAUSTED,
    HOLD_HEAD_UNCHANGED,
    HOLD_KEEP_HUMAN,
    HOLD_MID_EXECUTION,
    REFIRED,
    RefireOutcome,
    battery_regressions,
    watchdog_tick,
)

# 2025-01-15 17:00:00 UTC = 2025-01-15 12:00:00 EST (UTC-5, no DST in January)
# Used as a stable same-Eastern-day base across all seeding calls.
_BASE_TS = 1_736_960_400.0


def _make_ledger(path, clock):
    return ProbeLedger(path / "ledger.jsonl", now=lambda: clock[0])


def _make_proof(results=None):
    return CompletionProof(
        program_id="probe-1",
        date="2025-01-15",
        probe_id="p-001",
        sha="abc123",
        timestamp="2025-01-15T17:00:00Z",
        outcome_ref="SUCCESS",
    )


@pytest.mark.unit
def test_halted_head_advanced_refires_once(tmp_path):
    """SIMULATION E14 resource/environment-pause + resume: HALTED + HEAD advanced
    + 'work' failure class -> refire once, record new ledger row, notify probe_refired."""
    clock = [_BASE_TS]
    ledger = _make_ledger(tmp_path, clock)
    ledger.append(
        attempt=1, sha="sha-old", outcome="failure",
        evidence_ref="", stage="implement", failure_class="work",
    )

    events: list[tuple[str, dict]] = []
    outcome = RefireOutcome(
        success=False, sha="sha-new", stage="implement", failure_class="work"
    )

    verdict = watchdog_tick(
        read_status=lambda: "HALTED",
        head_advanced=lambda s: True,
        refire=lambda: outcome,
        ledger=ledger,
        notify=lambda name, data: events.append((name, data)),
        completion_proof=_make_proof,
        proof_dir=tmp_path,
        daily_bound=4,
        now=lambda: clock[0],
    )

    assert verdict == REFIRED
    rows = ledger.read()
    assert len(rows) == 2
    assert rows[1].sha == "sha-new"
    assert any(name == "probe_refired" for name, _ in events)


@pytest.mark.unit
def test_completion_writes_proof_notifies_stops(tmp_path):
    """SIMULATION E14: COMPLETION status -> write proof artifact to proof_dir,
    notify probe_completion, return COMPLETED_STOP, never call refire."""
    clock = [_BASE_TS]
    ledger = _make_ledger(tmp_path, clock)
    refire_calls: list[int] = []

    events: list[tuple[str, dict]] = []
    verdict = watchdog_tick(
        read_status=lambda: "COMPLETION",
        head_advanced=lambda s: True,
        refire=lambda: (refire_calls.append(1), RefireOutcome(success=True, sha="x"))[1],
        ledger=ledger,
        notify=lambda name, data: events.append((name, data)),
        completion_proof=_make_proof,
        proof_dir=tmp_path,
        daily_bound=4,
        now=lambda: clock[0],
    )

    assert verdict == COMPLETED_STOP
    proof_files = list(tmp_path.glob("PROOF-*.md"))
    assert len(proof_files) >= 1
    assert any(name == "probe_completion" for name, _ in events)
    assert len(refire_calls) == 0


@pytest.mark.unit
def test_daily_bound_refuses_and_logs(tmp_path):
    """SIMULATION E14: N attempts on the same operator-day exhausts the bound;
    rows on the prior Eastern day do NOT count (boundary variant also exercised)."""
    clock = [_BASE_TS]
    ledger = _make_ledger(tmp_path, clock)
    # Seed 4 'work' failure rows, all stamped at _BASE_TS (same Eastern day).
    for i in range(1, 5):
        ledger.append(
            attempt=i, sha=f"sha-{i}", outcome="failure",
            evidence_ref="", stage="implement", failure_class="work",
        )

    refire_calls: list[int] = []
    events: list[tuple[str, dict]] = []

    verdict = watchdog_tick(
        read_status=lambda: "HALTED",
        head_advanced=lambda s: True,
        refire=lambda: (refire_calls.append(1), RefireOutcome(success=True, sha="x"))[1],
        ledger=ledger,
        notify=lambda name, data: events.append((name, data)),
        completion_proof=_make_proof,
        proof_dir=tmp_path,
        daily_bound=4,
        now=lambda: clock[0],
    )

    assert verdict == HOLD_BOUND_EXHAUSTED
    assert any(name == "probe_hold_bound_exhausted" for name, _ in events)
    assert len(refire_calls) == 0

    # Boundary variant: advance clock past midnight Eastern (+ 25 h > 24 h).
    # Those 4 rows now fall on the prior Eastern day — count drops to 0.
    clock[0] = _BASE_TS + 86401
    refire_calls2: list[int] = []
    events2: list[tuple[str, dict]] = []

    def _refire2() -> RefireOutcome:
        refire_calls2.append(1)
        return RefireOutcome(
            success=False, sha="sha-next", stage="implement", failure_class="work"
        )

    verdict2 = watchdog_tick(
        read_status=lambda: "HALTED",
        head_advanced=lambda s: True,
        refire=_refire2,
        ledger=ledger,
        notify=lambda name, data: events2.append((name, data)),
        completion_proof=_make_proof,
        proof_dir=tmp_path,
        daily_bound=4,
        now=lambda: clock[0],
    )

    assert verdict2 == REFIRED
    assert len(refire_calls2) == 1


@pytest.mark.unit
def test_keep_human_holds(tmp_path):
    """SIMULATION E14: last failure_class in keep-human set ('resource') ->
    HOLD_KEEP_HUMAN, refire never called."""
    clock = [_BASE_TS]
    ledger = _make_ledger(tmp_path, clock)
    ledger.append(
        attempt=1, sha="sha-r", outcome="failure",
        evidence_ref="", stage="plan", failure_class="resource",
    )

    refire_calls: list[int] = []
    events: list[tuple[str, dict]] = []
    verdict = watchdog_tick(
        read_status=lambda: "HALTED",
        head_advanced=lambda s: True,
        refire=lambda: (refire_calls.append(1), RefireOutcome(success=True, sha="x"))[1],
        ledger=ledger,
        notify=lambda name, data: events.append((name, data)),
        completion_proof=_make_proof,
        proof_dir=tmp_path,
        daily_bound=4,
        now=lambda: clock[0],
    )

    assert verdict == HOLD_KEEP_HUMAN
    assert len(refire_calls) == 0


@pytest.mark.unit
def test_mid_execution_holds(tmp_path):
    """SIMULATION E14: RUNNING status -> HOLD_MID_EXECUTION, refire never called."""
    clock = [_BASE_TS]
    ledger = _make_ledger(tmp_path, clock)

    refire_calls: list[int] = []
    events: list[tuple[str, dict]] = []
    verdict = watchdog_tick(
        read_status=lambda: "RUNNING",
        head_advanced=lambda s: True,
        refire=lambda: (refire_calls.append(1), RefireOutcome(success=True, sha="x"))[1],
        ledger=ledger,
        notify=lambda name, data: events.append((name, data)),
        completion_proof=_make_proof,
        proof_dir=tmp_path,
        daily_bound=4,
        now=lambda: clock[0],
    )

    assert verdict == HOLD_MID_EXECUTION
    assert len(refire_calls) == 0


@pytest.mark.unit
def test_head_unchanged_holds(tmp_path):
    """SIMULATION E14: HEAD has not advanced past the last failed SHA ->
    HOLD_HEAD_UNCHANGED, refire never called, ledger row count unchanged."""
    clock = [_BASE_TS]
    ledger = _make_ledger(tmp_path, clock)
    ledger.append(
        attempt=1, sha="sha-old", outcome="failure",
        evidence_ref="", stage="implement", failure_class="work",
    )

    refire_calls: list[int] = []
    events: list[tuple[str, dict]] = []
    verdict = watchdog_tick(
        read_status=lambda: "HALTED",
        head_advanced=lambda s: False,
        refire=lambda: (refire_calls.append(1), RefireOutcome(success=True, sha="x"))[1],
        ledger=ledger,
        notify=lambda name, data: events.append((name, data)),
        completion_proof=_make_proof,
        proof_dir=tmp_path,
        daily_bound=4,
        now=lambda: clock[0],
    )

    assert verdict == HOLD_HEAD_UNCHANGED
    assert len(refire_calls) == 0
    assert len(ledger.read()) == 1


def _sr(scenario_id, status):
    return ScenarioResult(program_id="p", scenario_id=scenario_id, theme="t", status=status,
                          detail=("red detail" if status == "red" else ""))


@pytest.mark.unit
def test_completion_red_battery_blocks_proof(tmp_path):
    """SIMULATION E14: a red battery on COMPLETION -> HOLD_BATTERY_RED,
    no P49 proof written, refire never called; the gate consults typed
    ScenarioResult.status, never prose."""
    clock = [_BASE_TS]
    ledger = _make_ledger(tmp_path, clock)
    refire_calls: list[int] = []
    events: list[tuple[str, dict]] = []
    verdict = watchdog_tick(
        read_status=lambda: "COMPLETION",
        head_advanced=lambda s: True,
        refire=lambda: (refire_calls.append(1), RefireOutcome(success=True, sha="x"))[1],
        ledger=ledger,
        notify=lambda name, data: events.append((name, data)),
        completion_proof=_make_proof,
        proof_dir=tmp_path,
        run_battery=lambda: [_sr("s1", "green"), _sr("s2", "red")],
        daily_bound=4,
        now=lambda: clock[0],
    )
    assert verdict == HOLD_BATTERY_RED
    assert list(tmp_path.glob("PROOF-*.md")) == []
    assert any(name == "probe_hold_battery_red" for name, _ in events)
    assert len(refire_calls) == 0


@pytest.mark.unit
def test_completion_green_battery_permits_proof(tmp_path):
    """SIMULATION E14: an all-green battery on COMPLETION -> proof
    written, COMPLETED_STOP."""
    clock = [_BASE_TS]
    ledger = _make_ledger(tmp_path, clock)
    events: list[tuple[str, dict]] = []
    verdict = watchdog_tick(
        read_status=lambda: "COMPLETION",
        head_advanced=lambda s: True,
        refire=lambda: RefireOutcome(success=True, sha="x"),
        ledger=ledger,
        notify=lambda name, data: events.append((name, data)),
        completion_proof=_make_proof,
        proof_dir=tmp_path,
        run_battery=lambda: [_sr("s1", "green")],
        daily_bound=4,
        now=lambda: clock[0],
    )
    assert verdict == COMPLETED_STOP
    assert len(list(tmp_path.glob("PROOF-*.md"))) == 1


@pytest.mark.unit
def test_completion_no_battery_is_fail_soft(tmp_path):
    """SIMULATION E14: default run_battery (no battery for the program)
    -> [] -> existing P49 behavior (proof written, COMPLETED_STOP)."""
    clock = [_BASE_TS]
    ledger = _make_ledger(tmp_path, clock)
    events: list[tuple[str, dict]] = []
    verdict = watchdog_tick(
        read_status=lambda: "COMPLETION",
        head_advanced=lambda s: True,
        refire=lambda: RefireOutcome(success=True, sha="x"),
        ledger=ledger,
        notify=lambda name, data: events.append((name, data)),
        completion_proof=_make_proof,
        proof_dir=tmp_path,
        daily_bound=4,
        now=lambda: clock[0],
    )
    assert verdict == COMPLETED_STOP
    assert len(list(tmp_path.glob("PROOF-*.md"))) == 1


_TOGGLE_SCENARIO = (
    "from loom.battery.scenario import Scenario\n"
    "SCENARIO = Scenario(program_id='p', scenario_id='toggle-one', theme='t',\n"
    "                    check=lambda path: (path / 'FEATURE').exists())\n"
)


@pytest.mark.unit
def test_battery_regressions_pure_diff():
    """SIMULATION E14: only GREEN(prior)->RED(now) counts; stayed-red,
    stayed-green, and no-prior rows are not regressions."""
    prior = [_sr("a", "green"), _sr("b", "green"), _sr("c", "red")]
    current = [_sr("a", "red"), _sr("b", "green"), _sr("c", "red"), _sr("d", "red")]
    assert battery_regressions(prior, current) == ["a"]
    assert battery_regressions([], [_sr("a", "red")]) == []


@pytest.mark.unit
def test_green_to_red_regression_reported_as_halt(tmp_path):
    """SIMULATION E14: a fixture scenario driven red->green (P49
    completion permitted) then green->red -> HOLD_BATTERY_REGRESSION at HALT severity
    on the existing notify path, no P49 proof; via the production prior_battery_binding
    reading the durable red_status.jsonl store."""
    checkout = build_fixture_repo(tmp_path / "repo")
    battery_root = tmp_path / "battery"
    prog = battery_root / "p"
    prog.mkdir(parents=True)
    (prog / "scenario_01_toggle.py").write_text(_TOGGLE_SCENARIO, encoding="utf-8")
    # red (observable absent) recorded, then green (observable present -> completion)
    battery_runner.run_program("p", checkout, battery_root=battery_root)
    (checkout / "FEATURE").write_text("x", encoding="utf-8")
    battery_runner.run_program("p", checkout, battery_root=battery_root)
    # regress: remove the observable so the next run is red again
    (checkout / "FEATURE").unlink()

    clock = [_BASE_TS]
    ledger = _make_ledger(tmp_path, clock)
    events: list[tuple[str, dict]] = []
    verdict = watchdog_tick(
        read_status=lambda: "COMPLETION",
        head_advanced=lambda s: True,
        refire=lambda: RefireOutcome(success=True, sha="x"),
        ledger=ledger,
        notify=lambda name, data: events.append((name, data)),
        completion_proof=_make_proof,
        proof_dir=tmp_path,
        prior_battery=prior_battery_binding("p", battery_root),
        run_battery=lambda: battery_runner.run_program("p", checkout, battery_root=battery_root),
        daily_bound=4,
        now=lambda: clock[0],
    )
    assert verdict == HOLD_BATTERY_REGRESSION
    halt = [d for n, d in events if n == "probe_halt_battery_regression"]
    assert halt and halt[0]["severity"] == HALT_SEVERITY
    assert "toggle-one" in halt[0]["regressed_scenarios"]
    assert list(tmp_path.glob("PROOF-*.md")) == []


@pytest.mark.unit
def test_ordinary_red_never_green_is_non_halt(tmp_path):
    """SIMULATION E14: a scenario red both prior and now -> ordinary
    HOLD_BATTERY_RED on the existing path, never the HALT event."""
    clock = [_BASE_TS]
    ledger = _make_ledger(tmp_path, clock)
    events: list[tuple[str, dict]] = []
    verdict = watchdog_tick(
        read_status=lambda: "COMPLETION",
        head_advanced=lambda s: True,
        refire=lambda: RefireOutcome(success=True, sha="x"),
        ledger=ledger,
        notify=lambda name, data: events.append((name, data)),
        completion_proof=_make_proof,
        proof_dir=tmp_path,
        prior_battery=lambda: [_sr("s1", "red")],
        run_battery=lambda: [_sr("s1", "red")],
        daily_bound=4,
        now=lambda: clock[0],
    )
    assert verdict == HOLD_BATTERY_RED
    assert any(n == "probe_hold_battery_red" for n, _ in events)
    assert not any(n == "probe_halt_battery_regression" for n, _ in events)


@pytest.mark.unit
def test_no_prior_recorded_red_is_ordinary_not_halt(tmp_path):
    """SIMULATION E14 degenerate case: empty prior (no recorded history)
    -> a red is ordinary HOLD_BATTERY_RED, never HALT."""
    clock = [_BASE_TS]
    ledger = _make_ledger(tmp_path, clock)
    events: list[tuple[str, dict]] = []
    verdict = watchdog_tick(
        read_status=lambda: "COMPLETION",
        head_advanced=lambda s: True,
        refire=lambda: RefireOutcome(success=True, sha="x"),
        ledger=ledger,
        notify=lambda name, data: events.append((name, data)),
        completion_proof=_make_proof,
        proof_dir=tmp_path,
        prior_battery=list,
        run_battery=lambda: [_sr("s1", "red")],
        daily_bound=4,
        now=lambda: clock[0],
    )
    assert verdict == HOLD_BATTERY_RED
    assert not any(n == "probe_halt_battery_regression" for n, _ in events)


@pytest.mark.unit
def test_config_knobs_read_from_env(monkeypatch):
    """SIMULATION E14: PROBE_* env vars surface in config() as correctly typed fields."""
    monkeypatch.setenv("PROBE_PROGRAM_ID", "prog-abc")
    monkeypatch.setenv("PROBE_BRIEF_PATH", "/tmp/brief.json")
    monkeypatch.setenv("PROBE_DAILY_ATTEMPT_BOUND", "7")
    config_mod.reset_config()
    try:
        cfg = config_mod.config()
        assert cfg.probe_program_id == "prog-abc"
        assert cfg.probe_brief_path == "/tmp/brief.json"
        assert cfg.probe_daily_attempt_bound == 7
    finally:
        config_mod.reset_config()


@pytest.mark.unit
def test_completion_use_case_program_unbound_battery_refuses_proof(tmp_path):
    """The vacuous-proof shape at the TICK layer: COMPLETION + declared use cases
    + the unbound-battery sentinel -> typed refusal verdict, NO proof written
    (belt to the CompletionProof validator's braces)."""
    from loom import rerun_watchdog as W
    notes = []
    verdict = W.watchdog_tick(
        read_status=lambda: W.COMPLETION,
        head_advanced=lambda prev: True,
        refire=lambda: (_ for _ in ()).throw(AssertionError("unreached")),
        ledger=ProbeLedger(tmp_path / "p.jsonl"),
        notify=lambda kind, detail: notes.append((kind, detail)),
        completion_proof=lambda results=None: (_ for _ in ()).throw(AssertionError("proof must not be constructed")),
        proof_dir=tmp_path,
        declared_use_cases=lambda: ["uc-a"],
        daily_bound=6,
        now=lambda: 1000.0,
    )
    assert verdict == W.REFUSED_NO_BATTERY
    assert notes and notes[0][0] == "proof_refused_no_battery"
    assert list(tmp_path.glob("PROOF-*")) == []


@pytest.mark.unit
def test_completion_adhoc_program_unbound_battery_still_completes(tmp_path):
    """No declared use cases -> the ad-hoc path is unchanged (battery-absent
    semantics live in the proof contract, not the tick)."""
    from loom import rerun_watchdog as W
    wrote = []
    verdict = W.watchdog_tick(
        read_status=lambda: W.COMPLETION,
        head_advanced=lambda prev: True,
        refire=lambda: (_ for _ in ()).throw(AssertionError("unreached")),
        ledger=ProbeLedger(tmp_path / "p.jsonl"),
        notify=lambda kind, detail: wrote.append(kind),
        completion_proof=_make_proof,
        proof_dir=tmp_path,
        declared_use_cases=list,
        daily_bound=6,
        now=lambda: 1000.0,
    )
    assert verdict == W.COMPLETED_STOP
