"""Hermetic unit tests for run-terminal-status-from-typed-outcome.
SIMULATION lineage: E1 done-requires-evidence.
"""
from __future__ import annotations

import dataclasses
import itertools
import json
import uuid
from unittest.mock import MagicMock

import pytest
from sqlmodel import Session, select

from loom.config import config, reset_config
from loom.core.events import event_relaunch_refused_unchanged, event_run_terminal_from_outcome
from loom.core.graph_main import _terminal_verdict_from_outcome, main
from loom.plan.execute_bindings import runner_launch
from loom.plan.work_relaunch import relaunch_after_first_work_failure
from loom.storage import Run, RunStatus
from tests.test_graph_gates import (
    REPO_URL,
    FakeAgent,
    _make_deps,
    _plan,
    _result,
    _roadmap_json,
    _run_row,
    _seed_run,
)
from tests.test_satisfied_probe_gate import _seed_program_project

pytestmark = pytest.mark.unit

_PLANS_ONE = [{"slug": "p1"}]
_RESULT_ONE_PLAN = {"roadmap": {"plans": _PLANS_ONE}, "shipped": [], "failed_plans": [], "parked": {}}


# ---------------------------------------------------------------------------
# Pure-function matrix on _terminal_verdict_from_outcome
# ---------------------------------------------------------------------------

def test_shipped_is_done():
    assert _terminal_verdict_from_outcome({"shipped": ["p1"]}, [], program_context=False) == ("done", None, None)


def test_satisfied_passed_is_done():
    result = {"roadmap": {"plans": [{"slug": "p1"}]}}
    events = [{"kind": "satisfied_verdict", "run_id": "r1", "detail": {"decision": "passed"}}]
    assert _terminal_verdict_from_outcome(result, events, program_context=False) == ("done", None, None)


def test_satisfied_refused_is_failed():
    result = {"roadmap": {"plans": [{"slug": "p1"}]}}
    events = [
        {"kind": "satisfied_verdict", "detail": {"decision": "refused"}},
        {"kind": "work_failure", "detail": {"failure_class": "work", "error": "satisfied_refused_red"}},
    ]
    assert _terminal_verdict_from_outcome(result, events, program_context=False) == (
        "failed", "work", "satisfied_refused_red"
    )


def test_satisfied_unverified_is_failed():
    result = {"roadmap": {"plans": [{"slug": "p1"}]}}
    events = [
        {"kind": "satisfied_verdict", "detail": {"decision": "unmapped"}},
        {"kind": "satisfied_unverified", "detail": {}},
    ]
    assert _terminal_verdict_from_outcome(result, events, program_context=False) == (
        "failed", "work", "satisfied_unverified"
    )


def test_adhoc_empty_roadmap_is_done():
    result = {"roadmap": {"plans": []}}
    assert _terminal_verdict_from_outcome(result, [], program_context=False) == ("done", None, None)


def test_program_context_empty_roadmap_is_failed():
    result = {"roadmap": {"plans": []}}
    events = [{"kind": "work_failure", "detail": {"failure_class": "work", "error": "boom"}}]
    assert _terminal_verdict_from_outcome(result, events, program_context=True) == ("failed", "work", "boom")


def test_newest_event_wins():
    result = {"roadmap": {"plans": _PLANS_ONE}}
    events = [
        {"kind": "work_failure", "detail": {"failure_class": "work", "error": "boom"}},
        {"kind": "run_gate_failed", "detail": {"failure_class": "work", "reason": "gate"}},
    ]
    assert _terminal_verdict_from_outcome(result, events, program_context=False) == ("failed", "work", "gate")


def test_unknown_failure_class_clamps_to_work():
    result = {"roadmap": {"plans": _PLANS_ONE}}
    events = [{"kind": "park_refused", "detail": {"failure_class": "bogus"}}]
    assert _terminal_verdict_from_outcome(result, events, program_context=False) == ("failed", "work", "park_refused")


def test_no_events_no_success_is_failed():
    result = {"roadmap": {"plans": [{"slug": "p1"}]}}
    assert _terminal_verdict_from_outcome(result, [], program_context=False) == (
        "failed", "work", "no ship and no verified satisfied claim"
    )


# ---------------------------------------------------------------------------
# Integration tests on main() with knob ON
# ---------------------------------------------------------------------------

def _knob_on_deps(monkeypatch, tmp_path):
    """Leave TERMINAL_STATUS_FROM_OUTCOME unset (default-on), reset config, build deps.
    Returns (fake_graph, deps, engine)."""
    monkeypatch.delenv("TERMINAL_STATUS_FROM_OUTCOME", raising=False)
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "ckpt.sqlite"))
    reset_config()
    fake_graph = MagicMock()
    monkeypatch.setattr("loom.core.graph_main.build_graph", lambda _deps: fake_graph)
    deps, _, _, engine = _make_deps(tmp_path, FakeAgent([]))
    _seed_run(engine)
    return fake_graph, deps, engine


