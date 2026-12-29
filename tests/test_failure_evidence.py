"""B60 durable failure-evidence record on every run-terminal failure.

SIMULATION E14 (environment/work terminal disposition) + motivating run
f7ff6f26 (failed 'work', pause_state={}, no events, no workspace). Hermetic:
tmp engine, FakePlane, an injected run_agent that RAISES — no network/subprocess.
"""
from __future__ import annotations

import pytest
from sqlmodel import Session

from loom.config import reset_config
from loom.core.events import EventLedger
from loom.core.failures import (
    ERROR_TAIL_CHARS,
    SUBSTRATE_LIMIT_RULE,
    FailureRecord,
    build_failure_record,
    error_tail,
)
from loom.core.graph import GraphDeps
from loom.core.graph_main import main
from loom.core.transports import AgentResult
from loom.storage import Run, RunStatus, init_db, make_engine
from tests.fakes.plane import FakePlane

pytestmark = pytest.mark.unit


def test_error_tail_preserves_last_4000_and_marks_truncation():
    """E14: a long traceback keeps its last 4000 chars verbatim + a marker."""
    text = "".join(f"line{i}\n" for i in range(5000))
    tail, truncated = error_tail(text)
    assert truncated is True
    assert len(tail) >= ERROR_TAIL_CHARS
    assert text[-ERROR_TAIL_CHARS:] in tail
    assert "truncated" in tail


def test_error_tail_short_input_verbatim_untruncated():
    """E14: a short error is stored verbatim, not marked truncated."""
    assert error_tail("boom") == ("boom", False)


def test_build_record_carries_class_and_rule_from_classifier():
    """E14: class + rule name come from the ONE classifier, typed on the record."""
    rec = build_failure_record(run_id="r1", stage="vp", traceback_text="x",
                               provisioning={}, exc=ValueError("nope"))
    assert isinstance(rec, FailureRecord)
    assert rec.failure_class == "work"
    assert rec.classifying_rule == "default:unrecognized"


def test_work_class_record_carries_verbatim_gate_output_tail():
    """success_criteria #3: a work failure whose source is gate output keeps the
    verbatim gate-output tail."""
    gate_output = "GATE FAIL\n" + "x" * 6000
    rec = build_failure_record(run_id="r1", stage="wave_gate",
                               traceback_text=gate_output, provisioning={},
                               exc=ValueError("gate rejected"))
    assert rec.failure_class == "work"
    assert rec.error_truncated is True
    assert gate_output[-ERROR_TAIL_CHARS:] in rec.error_tail


class _RaisingAgent:
    """run_agent seam that raises at the first (VP) call — early death."""

    def __call__(self, workspace, prompt, *, model, **kwargs) -> AgentResult:
        raise ValueError("boom at vp")


def test_terminal_failure_writes_run_failure_record_even_with_no_events(
        tmp_path, monkeypatch):
    """success_criteria #4 + run f7ff6f26: an early death (VP raises before any
    Plane write / workspace) still writes ONE durable run_failure record;
    pause_state stays {}."""
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "ckpt.sqlite"))
    reset_config()
    try:
        engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
        init_db(engine)
        ledger = EventLedger(tmp_path / "events.jsonl", now=lambda: 111.0)
        deps = GraphDeps(plane=FakePlane(), engine=engine,
                         run_agent=_RaisingAgent(), ledger=ledger,
                         sleep=lambda s: None, monotonic=lambda: 1.0,
                         now=lambda: 1000.0)
        with Session(engine) as session:
            session.add(Run(run_id="r1", user_id="u1", need="build",
                            repo_url="https://github.com/acme/demo",
                            status=RunStatus.running))
            session.commit()

        assert main(["--run", "r1"], deps=deps) == 1

        with Session(engine) as session:
            run = session.get(Run, "r1")
        assert run.status == RunStatus.failed
        assert run.failure_class == "work"
        assert run.pause_state == {}

        records = [r for r in ledger.read() if r["kind"] == "run_failure"]
        assert len(records) == 1
        detail = records[0]["detail"]
        assert detail["run_id"] == "r1"
        assert detail["failure_class"] == "work"
        assert detail["classifying_rule"] == "default:unrecognized"
        assert "boom at vp" in detail["error_tail"]
        assert "stage" in detail and "provisioning" in detail
    finally:
        reset_config()


