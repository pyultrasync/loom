"""Done-evidence gate: discriminator matrix for _completion_has_evidence + vacuous-completion main() path. SIMULATION: E1 (empty roadmap → done no-op), battery 0/6 red (non-empty roadmap resolving nothing → failed). Hermetic: dict literals for pure-function tests; monkeypatched fake graph for the main() path. """

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from sqlmodel import Session

from loom.core.graph_main import _completion_has_evidence, _terminal_evidence, main
from loom.storage import Run, RunStatus
from tests.test_graph_gates import FakeAgent, _make_deps, _run_row, _seed_run

pytestmark = pytest.mark.unit


# ── Pure-function discriminator matrix ───────────────────────────────────────


def test_empty_roadmap_is_evidence():
    """E1 no-op: empty roadmap is the VP's deliberate done."""
    result = {"roadmap": {"plans": []}}
    assert _completion_has_evidence(result) is True


def test_shipped_plan_is_evidence():
    result = {
        "roadmap": {"plans": [{"slug": "p1", "allowed_files": ["a.py"]}]},
        "shipped": ["p1"],
        "failed_plans": [],
        "parked": {},
    }
    assert _completion_has_evidence(result) is True


def test_failed_plan_is_evidence():
    """F-B28-3: failed_plans counts as typed terminal evidence."""
    result = {
        "roadmap": {"plans": [{"slug": "p1", "allowed_files": ["a.py"]}]},
        "shipped": [],
        "failed_plans": ["p1"],
        "parked": {},
    }
    assert _completion_has_evidence(result) is True


def test_parked_plan_is_evidence():
    result = {
        "roadmap": {"plans": [{"slug": "p1", "allowed_files": ["a.py"]}]},
        "shipped": [],
        "failed_plans": [],
        "parked": {"p1": {}},
    }
    assert _completion_has_evidence(result) is True


def test_satisfied_reason_in_plan_is_evidence():
    result = {
        "roadmap": {"plans": [{"slug": "p1", "satisfied_reason": "x"}]},
        "shipped": [],
        "failed_plans": [],
        "parked": {},
    }
    assert _completion_has_evidence(result) is True


def test_nonempty_roadmap_no_resolution_is_not_evidence():
    """Battery 0/6 red: non-empty roadmap resolving nothing is the vacuous defect."""
    result = {
        "roadmap": {"plans": [{"slug": "p1", "allowed_files": ["a.py"]}]},
        "shipped": [],
        "failed_plans": [],
        "parked": {},
    }
    assert _completion_has_evidence(result) is False


# ── _terminal_evidence ────────────────────────────────────────────────────────


def test_terminal_evidence_for_vacuous_case():
    result = {
        "roadmap": {"plans": [{"slug": "p1", "allowed_files": ["a.py"]}]},
        "shipped": [],
        "failed_plans": [],
        "parked": {},
    }
    assert _terminal_evidence(result) == {
        "shipped": [],
        "failed_plans": [],
        "parked": [],
        "roadmap_plan_count": 1,
    }


# ── main() vacuous-completion path ────────────────────────────────────────────


def test_vacuous_completion_writes_failed_work_with_evidence(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "ckpt.sqlite"))
    monkeypatch.setenv("TERMINAL_STATUS_FROM_OUTCOME", "false")
    from loom.config import reset_config
    reset_config()

    fake_graph = MagicMock()
    vacuous_result = {
        "roadmap": {"plans": [{"slug": "p1", "allowed_files": ["a.py"]}]},
        "shipped": [],
        "failed_plans": [],
        "parked": {},
    }
    fake_graph.invoke.return_value = vacuous_result
    fake_graph.get_state.side_effect = Exception("no checkpoint")
    monkeypatch.setattr("loom.core.graph_main.build_graph", lambda deps: fake_graph)

    deps, _, _, engine = _make_deps(tmp_path, FakeAgent([]))
    _seed_run(engine)

    rc = main(["--run", "r1"], deps=deps)
    assert rc == 1

    run = _run_row(engine)
    assert run.status == RunStatus.failed
    assert run.failure_class == "work"

    records = deps.ledger.read()

    run_fails = [r for r in records if r.get("kind") == "run_failure"]
    assert len(run_fails) == 1
    detail = run_fails[0]["detail"]
    assert detail["failure_class"] == "work"
    assert detail["provisioning"]["terminal_state"]["roadmap_plan_count"] == 1
    assert detail["provisioning"]["terminal_state"]["shipped"] == []

    work_fails = [r for r in records if r.get("kind") == "work_failure"]
    assert len(work_fails) == 1

    from loom.config import reset_config as _rc
    _rc()


