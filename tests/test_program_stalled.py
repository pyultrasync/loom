"""Hermetic tests for program-stalled-terminal-no-proof: the idle tick detects a
program whose every node reached a terminal state but whose acceptance battery
never ran and for which no completion proof exists, emits ONE typed
program_stalled event (idempotent), flips the idle-tick reason to 'stalled', and
the program detail page renders 'stalled' rather than 'in progress'.

SIMULATION program-execution matrix: P-EXEC (silent-limbo terminal-without-proof)."""
from __future__ import annotations

import pytest
from sqlmodel import Session as DBSession

import loom.plan.idle_advance as idle
from loom.config import reset_config
from loom.core.events import (
    EventLedger,
    event_program_idle_tick,
    event_program_stalled,
)
from loom.plan.contracts import ProgramBrief
from loom.plan.edges import set_program_source, upsert_program_node
from loom.plan.executor import ExecutionResult
from loom.programs.read_model import (
    BatterySentinel,
    ProgramNodeRow,
    ProofArtifact,
    ProofSentinel,
)
from loom.storage import RunStatus, init_db, make_engine
from loom.ui.programs_router import render_program_detail

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _blocking_advance(monkeypatch):
    """P-EXEC: pin PROGRAM_ADVANCE_NONBLOCKING off (now default-on) -- these tests
    assert the inline, blocking program drive."""
    monkeypatch.setenv("PROGRAM_ADVANCE_NONBLOCKING", "false")
    reset_config()
    yield
    reset_config()

_REPO = "https://github.com/o/r"


def _engine(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path}/loom.db")
    init_db(engine)
    return engine


def _seed_done_program(engine, pid, issue_ids):
    brief = ProgramBrief(goal="g", config_answers={"program": "p", "user_id": "u", "repo": _REPO})
    with DBSession(engine) as s:
        set_program_source(s, program_id=pid, repo=_REPO, brief_json=brief.model_dump_json())
        for iid in issue_ids:
            upsert_program_node(s, program_id=pid, issue_id=iid, need="n",
                                status=RunStatus.done.value, pr_url="")


def _launch_factory(*_a, **_k):
    def _launch(*_a2, **_k2):
        return None
    return _launch


def _events(ledger, kind):
    return [e for e in ledger.read() if e["kind"] == kind]


@pytest.mark.unit
def test_terminal_program_without_proof_stalls_once(tmp_path, monkeypatch):
    """P-EXEC stall: all nodes terminal, no battery, no proof -> ONE program_stalled
    event naming the terminal ids + missing-proof reason; idle_tick reason='stalled';
    a second pass re-emits nothing (idempotent single operator notice)."""
    monkeypatch.setenv("LOOM_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("LOOM_PROGRAM_LEASE_DIR", str(tmp_path / "leases"))
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "checkpoints.sqlite"))
    monkeypatch.setattr("loom.programs.program_evidence.default_battery_root",
                        lambda: tmp_path / "battery")
    reset_config()
    pid = "prog-stall"
    engine = _engine(tmp_path)
    _seed_done_program(engine, pid, ["I1", "I2"])
    monkeypatch.setattr(idle, "program_tick_drive",
                        lambda *a, **k: ExecutionResult(program_id=pid, launched=[]))
    ledger = EventLedger(tmp_path / "events.jsonl")

    idle.advance_idle_programs(engine, runner=None, plane=object(), ledger=ledger,
                               launch_factory=_launch_factory)
    idle.advance_idle_programs(engine, runner=None, plane=object(), ledger=ledger,
                               launch_factory=_launch_factory)

    stalled = _events(ledger, event_program_stalled)
    assert len(stalled) == 1
    assert stalled[0]["detail"]["terminal_ids"] == ["I1", "I2"]
    assert "battery" in stalled[0]["detail"]["missing_proof_reason"]
    assert "I1" in stalled[0]["detail"]["notice"]
    ticks = _events(ledger, event_program_idle_tick)
    assert ticks and all(t["detail"]["reason"] == "stalled" for t in ticks)


@pytest.mark.unit
def test_program_with_proof_does_not_stall(tmp_path, monkeypatch):
    """P-EXEC: a completion proof present -> no stall event; reason stays 'advanced'."""
    monkeypatch.setenv("LOOM_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("LOOM_PROGRAM_LEASE_DIR", str(tmp_path / "leases"))
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "checkpoints.sqlite"))
    monkeypatch.setattr("loom.programs.program_evidence.default_battery_root",
                        lambda: tmp_path / "battery")
    reset_config()
    pid = "prog-proof"
    engine = _engine(tmp_path)
    _seed_done_program(engine, pid, ["I1"])
    proof_dir = tmp_path / "state" / "integration"
    proof_dir.mkdir(parents=True)
    (proof_dir / f"PROOF-{pid}-2026-09-06.md").write_text("done", encoding="utf-8")
    monkeypatch.setattr(idle, "program_tick_drive",
                        lambda *a, **k: ExecutionResult(program_id=pid, launched=[]))
    ledger = EventLedger(tmp_path / "events.jsonl")

    idle.advance_idle_programs(engine, runner=None, plane=object(), ledger=ledger,
                               launch_factory=_launch_factory)

    assert _events(ledger, event_program_stalled) == []
    ticks = _events(ledger, event_program_idle_tick)
    assert ticks and all(t["detail"]["reason"] == "advanced" for t in ticks)


@pytest.mark.unit
def test_detail_page_renders_stalled_vs_in_progress():
    """P-EXEC render: detail page shows 'stalled' for terminal-no-proof, 'in progress'
    once a completion proof exists."""
    nodes = [ProgramNodeRow(program_id="p", issue_id="I1", need="n",
                            status="done", pr_url="", updated_ts=1.0)]
    stalled_html = render_program_detail(
        "p", nodes, BatterySentinel(status="missing"), ProofSentinel(status="absent"))
    assert "Status: stalled" in stalled_html
    with_proof = render_program_detail(
        "p", nodes, BatterySentinel(status="missing"),
        [ProofArtifact(program_id="p", filename="PROOF-p.md", content="x")])
    assert "Status: in progress" in with_proof
