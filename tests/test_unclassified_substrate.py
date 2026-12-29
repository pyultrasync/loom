"""Unclassified-substrate-limit pause: failure text matching the limit/quota/usage
shape but NO pinned substrate marker is a RESOURCE pause, never a work failure.

SIMULATION E13 (CLI substrate limit) — the novel/unpinned limit-shape variant that
held loom's weekly-limit shape as work until #385.
"""
from __future__ import annotations

import pytest
from sqlmodel import Session

from loom.config import reset_config
from loom.core.events import EventLedger
from loom.core.failures import (
    SUBSTRATE_LIMIT_RULE,
    UNCLASSIFIED_SUBSTRATE_RULE,
    build_failure_record,
)
from loom.core.graph import GraphDeps
from loom.core.graph_main import main
from loom.plane.schemas import PlaneAPIError
from loom.resources import substrate_limit_marker, unclassified_substrate_shape
from loom.storage import Run, RunStatus, init_db, make_engine
from tests.fakes.plane import FakePlane

pytestmark = pytest.mark.unit


def test_shape_matches_unpinned_limit_quota_usage():
    """E13: limit/quota/usage text with NO pinned marker returns the shape token."""
    assert unclassified_substrate_shape("Usage limit reached for this account") == "limit"
    assert unclassified_substrate_shape("monthly quota exhausted") == "quota"
    assert unclassified_substrate_shape("API usage cap hit") == "usage"


def test_shape_returns_none_for_pinned_marker_empty_and_plain():
    """E13 degenerate: pinned-marker text, empty/None, and non-shape text -> None."""
    assert unclassified_substrate_shape("You've hit your weekly limit") is None
    assert substrate_limit_marker("You've hit your weekly limit") is not None
    assert unclassified_substrate_shape("") is None
    assert unclassified_substrate_shape(None) is None
    assert unclassified_substrate_shape("segfault at frame 3") is None


def test_build_record_unpinned_shape_classifies_resource_not_work():
    """E13: an unrecognized crash whose text matches the shape but no pin is RESOURCE
    under the unclassified rule (never work), flagging the hit + shape token."""
    rec = build_failure_record(run_id="r1", stage="wave_execute",
                               traceback_text="RuntimeError: usage limit exceeded",
                               provisioning={}, exc=RuntimeError("cli exited 1"))
    assert (rec.failure_class, rec.classifying_rule) == ("resource", UNCLASSIFIED_SUBSTRATE_RULE)
    assert rec.unclassified_substrate_hit is True
    assert rec.unclassified_shape == "limit"
    assert rec.substrate_marker_hit is False


def test_pinned_marker_still_takes_recognized_path_unchanged():
    """Regression: pinned-marker text keeps the recognized-substrate rule; the
    unclassified path never fires (marker wins)."""
    rec = build_failure_record(run_id="r1", stage="vp",
                               traceback_text="You've hit your session limit",
                               provisioning={}, exc=RuntimeError("cli exited 1"))
    assert (rec.failure_class, rec.classifying_rule) == ("resource", SUBSTRATE_LIMIT_RULE)
    assert rec.substrate_marker_hit is True
    assert rec.unclassified_substrate_hit is False


def test_typed_classification_wins_over_shape_no_false_pause():
    """Regression: a by-type classification (PlaneAPIError 429 'rate limit') keeps its
    transient verdict — the shape override only touches default:unrecognized work."""
    rec = build_failure_record(run_id="r1", stage="vp", traceback_text="",
                               provisioning={},
                               exc=PlaneAPIError(429, "rate limit exceeded"))
    assert rec.failure_class == "transient"
    assert rec.unclassified_substrate_hit is False


def test_plain_work_failure_unaffected():
    """Regression: a work crash with no limit/quota/usage shape stays work."""
    rec = build_failure_record(run_id="r1", stage="vp", traceback_text="boom",
                               provisioning={}, exc=ValueError("nope"))
    assert rec.failure_class == "work"
    assert rec.unclassified_substrate_hit is False


class _UnpinnedLimitAgent:
    """run_agent seam dying with unpinned limit-shape text as a plain exception."""

    def __call__(self, workspace, prompt, *, model, **kwargs):
        raise RuntimeError("usage limit reached; try again later")


def test_unpinned_limit_crash_is_held_resource_paused_never_failed(tmp_path, monkeypatch):
    """success_criteria #1/#2: a crash carrying an unpinned limit shape HOLDs the run
    (resource_paused + 'resource'), emits ONE run_paused_unclassified_substrate event
    carrying the shape + captured tail, and writes NO run failed / work_failure."""
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "ckpt.sqlite"))
    reset_config()
    try:
        engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
        init_db(engine)
        ledger = EventLedger(tmp_path / "events.jsonl", now=lambda: 111.0)
        deps = GraphDeps(plane=FakePlane(), engine=engine,
                         run_agent=_UnpinnedLimitAgent(), ledger=ledger,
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

        events = [e for e in ledger.read()
                  if e["kind"] == "run_paused_unclassified_substrate"]
        assert len(events) == 1
        detail = events[0]["detail"]
        assert detail["unclassified_substrate_hit"] is True
        assert detail["unclassified_shape"] == "limit"
        assert "usage limit reached" in detail["error_tail"]
        assert detail["failure_class"] == "resource"
        assert detail["classifying_rule"] == UNCLASSIFIED_SUBSTRATE_RULE
        assert [e for e in ledger.read() if e["kind"] == "work_failure"] == []
    finally:
        reset_config()
