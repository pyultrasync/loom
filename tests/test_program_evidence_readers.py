"""Hermetic tests for program-status-reads-real-battery-proof: the CLI status
surface and the idle-advance tick read the brief-declared battery from the
runner's battery/ root and the completion proof from the watchdog's
<state>/integration dir — the exact locations the writers use — through the
shared loom.programs.program_evidence reader, with typed reason tokens on every
no-result path.

SIMULATION scenario 5 / P-EXEC."""
from __future__ import annotations

import pytest
from sqlmodel import Session as DBSession

import loom.battery.__main__ as battery_main
import loom.plan.idle_advance as idle
import loom.rerun_bindings as RB
from loom.battery.scenario import ScenarioResult, record_red_status
from loom.config import reset_config
from loom.core.events import (
    EventLedger,
    event_program_idle_tick,
    event_program_stalled,
)
from loom.plan.contracts import ProgramBrief
from loom.plan.edges import set_program_source, upsert_program_node
from loom.plan.executor import ExecutionResult
from loom.plan.proof import CompletionProof, write_proof
from loom.plan.status_cmd import render_status
from loom.programs import program_evidence
from loom.programs.program_evidence import default_proof_dir, read_program_evidence
from loom.programs.regression_gate import _default_battery_root
from loom.storage import RunStatus, init_db, make_engine

pytestmark = pytest.mark.unit

_REPO = "https://github.com/o/r"

# Captured before any fixture monkeypatches the module attribute.
_orig_default_battery_root = program_evidence.default_battery_root


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "checkpoints.sqlite"))
    monkeypatch.setenv("LOOM_PROGRAM_LEASE_DIR", str(tmp_path / "leases"))
    monkeypatch.setenv("LOOM_HOME", str(tmp_path / "home"))
    monkeypatch.setattr("loom.programs.program_evidence.default_battery_root",
                        lambda: tmp_path / "battery")
    monkeypatch.setenv("PROGRAM_ADVANCE_NONBLOCKING", "false")
    reset_config()
    yield
    reset_config()


def _engine(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path}/loom.db")
    init_db(engine)
    return engine


def _seed(engine, pid, answers, status):
    brief = ProgramBrief(goal="g", config_answers=answers)
    with DBSession(engine) as s:
        set_program_source(s, program_id=pid, repo=_REPO, brief_json=brief.model_dump_json())
        upsert_program_node(s, program_id=pid, issue_id="I1", need="n",
                            status=status, pr_url="")


def _write_battery(root, name):
    bdir = root / name
    record_red_status(ScenarioResult(program_id=name, scenario_id="s1", theme="t",
                                     status="red", detail="r"), battery_dir=bdir)
    record_red_status(ScenarioResult(program_id=name, scenario_id="s1", theme="t",
                                     status="green"), battery_dir=bdir)
    record_red_status(ScenarioResult(program_id=name, scenario_id="s2", theme="t",
                                     status="red", detail="r"), battery_dir=bdir)


def _write_proof(pid):
    return write_proof(CompletionProof(program_id=pid, date="2026-10-20", probe_id="p",
                                       sha="abc", timestamp="t", outcome_ref="o"),
                       default_proof_dir())


def _launch_factory(*_a, **_k):
    def _launch(*_a2, **_k2):
        return None
    return _launch


def _events(ledger, kind):
    return [e for e in ledger.read() if e["kind"] == kind]


_DECLARED = {"program": "batt-name", "user_id": "u", "repo": _REPO}


def test_writer_locations_match_reader_defaults(env, tmp_path, monkeypatch):
    """SIMULATION scenario 5 / P-EXEC: the reader defaults equal the writers'
    locations — battery root == the runner's _REPO_ROOT/battery (and the regression
    gate's root); proof dir == the watchdog bindings' proof_dir."""
    assert _orig_default_battery_root() == battery_main._REPO_ROOT / "battery"
    assert _orig_default_battery_root() == _default_battery_root()

    brief = tmp_path / "brief.json"
    brief.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("PROBE_PROGRAM_ID", "prog")
    monkeypatch.setenv("PROBE_BRIEF_PATH", str(brief))
    monkeypatch.delenv("BATTERY_PROGRAM_ID", raising=False)
    monkeypatch.delenv("BATTERY_REPO_PATH", raising=False)
    reset_config()
    bindings = RB.build_bindings(engine=_engine(tmp_path),
                                 events=EventLedger(tmp_path / "e.jsonl"),
                                 plan_main=lambda _argv: 0, head_sha=lambda: "sha")
    assert bindings.proof_dir == default_proof_dir()