def test_empty_roadmap_program_context_is_not_evidence():
    """Program run + empty roadmap is a vacuous no-op, not the E1 done no-op."""
    result = {"roadmap": {"need": "build", "plans": []}}
    assert _completion_has_evidence(result, program_context=True) is False
    assert _completion_has_evidence(result, program_context=False) is True


def test_program_empty_roadmap_fails_work_with_vp_evidence(tmp_path, monkeypatch):
    """Run f63fda68: a program run whose VP emits an EMPTY roadmap concludes
    FAILED work-class ('vacuous no-op on a program issue'), never done."""
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "ckpt.sqlite"))
    monkeypatch.setenv("TERMINAL_STATUS_FROM_OUTCOME", "false")
    from loom.config import reset_config
    reset_config()

    fake_graph = MagicMock()
    fake_graph.invoke.return_value = {"roadmap": {"need": "build", "plans": []}}
    fake_graph.get_state.side_effect = Exception("no checkpoint")
    monkeypatch.setattr("loom.core.graph_main.build_graph", lambda deps: fake_graph)

    deps, _, _, engine = _make_deps(tmp_path, FakeAgent([]))
    _seed_run(engine)
    with Session(engine) as session:
        row = session.get(Run, "r1")
        row.program_id = "prog-1"
        session.add(row)
        session.commit()

    rc = main(["--run", "r1"], deps=deps)
    assert rc == 1

    run = _run_row(engine)
    assert run.status == RunStatus.failed
    assert run.failure_class == "work"

    records = deps.ledger.read()
    run_fails = [r for r in records if r.get("kind") == "run_failure"]
    assert len(run_fails) == 1
    assert run_fails[0]["detail"]["provisioning"]["vp_final"]["plans"] == []

    work_fails = [r for r in records if r.get("kind") == "work_failure"]
    assert len(work_fails) == 1
    assert work_fails[0]["detail"]["error"] == "vacuous no-op on a program issue"

    from loom.config import reset_config as _rc
    _rc()


def test_adhoc_empty_roadmap_done_unchanged(tmp_path, monkeypatch):
    """E1 ad-hoc: no program_id and no brief + empty roadmap keeps the done no-op."""
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "ckpt.sqlite"))
    from loom.config import reset_config
    reset_config()

    fake_graph = MagicMock()
    fake_graph.invoke.return_value = {"roadmap": {"need": "build", "plans": []}}
    monkeypatch.setattr("loom.core.graph_main.build_graph", lambda deps: fake_graph)

    deps, _, _, engine = _make_deps(tmp_path, FakeAgent([]))
    _seed_run(engine)

    rc = main(["--run", "r1"], deps=deps)
    assert rc == 0

    run = _run_row(engine)
    assert run.status == RunStatus.done

    from loom.config import reset_config as _rc
    _rc()


# ── gate-failure terminal path (run-gate-failure-records-failed) ───────────────


def test_gate_failed_terminal_true_for_failed_only():
    """Plans resolved ONLY to failures (no ship, no satisfied) is gate-failed."""
    from loom.core.graph_main import _gate_failed_terminal
    result = {"roadmap": {"plans": [{"slug": "p1", "allowed_files": ["a.py"]}]},
              "shipped": [], "failed_plans": ["p1"], "parked": {}}
    assert _gate_failed_terminal(result) is True