def test_failure_event_no_success_writes_failed_with_class_and_event(monkeypatch, tmp_path):
    fake_graph, deps, engine = _knob_on_deps(monkeypatch, tmp_path)
    try:
        deps.ledger.append(kind="work_failure", run_id="r1", detail={"failure_class": "work", "error": "boom"})
        fake_graph.invoke.return_value = {
            "roadmap": {"plans": [{"slug": "p1", "allowed_files": ["a.py"]}]},
            "shipped": [], "failed_plans": [], "parked": {},
        }
        rc = main(["--run", "r1"], deps=deps)
        assert rc == 1
        row = _run_row(engine)
        assert row.status == RunStatus.failed
        assert row.failure_class == "work"
        terminal_records = [
            e for e in deps.ledger.read()
            if e.get("kind") == event_run_terminal_from_outcome
        ]
        assert len(terminal_records) == 1
        assert terminal_records[0]["detail"]["failure_class"] == "work"
        assert terminal_records[0]["detail"]["reason"]
    finally:
        reset_config()


def test_shipped_writes_done_through_fallthrough(monkeypatch, tmp_path):
    fake_graph, deps, engine = _knob_on_deps(monkeypatch, tmp_path)
    try:
        fake_graph.invoke.return_value = {
            "roadmap": {"plans": [{"slug": "p1"}]},
            "shipped": ["p1"], "failed_plans": [], "parked": {},
        }
        rc = main(["--run", "r1"], deps=deps)
        assert rc == 0
        assert _run_row(engine).status == RunStatus.done
        terminal_records = [
            e for e in deps.ledger.read()
            if e.get("kind") == event_run_terminal_from_outcome
        ]
        assert len(terminal_records) == 0
    finally:
        reset_config()


def test_satisfied_passed_writes_done(monkeypatch, tmp_path):
    fake_graph, deps, engine = _knob_on_deps(monkeypatch, tmp_path)
    try:
        deps.ledger.append(kind="satisfied_verdict", run_id="r1", plan_slug="p1",
                           detail={"decision": "passed"})
        fake_graph.invoke.return_value = {
            "roadmap": {"plans": [{"slug": "p1", "satisfied_reason": "x"}]},
            "shipped": [], "failed_plans": [], "parked": {},
        }
        rc = main(["--run", "r1"], deps=deps)
        assert rc == 0
        assert _run_row(engine).status == RunStatus.done
    finally:
        reset_config()


def test_no_success_no_events_not_done(monkeypatch, tmp_path):
    fake_graph, deps, engine = _knob_on_deps(monkeypatch, tmp_path)
    try:
        fake_graph.invoke.return_value = {
            "roadmap": {"plans": [{"slug": "p1"}]},
            "shipped": [], "failed_plans": [], "parked": {},
        }
        fake_graph.get_state.side_effect = Exception("no ckpt")
        rc = main(["--run", "r1"], deps=deps)
        assert rc == 1
        row = _run_row(engine)
        assert row.status == RunStatus.failed
        assert row.status != RunStatus.done
    finally:
        reset_config()


# ---------------------------------------------------------------------------
# Knob-OFF inertness lock
# ---------------------------------------------------------------------------

def test_knob_default_on(monkeypatch):
    """E1: TERMINAL_STATUS_FROM_OUTCOME unset or blank reads on; only an explicit off
    word reads off; no longer an off-by-default switch."""
    monkeypatch.delenv("TERMINAL_STATUS_FROM_OUTCOME", raising=False)
    reset_config()
    try:
        from loom import switch_registry
        from loom.bool_settings import unrecognized_bool_settings
        from loom.config import config
        assert config().terminal_status_from_outcome is True
        monkeypatch.setenv("TERMINAL_STATUS_FROM_OUTCOME", "")
        reset_config()
        assert config().terminal_status_from_outcome is True
        for word in ("false", "0", "no", "off", " OFF "):
            monkeypatch.setenv("TERMINAL_STATUS_FROM_OUTCOME", word)
            reset_config()
            assert config().terminal_status_from_outcome is False, word
        assert unrecognized_bool_settings({"TERMINAL_STATUS_FROM_OUTCOME": "off"}) == []
        assert "TERMINAL_STATUS_FROM_OUTCOME" not in switch_registry.SWITCH_REGISTRY
    finally:
        reset_config()


