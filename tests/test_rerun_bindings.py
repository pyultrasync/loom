"""Hermetic unit tests for loom.rerun_bindings + loom.rerun_watchdog.main (B59).

SIMULATION E14 (resource/environment-pause + resume). No git, no network, no
subprocess: every seam that would touch them is injected.
"""
from __future__ import annotations

import pytest
from sqlmodel import Session

import loom.rerun_watchdog as W
from loom.core.events import EventLedger
from loom.plan.edges import upsert_program_node
from loom.probe_ledger import ProbeLedger
from loom.rerun_bindings import (
    WatchdogBindings,
    battery_binding,
    declared_battery_seam,
    declared_scenarios,
    head_advanced_binding,
    refire_binding,
    status_reader,
)
from loom.storage import RunStatus, init_db, make_engine


def _engine(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path}/loom.db")
    init_db(engine)
    return engine


def _stamp(engine, program_id, issue_id, status):
    with Session(engine) as s:
        upsert_program_node(
            s, program_id=program_id, issue_id=issue_id,
            need="", status=status, pr_url="",
        )


@pytest.mark.unit
def test_status_running(tmp_path):
    """E14: any running node -> RUNNING."""
    engine = _engine(tmp_path)
    _stamp(engine, "p1", "i1", RunStatus.done.value)
    _stamp(engine, "p1", "i2", RunStatus.running.value)
    assert status_reader(engine, "p1")() == W.RUNNING


@pytest.mark.unit
def test_status_completion(tmp_path):
    """E14: a non-empty all-done set -> COMPLETION."""
    engine = _engine(tmp_path)
    _stamp(engine, "p1", "i1", RunStatus.done.value)
    _stamp(engine, "p1", "i2", RunStatus.done.value)
    assert status_reader(engine, "p1")() == W.COMPLETION


@pytest.mark.unit
def test_status_halted(tmp_path):
    """E14: a failed node (and the empty set) -> HALTED."""
    engine = _engine(tmp_path)
    _stamp(engine, "p1", "i1", RunStatus.failed.value)
    assert status_reader(engine, "p1")() == W.HALTED
    assert status_reader(engine, "empty")() == W.HALTED


@pytest.mark.unit
def test_head_advanced_true_and_false():
    """E14: exact HEAD inequality -> advanced/unchanged."""
    adv = head_advanced_binding(lambda: "sha-new")
    assert adv("sha-old") is True
    assert adv("sha-new") is False


@pytest.mark.unit
def test_refire_escalation_exit_carries_failure_stage(tmp_path):
    """E14: a non-zero execute exit -> RefireOutcome(success=False) carrying the
    newest work_failure record's stage + class."""
    events = EventLedger(tmp_path / "events.jsonl")
    events.record_failure(
        failure_class="work", run_id="r1", plan_slug="p1",
        detail={"stage": "review"},
    )
    calls = []
    refire = refire_binding(
        "p1", "/brief.json", events,
        head_sha=lambda: "sha-head",
        plan_main=lambda argv: (calls.append(argv), 1)[1],
    )
    outcome = refire()
    assert outcome.success is False
    assert outcome.sha == "sha-head"
    assert outcome.stage == "review"
    assert outcome.failure_class == "work"
    assert calls == [["execute", "--program", "p1", "--brief", "/brief.json"]]


@pytest.mark.unit
def test_refire_success_exit(tmp_path):
    """E14: exit 0 -> RefireOutcome(success=True), no stage/class."""
    events = EventLedger(tmp_path / "events.jsonl")
    refire = refire_binding(
        "p1", "/brief.json", events,
        head_sha=lambda: "sha-head", plan_main=lambda argv: 0,
    )
    outcome = refire()
    assert outcome.success is True
    assert outcome.stage is None and outcome.failure_class is None


