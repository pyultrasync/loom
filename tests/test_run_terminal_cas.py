"""Hermetic unit tests for run-terminal-status-single-cas-writer.
SIMULATION lineage: E1 done-requires-evidence (terminal verdict is CAS-owned).
"""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from loom.config import reset_config
from loom.core.events import event_run_terminal_cas_yield
from loom.core.graph_main import _write_run, main
from loom.storage import RunStatus
from tests.test_graph_gates import FakeAgent, _make_deps, _run_row, _seed_run

pytestmark = pytest.mark.unit


def test_lower_stamp_cas_fails_and_leaves_verdict_intact(tmp_path):
    # Criterion 3: a lower-authority stamp over an already-written terminal verdict
    # CAS-fails, leaves the verdict intact, and emits exactly one typed yield event.
    deps, _p, _g, engine = _make_deps(tmp_path, FakeAgent([]))
    _seed_run(engine)
    _write_run(deps, "r1", status=RunStatus.done, clear_gate=True)
    assert _run_row(engine).status == RunStatus.done
    _write_run(deps, "r1", status=RunStatus.failed, failure_class="work")
    row = _run_row(engine)
    assert row.status == RunStatus.done
    assert row.failure_class is None
    yields = [e for e in deps.ledger.read() if e.get("kind") == event_run_terminal_cas_yield]
    assert len(yields) == 1
    assert yields[0]["detail"]["observed"] == "done"
    assert yields[0]["detail"]["attempted"] == "failed"


def test_two_terminal_writers_first_wins(tmp_path):
    # Criterion 2: two writers cannot both land a terminal status — second yields.
    deps, _p, _g, engine = _make_deps(tmp_path, FakeAgent([]))
    _seed_run(engine)
    _write_run(deps, "r1", status=RunStatus.failed, failure_class="work")
    _write_run(deps, "r1", status=RunStatus.done, clear_gate=True)
    assert _run_row(engine).status == RunStatus.failed
    assert len([e for e in deps.ledger.read() if e.get("kind") == event_run_terminal_cas_yield]) == 1


def test_first_terminal_write_from_running_lands(tmp_path):
    # A run observed non-terminal (running) accepts its typed verdict — CAS is a
    # guard, not a block, on the first writer (no yield event).
    deps, _p, _g, engine = _make_deps(tmp_path, FakeAgent([]))
    _seed_run(engine)
    _write_run(deps, "r1", status=RunStatus.done, clear_gate=True)
    assert _run_row(engine).status == RunStatus.done
    assert [e for e in deps.ledger.read() if e.get("kind") == event_run_terminal_cas_yield] == []


def test_non_terminal_write_is_unconditional(tmp_path):
    # Pauses are never CAS-guarded — a run still transitions to a paused state freely.
    deps, _p, _g, engine = _make_deps(tmp_path, FakeAgent([]))
    _seed_run(engine)
    _write_run(deps, "r1", status=RunStatus.resource_paused, pending_gate={"resume_after": 5.0})
    row = _run_row(engine)
    assert row.status == RunStatus.resource_paused
    assert row.pending_gate == {"resume_after": 5.0}


def test_completed_unverified_process_not_done(monkeypatch, tmp_path):
    # Criterion 4: a completed-but-unverified process (no ship, no satisfied verdict)
    # does NOT by itself produce a terminal done — terminal status is taken from the
    # typed verdict and written failed via the single CAS writer. Knob-off path.
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "ckpt.sqlite"))
    reset_config()
    try:
        fake_graph = MagicMock()
        monkeypatch.setattr("loom.core.graph_main.build_graph", lambda _deps: fake_graph)
        deps, _p, _g, engine = _make_deps(tmp_path, FakeAgent([]))
        _seed_run(engine)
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