def test_knob_off_parked_only_still_done(monkeypatch, tmp_path):
    """E1 regression-lock: TERMINAL_STATUS_FROM_OUTCOME=false keeps the earlier
    evidence-gate status (a parked-only run is done)."""
    monkeypatch.setenv("TERMINAL_STATUS_FROM_OUTCOME", "false")
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "ckpt.sqlite"))
    reset_config()
    try:
        fake_graph = MagicMock()
        monkeypatch.setattr("loom.core.graph_main.build_graph", lambda _deps: fake_graph)
        deps, _, _, engine = _make_deps(tmp_path, FakeAgent([]))
        _seed_run(engine)
        fake_graph.invoke.return_value = {
            "roadmap": {"plans": [{"slug": "p1"}]},
            "shipped": [], "failed_plans": [], "parked": {"p1": {}},
        }
        rc = main(["--run", "r1"], deps=deps)
        assert rc == 0
        assert _run_row(engine).status == RunStatus.done
    finally:
        reset_config()


# ---------------------------------------------------------------------------
# Real-graph harness: real build_graph, real main(), real ledger; only the
# agent and the external seams are faked.
# ---------------------------------------------------------------------------

@pytest.fixture
def real_graph(tmp_path, monkeypatch):
    """Default settings for the real graph, with ship approval automatic."""
    for name in ("TERMINAL_STATUS_FROM_OUTCOME", "RELAUNCH_PRIOR_FAILURE",
                 "PROGRAM_WORK_FAILURE_RELAUNCH", "REFUSE_UNCHANGED_RELAUNCH"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "ckpt.sqlite"))
    monkeypatch.setenv("SHIP_APPROVAL", "auto")
    monkeypatch.setattr("loom.core.graph.provision_locked_env", lambda *_a, **_k: None)
    reset_config()
    yield monkeypatch
    reset_config()


def _program_deps(tmp_path, agent, **seams):
    """_make_deps for a run of program prog-1; returns (deps, plane, gh, engine)."""
    deps, plane, gh, engine = _make_deps(tmp_path, agent)
    _seed_program_project(plane, "prog-1")
    deps = dataclasses.replace(deps, workspace_changed=lambda path, base: True, **seams)
    return deps, plane, gh, engine


def _records(deps, run_id="r1"):
    """The detail of every run_failure ledger row of the run."""
    return [e["detail"] for e in deps.ledger.read()
            if e.get("kind") == "run_failure" and e.get("run_id") == run_id]


def _refuse_gate2(workspace, contract):
    return (1, f"BOUNDARY breach in {contract['slug']}")


class _HighReviewAgent(FakeAgent):
    """The escalation reviewer always reports one HIGH finding."""

    def __call__(self, workspace, prompt, *, model, **kwargs):
        if model == config().reviewer_escalation_model:
            return _result(json.dumps({"findings": [
                {"severity": "HIGH", "file": "a.py", "claim": "c", "scenario": "s"}]}))
        return super().__call__(workspace, prompt, model=model, **kwargs)


def _one_plan_script():
    return [_roadmap_json(_plan("p1", ["a.py"]))]


def _fail_ci(gh, slug):
    """Every sha the fake workspace of this plan can push has a failed check."""
    for n in range(1, 8):
        gh.set_checks(f"sha-{slug}-{n}", ("completed", "failure"))


@pytest.mark.parametrize(("agent_cls", "seams", "red_ci", "token"), [
    pytest.param(FakeAgent, {"run_gate2": _refuse_gate2}, False, "gate2_refused", id="gate"),
    pytest.param(_HighReviewAgent, {}, False, "red_review_high_persists", id="drift"),
    pytest.param(FakeAgent, {}, True, "ship_work_failure", id="red_ci"),
])
@pytest.mark.usefixtures("real_graph")
def test_work_rejection_leaves_one_record(tmp_path, agent_cls, seams, red_ci, token):
    deps, _, gh, engine = _program_deps(tmp_path, agent_cls(_one_plan_script()), **seams)
    if red_ci:
        _fail_ci(gh, "p1")
    _seed_run(engine, program_id="prog-1")

    assert main(["--run", "r1"], deps=deps) == 1

    [record] = _records(deps)
    assert record["failure_class"] == _run_row(engine).failure_class == "work"
    assert record["stage"] == "graph_complete"
    assert record["error_tail"].endswith(f"p1: {token}")
    # record_failure adds a run-level row without a slug; the plan's own row is the source.
    [error] = [e["detail"]["error"] for e in deps.ledger.read()
               if e.get("kind") == "work_failure" and e.get("plan_slug") == "p1"]
    assert error
    assert error in record["error_tail"]


@pytest.mark.usefixtures("real_graph")
def test_record_names_every_failed_plan(tmp_path):
    """The per-plan summary survives the error cap even after a long gate report."""
    def _refuse_p1(_workspace, contract):
        return (1, "x" * 6000) if contract["slug"] == "p1" else (0, "")

    agent = FakeAgent([_roadmap_json(_plan("p1", ["a.py"]), _plan("p2", ["b.py"]))])
    deps, _, gh, engine = _program_deps(tmp_path, agent, run_gate2=_refuse_p1)
    _fail_ci(gh, "p2")
    _seed_run(engine, program_id="prog-1")

    assert main(["--run", "r1"], deps=deps) == 1

    [record] = _records(deps)
    assert record["error_truncated"] is True
    assert record["error_tail"].endswith("p1: gate2_refused; p2: ship_work_failure")
    assert record["failure_class"] == _run_row(engine).failure_class