def test_status_reports_declared_battery_and_proof(env, tmp_path):
    """SIMULATION scenario 5 / P-EXEC: status reads the brief-declared battery
    (latest row per scenario: s1 green, s2 red -> 1/2) and the watchdog proof."""
    pid = "prog-uuid-1"
    engine = _engine(tmp_path)
    _seed(engine, pid, _DECLARED, "pending")
    _write_battery(tmp_path / "battery", "batt-name")
    proof = _write_proof(pid)

    out = render_status(pid, engine=engine)

    assert "battery=1/2" in out
    assert f"proof={proof.name}" in out


def test_idle_advance_reports_same_battery_and_proof(env, tmp_path, monkeypatch):
    """SIMULATION scenario 5 / P-EXEC: the idle_tick report carries the same
    battery/proof picture as status, and a present proof suppresses the stall."""
    pid = "prog-uuid-1"
    engine = _engine(tmp_path)
    _seed(engine, pid, _DECLARED, RunStatus.done.value)
    _write_battery(tmp_path / "battery", "batt-name")
    proof = _write_proof(pid)
    monkeypatch.setattr(idle, "program_tick_drive",
                        lambda *a, **k: ExecutionResult(program_id=pid, launched=[]))
    ledger = EventLedger(tmp_path / "events.jsonl")

    idle.advance_idle_programs(engine, runner=None, plane=object(), ledger=ledger,
                               launch_factory=_launch_factory,
                               restart_pending=lambda: False)

    ticks = _events(ledger, event_program_idle_tick)
    assert ticks
    detail = ticks[-1]["detail"]
    assert detail["battery"] == "1/2"
    assert detail["proof"] == proof.name
    assert detail["reason"] == "advanced"
    assert _events(ledger, event_program_stalled) == []


def test_no_declared_battery_reports_missing(env, tmp_path):
    """SIMULATION scenario 5 / P-EXEC: a brief without 'program' reports
    missing(no-declared-battery) — no program-id fallback even when a ledger
    exists under the program id."""
    pid = "prog-undeclared"
    engine = _engine(tmp_path)
    _seed(engine, pid, {"user_id": "u", "repo": _REPO}, "pending")
    _write_battery(tmp_path / "battery", pid)
    _write_battery(tmp_path / "battery", "batt-name")

    out = render_status(pid, engine=engine)

    assert "battery=missing(no-declared-battery)" in out
    assert "proof=absent" in out
    assert read_program_evidence(engine, pid).battery_total is None


def test_declared_battery_without_result_reports_missing(env, tmp_path):
    """SIMULATION scenario 5 / P-EXEC: a declared battery with no ledger, or an
    empty ledger, reports missing(no-battery-result)."""
    pid = "prog-none"
    engine = _engine(tmp_path)
    _seed(engine, pid, {"program": "batt-none"}, "pending")

    assert "battery=missing(no-battery-result)" in render_status(pid, engine=engine)

    bdir = tmp_path / "battery" / "batt-none"
    bdir.mkdir(parents=True)
    (bdir / "red_status.jsonl").write_text("", encoding="utf-8")

    assert "battery=missing(no-battery-result)" in render_status(pid, engine=engine)


def test_no_program_source_reports_missing(env, tmp_path):
    """SIMULATION scenario 5 / P-EXEC: a node without a ProgramSource row reports
    missing(no-program-source)."""
    pid = "prog-nosource"
    engine = _engine(tmp_path)
    with DBSession(engine) as s:
        upsert_program_node(s, program_id=pid, issue_id="I1", need="n",
                            status="pending", pr_url="")

    assert read_program_evidence(engine, pid).battery_reason == "no-program-source"
    assert "battery=missing(no-program-source)" in render_status(pid, engine=engine)


def test_unreadable_battery_ledger_is_typed_not_raised(env, tmp_path):
    """SIMULATION scenario 5 / P-EXEC: an unparseable ledger yields the typed
    battery-unreadable reason, never an exception."""
    pid = "prog-bad"
    engine = _engine(tmp_path)
    _seed(engine, pid, {"program": "batt-bad"}, "pending")
    bdir = tmp_path / "battery" / "batt-bad"
    bdir.mkdir(parents=True)
    (bdir / "red_status.jsonl").write_text("not json\n", encoding="utf-8")

    evidence = read_program_evidence(engine, pid)

    assert evidence.battery_reason == "battery-unreadable"
    assert evidence.battery_total is None