_G = (
    "from loom.battery.scenario import Scenario\n"
    "SCENARIO = Scenario(program_id='b', scenario_id='green-one', theme='t',\n"
    "                    check=lambda path: (path / 'marker.txt').exists())\n"
)
_R = (
    "from loom.battery.scenario import Scenario\n"
    "SCENARIO = Scenario(program_id='b', scenario_id='red-one', theme='t',\n"
    "                    check=lambda path: (path / 'absent.txt').exists())\n"
)


@pytest.mark.unit
def test_battery_binding_runs_and_persists(tmp_path):
    """E14: battery_binding runs the program's scenarios against the
    checkout via the shipped runner and persists each typed row to red_status.jsonl."""
    battery_root = tmp_path / "battery"
    prog = battery_root / "b"
    prog.mkdir(parents=True)
    (prog / "scenario_01_g.py").write_text(_G, encoding="utf-8")
    (prog / "scenario_02_r.py").write_text(_R, encoding="utf-8")
    checkout = tmp_path / "co"
    checkout.mkdir()
    (checkout / "marker.txt").write_text("x", encoding="utf-8")
    results = battery_binding("b", str(checkout), battery_root)()
    assert sorted(r.status for r in results) == ["green", "red"]
    lines = (prog / "red_status.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2


@pytest.mark.unit
def test_battery_binding_fail_soft_unconfigured(tmp_path):
    """E14: an unconfigured battery program id or repo path -> [] (the
    completion gate passes; existing P49 behavior)."""
    assert battery_binding("", "", tmp_path / "battery")() == []
    assert battery_binding("b", "", tmp_path / "battery")() == []


def _scn(scenario_id: str, *, green: bool) -> str:
    """A scenario_*.py body whose SCENARIO carries the given id (green iff `green`)."""
    check = "lambda path: True" if green else "lambda path: False"
    return (
        "from loom.battery.scenario import Scenario\n"
        f"SCENARIO = Scenario(program_id='b', scenario_id={scenario_id!r}, theme='t',\n"
        f"                    check={check})\n"
    )


@pytest.mark.unit
def test_declared_battery_seam_excludes_and_warns_undeclared(tmp_path):
    """battery-undeclared-scenario-exclude-warn: a stray undeclared scenario file
    (the program-3452da34 'completion-proof-rendered' leftover) is excluded from the
    run + red-set and produces exactly one WARNING (id + path); declared scenarios run."""
    prog = tmp_path / "battery" / "b"
    prog.mkdir(parents=True)
    (prog / "scenario_01_a.py").write_text(_scn("uc-a", green=True), encoding="utf-8")
    (prog / "scenario_02_b.py").write_text(_scn("uc-b", green=True), encoding="utf-8")
    stray = prog / "scenario_03_stray.py"
    stray.write_text(_scn("completion-proof-rendered", green=False), encoding="utf-8")
    warns: list[tuple[str, dict]] = []
    seam = declared_battery_seam(
        prog, str(tmp_path / "co"), ["uc-a", "uc-b"],
        lambda k, d: warns.append((k, d)),
    )
    results = seam()
    assert sorted(r.scenario_id for r in results) == ["uc-a", "uc-b"]
    assert all(r.status == "green" for r in results)  # stray red never counted
    assert warns == [(
        "battery_undeclared_scenario",
        {"scenario_id": "completion-proof-rendered", "path": str(stray)},
    )]


@pytest.mark.unit
def test_all_undeclared_resolves_to_no_battery_sentinel(tmp_path):
    """Degenerate: ALL scenario files undeclared -> the seam IS the _no_battery
    sentinel, so the tick's existing REFUSED_NO_BATTERY path fires (not a silent green)."""
    prog = tmp_path / "battery" / "b"
    prog.mkdir(parents=True)
    (prog / "scenario_01_a.py").write_text(_scn("stray-1", green=True), encoding="utf-8")
    (prog / "scenario_02_b.py").write_text(_scn("stray-2", green=True), encoding="utf-8")
    warns: list[tuple[str, dict]] = []
    seam = declared_battery_seam(
        prog, str(tmp_path / "co"), ["uc-a"], lambda k, d: warns.append((k, d)),
    )
    assert seam is W._no_battery
    assert {d["scenario_id"] for _, d in warns} == {"stray-1", "stray-2"}


@pytest.mark.unit
def test_duplicate_declared_ids_fail_loud(tmp_path):
    """Degenerate: duplicate ids in declared_use_cases fail loud (ValueError), never
    silently deduped."""
    prog = tmp_path / "battery" / "b"
    prog.mkdir(parents=True)
    with pytest.raises(ValueError, match="duplicate declared_use_cases ids"):
        declared_scenarios(prog, ["uc-a", "uc-a"], lambda k, d: None)


@pytest.mark.unit
def test_main_loads_env_before_building_bindings(monkeypatch, tmp_path):
    """#182 load-order regression: main() calls load_env() BEFORE build_bindings
    (where config() is read). Proven with fake bindings + an order spy."""
    order = []
    monkeypatch.setattr(W, "load_env", lambda: order.append("load_env"))

    fake = WatchdogBindings(
        read_status=lambda: W.RUNNING,
        head_advanced=lambda prev: False,
        refire=lambda: None,
        ledger=ProbeLedger(tmp_path / "l.jsonl"),
        notify=lambda name, data: None,
        completion_proof=lambda: None,
        proof_dir=tmp_path,
    )

    def fake_build():
        order.append("build_bindings")
        return fake

    monkeypatch.setattr("loom.rerun_bindings.build_bindings", fake_build)
    verdict = W.main(daily_bound=None) if False else W.main()
    assert order == ["load_env", "build_bindings"]
    assert verdict == W.HOLD_MID_EXECUTION


# ── held seam: production-assembly against the REAL hold store ────────────────
# (2026-08-14: a refire pierced an explicit operator hold — the watchdog half of
# the hold wiring was fake-tested. These two tests drive watchdog_tick with the
# hold set via the real set_hold store, per the P43 production-assembly rule.)


def _held_tick(engine, program_id, ledger_dir, refire_calls):
    from loom import rerun_watchdog as W2
    from loom.probe_ledger import ProbeLedger
    from loom.rerun_bindings import held_reader
    from loom.rerun_watchdog import watchdog_tick

    notes = []

    def _refire():
        refire_calls.append(1)
        from loom.rerun_watchdog import RefireOutcome
        return RefireOutcome(success=True, sha="s")

    verdict = watchdog_tick(
        read_status=lambda: W2.HALTED,
        head_advanced=lambda prev: True,
        refire=_refire,
        ledger=ProbeLedger(ledger_dir / "probe.jsonl"),
        notify=lambda kind, detail: notes.append((kind, detail)),
        completion_proof=lambda: (_ for _ in ()).throw(AssertionError("unreached")),
        proof_dir=ledger_dir,
        held=held_reader(engine, program_id),
        daily_bound=6,
        now=lambda: 1000.0,
    )
    return verdict, notes


@pytest.mark.unit
def test_held_program_yields_program_held_no_refire_no_attempt(tmp_path):
    from loom import rerun_watchdog as W2
    from loom.plan.edges import set_hold
    from loom.probe_ledger import ProbeLedger

    engine = _engine(tmp_path)
    with Session(engine) as s:
        set_hold(s, program_id="p1", reason="traced-refire owns resume", now=lambda: 1.0)
    calls: list[int] = []
    verdict, notes = _held_tick(engine, "p1", tmp_path, calls)
    assert verdict == W2.PROGRAM_HELD
    assert calls == []  # refire never attempted
    assert ProbeLedger(tmp_path / "probe.jsonl").read() == []  # no attempt burned
    assert ("probe_hold_program", {"reason": "traced-refire owns resume"}) in notes


@pytest.mark.unit
def test_unheld_program_refires(tmp_path):
    from loom import rerun_watchdog as W2

    engine = _engine(tmp_path)  # no hold row at all
    calls: list[int] = []
    verdict, _ = _held_tick(engine, "p1", tmp_path, calls)
    assert verdict == W2.REFIRED
    assert calls == [1]
