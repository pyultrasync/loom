"""The proof-evidence contracts must be WIRED, not just importable: the binding
populates declared_use_cases from the brief and scenario_rows from the battery
the tick executed (2026-08-17: contracts shipped in proof.py while the binding
kept defaulting every evidence field empty — the validator was vacuously
satisfied and a SUCCESS proof was written over a 0/6-red battery)."""

from __future__ import annotations

import json

import pytest
from sqlmodel import Session as DBSession

from loom.battery.scenario import CommandRun, ScenarioResult
from loom.config import reset_config
from loom.core.events import EventLedger
from loom.probe_ledger import ProbeLedger
from loom.rerun_bindings import _brief_use_case_ids, build_bindings, completion_proof_binding
from loom.storage import Run, init_db, make_engine

pytestmark = pytest.mark.unit


def _brief(tmp_path, use_cases):
    p = tmp_path / "brief.json"
    p.write_text(json.dumps({"goal": "g", "use_cases": use_cases}))
    return str(p)


def test_brief_use_case_ids_reads_typed_ids(tmp_path):
    path = _brief(tmp_path, [{"id": "uc-a", "actor": "x", "scenario": "s",
                              "expected_outcome": "o"}])
    assert _brief_use_case_ids(path) == ["uc-a"]
    assert _brief_use_case_ids(str(tmp_path / "missing.json")) == []


def test_use_case_proof_carries_battery_rows(tmp_path):
    proof_fn = completion_proof_binding(
        "prog-1", ProbeLedger(tmp_path / "probe.jsonl"),
        head_sha=lambda: "sha", now=lambda: 1000.0,
        declared_use_cases=["uc-a"])
    results = [ScenarioResult(program_id="prog-1", scenario_id="uc-a",
                              theme="t", status="green")]
    proof = proof_fn(results)
    assert proof.declared_use_cases == ["uc-a"]
    assert [r.scenario_id for r in proof.scenario_rows] == ["uc-a"]
    assert proof.battery_absent is None


def test_use_case_proof_without_rows_cannot_be_constructed(tmp_path):
    proof_fn = completion_proof_binding(
        "prog-1", ProbeLedger(tmp_path / "probe.jsonl"),
        head_sha=lambda: "sha", now=lambda: 1000.0,
        declared_use_cases=["uc-a"])
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        proof_fn([])  # the 2026-08-17 vacuous-proof shape, now unconstructible


def test_adhoc_proof_carries_battery_absent_marker(tmp_path):
    proof_fn = completion_proof_binding(
        "prog-1", ProbeLedger(tmp_path / "probe.jsonl"),
        head_sha=lambda: "sha", now=lambda: 1000.0,
        declared_use_cases=None)
    proof = proof_fn([])
    assert proof.battery_absent is not None
    assert proof.scenario_rows == []


def test_proof_carries_merged_refs_and_commands(tmp_path):
    proof_fn = completion_proof_binding(
        "prog-1", ProbeLedger(tmp_path / "probe.jsonl"),
        head_sha=lambda: "sha", now=lambda: 1000.0,
        declared_use_cases=["uc-a"], merged_pull_requests=lambda: ["o/r#5"])
    command = CommandRun(command="greet Ada", exit_code=3)
    proof = proof_fn([ScenarioResult(program_id="prog-1", scenario_id="uc-a",
                                     theme="t", status="green", commands=[command])])
    assert proof.merged_pull_requests == ["o/r#5"]
    assert [r.commands for r in proof.scenario_rows] == [[command]]


def test_build_bindings_wires_merged_refs(tmp_path, monkeypatch):
    """The production bundle reads the probe program's merged refs from the engine."""
    monkeypatch.setenv("PROBE_PROGRAM_ID", "prog-w")
    monkeypatch.setenv("PROBE_BRIEF_PATH", _brief(tmp_path, []))
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "checkpoints.sqlite"))
    monkeypatch.delenv("BATTERY_PROGRAM_ID", raising=False)
    monkeypatch.delenv("BATTERY_REPO_PATH", raising=False)
    reset_config()
    engine = make_engine(f"sqlite:///{tmp_path}/t.db")
    init_db(engine)
    with DBSession(engine) as s:
        s.add(Run(user_id="u", program_id="prog-w", delivery_ref="o/r#5"))
        s.commit()
    bindings = build_bindings(
        engine=engine, events=EventLedger(tmp_path / "events.jsonl"),
        plan_main=lambda _argv: 0, head_sha=lambda: "sha")
    assert bindings.completion_proof([]).merged_pull_requests == ["o/r#5"]
    reset_config()