@pytest.mark.usefixtures("real_graph")
def test_program_empty_roadmap_leaves_one_record(tmp_path):
    deps, _, _, engine = _program_deps(tmp_path, FakeAgent([_roadmap_json()]))
    _seed_run(engine, program_id="prog-1")

    assert main(["--run", "r1"], deps=deps) == 1

    [record] = _records(deps)
    assert record["error_tail"] == "empty roadmap: vacuous no-op on a program issue"
    assert record["failure_class"] == _run_row(engine).failure_class


def test_other_endings_record_as_before(tmp_path, real_graph):
    """Crash keeps its own single record; paused, done and ad hoc endings leave none."""
    def _end(name, script, *, program_id="prog-1", **seams):
        root = tmp_path / name
        root.mkdir()
        real_graph.setenv("GRAPH_CHECKPOINT_PATH", str(root / "state" / "ckpt.sqlite"))
        reset_config()
        deps, _, _, engine = _program_deps(root, FakeAgent(script), **seams)
        _seed_run(engine, program_id=program_id)
        main(["--run", "r1"], deps=deps)
        return _run_row(engine).status, _records(deps)

    status, records = _end("crash", [ValueError("boom")])
    assert status == RunStatus.failed
    assert [r["classifying_rule"] for r in records] == ["default:unrecognized"]

    assert _end("done", _one_plan_script()) == (RunStatus.done, [])
    assert _end("adhoc", _one_plan_script(), program_id=None,
                run_gate2=_refuse_gate2) == (RunStatus.failed, [])

    real_graph.setenv("SHIP_APPROVAL", "manual")
    assert _end("paused", _one_plan_script()) == (RunStatus.awaiting_approval, [])


def test_gate_rejected_run_relaunches_once_then_refuses(tmp_path, real_graph):
    """The record written at the end of a real run feeds the one relaunch, and two
    equal records refuse the third unchanged launch."""
    ticks = itertools.count(1)

    def clock():
        return float(next(ticks))

    deps, _, _, engine = _program_deps(
        tmp_path, FakeAgent(_one_plan_script() * 2), run_gate2=_refuse_gate2, now=clock)

    def _create_run(engine, _runner, *, user_id, repo_url, need, now, program_id,
                    plane_issue_id, brief):
        assert brief is None
        run_id = uuid.uuid4().hex
        with Session(engine) as session:
            session.add(Run(run_id=run_id, user_id=user_id, repo_url=repo_url, need=need,
                            program_id=program_id, plane_issue_id=plane_issue_id,
                            status=RunStatus.running, created_ts=now()))
            session.commit()
        main(["--run", run_id], deps=deps)
        return run_id

    def _run_ids():
        with Session(engine) as session:
            return list(session.exec(select(Run.run_id).order_by(Run.created_ts)).all())

    launch = runner_launch(
        engine, None, user_id="u1", repo_url=REPO_URL, now=clock, program_id="prog-1",
        create_run=_create_run, prior_failure_ledger=deps.ledger,
        sleep=lambda _s: None, emit_prefix=lambda _repo_id: None)
    issue = ("issue-1", "Build p1", "<p>do p1</p>")

    first = launch(*issue)
    assert first.success is False
    assert _run_ids() == [first.run_id]
    assert len(_records(deps, first.run_id)) == 1

    real_graph.setenv("RELAUNCH_PRIOR_FAILURE", "true")
    real_graph.setenv("PROGRAM_WORK_FAILURE_RELAUNCH", "true")
    reset_config()

    def _relaunch(outcome):
        return relaunch_after_first_work_failure(
            engine, "prog-1", *issue, outcome, launch, deps.ledger)

    second = _relaunch(first)
    assert second.success is False
    assert _run_ids() == [first.run_id, second.run_id]
    need = _run_row(engine, second.run_id).need
    assert "p1: gate2_refused" in need
    assert "BOUNDARY breach in p1" in need
    assert len(_records(deps, second.run_id)) == 1

    assert _relaunch(second) is second
    assert _run_ids() == [first.run_id, second.run_id]

    third = launch(*issue)
    assert (third.run_id, third.success) == ("", False)
    [refusal] = [e for e in deps.ledger.read()
                 if e.get("kind") == event_relaunch_refused_unchanged]
    assert refusal["detail"]["prior_run_ids"] == [first.run_id, second.run_id]
    assert _run_ids() == [first.run_id, second.run_id]