def test_gate_failed_terminal_false_when_shipped():
    """A partial ship (some shipped, some failed) is NOT gate-failed → stays done."""
    from loom.core.graph_main import _gate_failed_terminal
    result = {"roadmap": {"plans": [{"slug": "p1"}, {"slug": "p2"}]},
              "shipped": ["p1"], "failed_plans": ["p2"]}
    assert _gate_failed_terminal(result) is False


def test_gate_failed_terminal_false_when_satisfied():
    """A satisfied verdict is real resolution → not gate-failed."""
    from loom.core.graph_main import _gate_failed_terminal
    result = {"roadmap": {"plans": [{"slug": "p1", "satisfied_reason": "x"}]},
              "shipped": [], "failed_plans": ["p2"]}
    assert _gate_failed_terminal(result) is False


def test_gate_failed_run_writes_failed_with_class_and_typed_event(tmp_path, monkeypatch):
    """A gate-failed completion is recorded failed (not done) with a non-empty
    taxonomy failure class, and emits the typed run_gate_failed event carrying the
    class + terminal evidence."""
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "ckpt.sqlite"))
    monkeypatch.setenv("TERMINAL_STATUS_FROM_OUTCOME", "false")
    from loom.config import reset_config
    reset_config()

    from loom.core.events import FAILURE_CLASSES, event_run_gate_failed

    fake_graph = MagicMock()
    fake_graph.invoke.return_value = {
        "roadmap": {"plans": [{"slug": "p1", "allowed_files": ["a.py"]}]},
        "shipped": [], "failed_plans": ["p1"], "parked": {}}
    fake_graph.get_state.side_effect = Exception("no checkpoint")
    monkeypatch.setattr("loom.core.graph_main.build_graph", lambda deps: fake_graph)

    deps, _, _, engine = _make_deps(tmp_path, FakeAgent([]))
    _seed_run(engine)

    rc = main(["--run", "r1"], deps=deps)
    assert rc == 1

    run = _run_row(engine)
    assert run.status == RunStatus.failed
    assert run.status != RunStatus.done
    assert run.failure_class in FAILURE_CLASSES

    records = deps.ledger.read()
    gate_events = [r for r in records if r.get("kind") == event_run_gate_failed]
    assert len(gate_events) == 1
    detail = gate_events[0]["detail"]
    assert detail["failure_class"] == run.failure_class
    assert detail["failed_plans"] == ["p1"]
    assert detail["terminal_state"]["failed_plans"] == ["p1"]

    run_fails = [r for r in records if r.get("kind") == "run_failure"]
    assert len(run_fails) == 1
    assert run_fails[0]["detail"]["failure_class"] == run.failure_class

    work_fails = [r for r in records if r.get("kind") == "work_failure"]
    assert len(work_fails) == 1

    from loom.config import reset_config as _rc
    _rc()


def test_partial_ship_with_failed_plan_still_done(tmp_path, monkeypatch):
    """Regression guard: a shipped PR alongside a failed plan keeps the run done."""
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "ckpt.sqlite"))
    from loom.config import reset_config
    reset_config()

    fake_graph = MagicMock()
    fake_graph.invoke.return_value = {
        "roadmap": {"plans": [{"slug": "p1"}, {"slug": "p2"}]},
        "shipped": ["p1"], "failed_plans": ["p2"], "parked": {}}
    monkeypatch.setattr("loom.core.graph_main.build_graph", lambda deps: fake_graph)

    deps, _, _, engine = _make_deps(tmp_path, FakeAgent([]))
    _seed_run(engine)

    rc = main(["--run", "r1"], deps=deps)
    assert rc == 0
    assert _run_row(engine).status == RunStatus.done

    from loom.config import reset_config as _rc
    _rc()
