"""shared-run-brief-builder — every program launch path (CLI `execute`, CLI `tick`,
server idle advance) builds its RunBrief through the ONE contracts.run_brief_of, so a
non-auto approval_policy reaches the run on all three. Hermetic: in-memory SQLite, tmp
lease dir + ledger, FakePlane, runner_launch/execute_program/program_tick_drive faked at
the loom.plan.__main__ seam. SIMULATION E11 (ship-approval gate).
"""
from __future__ import annotations

import pytest

import loom.plan.__main__ as M
from loom.core.events import EventLedger
from loom.plan import idle_advance
from loom.plan.contracts import ProgramBrief, RunBrief, UseCase, run_brief_of
from loom.plan.edges import ProgramSource
from loom.plan.executor import ExecutionResult
from loom.storage import init_db, make_engine
from tests.fakes.plane import FakePlane

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _hermetic_lease_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("LOOM_PROGRAM_LEASE_DIR", str(tmp_path / "leases"))


def _brief(config_answers, **kw):
    return ProgramBrief(
        goal="g",
        config_answers={"repo": "acme/widget", "program": "prog-slug", **config_answers},
        **kw,
    )


def _cli_run_brief(monkeypatch, tmp_path, cmd, brief):
    path = tmp_path / "brief.json"
    path.write_text(brief.model_dump_json())
    captured = []
    monkeypatch.setattr(
        M, "runner_launch",
        lambda *_a, **kw: captured.append(kw["run_brief"]) or (lambda *_x: None),
    )
    monkeypatch.setattr(
        M, "execute_program", lambda *_a, **_kw: ExecutionResult(program_id="p")
    )
    monkeypatch.setattr(
        M, "program_tick_drive", lambda *_a, **_kw: ExecutionResult(program_id="p")
    )
    engine = make_engine("sqlite:///:memory:")
    init_db(engine)
    code = M.main(
        [cmd, "--program", "p", "--brief", str(path)],
        engine=engine, plane_client=FakePlane(), runner=object(),
        ledger=EventLedger(tmp_path / "events.jsonl", now=lambda: 0.0),
    )
    assert code == 0
    assert len(captured) == 1
    return captured[0]


def _idle_run_brief(brief):
    ctx = idle_advance._source_launch_ctx(
        ProgramSource(program_id="p", repo="acme/widget", brief_json=brief.model_dump_json())
    )
    assert ctx is not None
    return ctx[2]


def test_non_auto_approval_policy_reaches_run_on_all_three_paths(monkeypatch, tmp_path):
    """SIMULATION E11: a per-project non-auto approval rule reaches the RunBrief on CLI
    execute, CLI tick and the server idle advance alike."""
    brief = _brief({"approval_policy": "plane"})
    for cmd in ("execute", "tick"):
        assert _cli_run_brief(monkeypatch, tmp_path, cmd, brief).approval_policy == "plane"
    assert _idle_run_brief(brief).approval_policy == "plane"


def test_absent_approval_policy_defaults_none_on_all_three_paths(monkeypatch, tmp_path):
    """SIMULATION E11: with no approval rule in the brief all three paths carry None
    (the RunBrief default), leaving the fallback to the graph's ship-approval resolver."""
    brief = _brief({})
    default = RunBrief(program="x").approval_policy
    assert default is None
    for cmd in ("execute", "tick"):
        assert _cli_run_brief(monkeypatch, tmp_path, cmd, brief).approval_policy is None
    assert _idle_run_brief(brief).approval_policy is None


def test_every_idle_field_reaches_run_through_shared_builder(monkeypatch, tmp_path):
    """SIMULATION E11: every brief-derived RunBrief field is identical on all three
    paths; the field-coverage lock fails when a new RunBrief field is not filled."""
    brief = _brief(
        {"risk_tier": " High ", "approval_policy": "plane"},
        use_cases=[UseCase(id="uc-1", actor="a", scenario="s", expected_outcome="o")],
        frozen_files=["a.py"],
        library_deliverable=True,
    )
    expected = RunBrief(
        program="prog-slug", use_cases=brief.use_cases, risk_tier="High",
        approval_policy="plane", frozen_files=["a.py"], library_deliverable=True,
    )
    assert run_brief_of(brief) == expected
    assert _idle_run_brief(brief) == expected
    for cmd in ("execute", "tick"):
        assert _cli_run_brief(monkeypatch, tmp_path, cmd, brief) == expected
    assert {
        k for k, v in expected.model_dump().items() if v not in (None, "", [], False)
    } == set(RunBrief.model_fields) - {
        "program_downstream", "declared_file_census", "declared_boundaries"}