# Captured CLI sample (loom.resources pin; tests/test_reconciler_substrate_repause.py).
WEEKLY_LIMIT_TEXT = "You've hit your weekly limit · resets 3pm (America/Toronto)"


def test_substrate_marker_decided_on_untruncated_text_classifies_resource():
    """The weekly-limit marker sits ABOVE the kept 4000-char tail: the record still
    flags substrate_marker_hit (decided before truncation), stores the matched marker
    text, and classifies RESOURCE — never work — under the substrate-limit rule."""
    text = f"RuntimeError: {WEEKLY_LIMIT_TEXT}\n" + "".join(f"frame {i}\n" for i in range(2000))
    rec = build_failure_record(run_id="r1", stage="wave_execute", traceback_text=text,
                               provisioning={}, exc=RuntimeError("cli exited 1"))
    assert rec.error_truncated is True
    assert "weekly limit" not in rec.error_tail          # the tail lost the marker...
    assert rec.substrate_marker_hit is True               # ...the record did not
    assert rec.substrate_marker == "you've hit your weekly limit"
    assert (rec.failure_class, rec.classifying_rule) == ("resource", SUBSTRATE_LIMIT_RULE)


def test_no_marker_leaves_record_untouched():
    """Non-marker text ("rate limit") keeps the classifier's verdict and no hit."""
    rec = build_failure_record(run_id="r1", stage="vp", traceback_text="rate limit hit",
                               provisioning={}, exc=ValueError("nope"))
    assert rec.substrate_marker_hit is False and rec.substrate_marker is None
    assert rec.failure_class == "work"


class _WeeklyLimitAgent:
    """run_agent seam that dies with the captured weekly-limit text as a plain
    exception (not ResourceUnavailableError) — the misclassification shape."""

    def __call__(self, workspace, prompt, *, model, **kwargs) -> AgentResult:
        raise RuntimeError(WEEKLY_LIMIT_TEXT)


def test_weekly_limit_crash_is_held_resource_paused_never_failed_work(
        tmp_path, monkeypatch):
    """A crash carrying the pinned substrate-limit text is a RESOURCE hold:
    resource_paused + failure_class 'resource' + parsed resume_after, one
    run_failure record carrying substrate_marker_hit — never RunStatus.failed/work
    (the reconciler repause pass then has nothing to repair)."""
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "ckpt.sqlite"))
    reset_config()
    try:
        engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
        init_db(engine)
        ledger = EventLedger(tmp_path / "events.jsonl", now=lambda: 111.0)
        deps = GraphDeps(plane=FakePlane(), engine=engine,
                         run_agent=_WeeklyLimitAgent(), ledger=ledger,
                         sleep=lambda s: None, monotonic=lambda: 1.0,
                         now=lambda: 1000.0)
        with Session(engine) as session:
            session.add(Run(run_id="r1", user_id="u1", need="build",
                            repo_url="https://github.com/acme/demo",
                            status=RunStatus.running))
            session.commit()

        assert main(["--run", "r1"], deps=deps) == 0

        with Session(engine) as session:
            run = session.get(Run, "r1")
        assert run.status == RunStatus.resource_paused
        assert run.failure_class == "resource"
        assert run.pending_gate["resume_after"] is not None

        records = [r for r in ledger.read() if r["kind"] == "run_failure"]
        assert len(records) == 1
        detail = records[0]["detail"]
        assert detail["substrate_marker_hit"] is True
        assert detail["substrate_marker"] == "you've hit your weekly limit"
        assert detail["failure_class"] == "resource"
        assert detail["classifying_rule"] == SUBSTRATE_LIMIT_RULE
        assert [r for r in ledger.read() if r["kind"] == "work_failure"] == []
    finally:
        reset_config()
