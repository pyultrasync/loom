"""Unit tests for the held-program staleness report (loom/programs/read_model.py).

SIMULATION matrix: held-program-staleness-report — a HELD program appears with its
verbatim reason and a deterministic computed age; a released (held=False) program
does not appear.
"""
from __future__ import annotations

import pytest
from sqlmodel import Session as DBSession

from loom.plan.edges import clear_hold, set_hold
from loom.programs.read_model import HeldProgramRow, held_program_staleness
from loom.storage import init_db, make_engine

pytestmark = pytest.mark.unit


@pytest.fixture()
def engine(tmp_path):
    e = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(e)
    return e


def test_held_program_reports_reason_and_age(engine):
    """A held program appears once with its reason and a clock-pinned age."""
    with DBSession(engine) as s:
        set_hold(s, program_id="prog-held", reason="waiting on upstream fix",
                 now=lambda: 1000.0)
    with DBSession(engine) as s:
        report = held_program_staleness(s, now=lambda: 1500.0)
    assert len(report) == 1
    row = report[0]
    assert isinstance(row, HeldProgramRow)
    assert row.program_id == "prog-held"
    assert row.reason == "waiting on upstream fix"
    assert row.held_at == 1000.0
    assert row.age_seconds == 500.0


def test_released_program_absent(engine):
    """A released (held=False) program produces no entry."""
    with DBSession(engine) as s:
        set_hold(s, program_id="prog-released", reason="temporary", now=lambda: 1000.0)
        clear_hold(s, "prog-released")
    with DBSession(engine) as s:
        report = held_program_staleness(s, now=lambda: 2000.0)
    assert report == []
