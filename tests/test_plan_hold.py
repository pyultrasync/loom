"""loom-program-hold-durable-flag — durable per-program operator hold + `loom.plan
hold|resume` CLI. Hermetic: real sqlite in tmp_path, engine injected into main(), no
network/Plane/model. SIMULATION nearest matrix row: scenario 5 (the program-planner
substrate).
"""

from __future__ import annotations

import pytest
from sqlmodel import Session

from loom.plan.__main__ import main
from loom.plan.edges import (
    Edge,
    add_edge,
    get_hold,
    list_hold_releases,
    program_exists,
    set_issue_advances,
    set_program_source,
)
from loom.storage import init_db, make_engine

pytestmark = pytest.mark.unit


def _known_program(engine, program_id="prog-1"):
    with Session(engine) as session:
        add_edge(
            session,
            Edge(
                program_id=program_id,
                from_issue_id=f"{program_id}-a",
                to_issue_id=f"{program_id}-b",
            ),
        )
    return program_id


@pytest.fixture
def engine(tmp_path):
    e = make_engine(f"sqlite:///{tmp_path}/hold.db")
    init_db(e)
    return e


def test_hold_sets_and_resume_clears(engine):
    pid = _known_program(engine)
    assert main(["hold", "--program", pid, "--reason", "disk full"], engine=engine) == 0
    with Session(engine) as s:
        row = get_hold(s, pid)
        assert row is not None and row.held is True
        assert row.reason == "disk full"
        assert row.held_at > 0.0
    assert main(["resume", "--program", pid], engine=engine) == 0
    with Session(engine) as s:
        assert get_hold(s, pid) is None


def test_hold_unknown_program_fails_loud(engine, capsys):
    rc = main(["hold", "--program", "nope", "--reason", "x"], engine=engine)
    assert rc == 1
    assert "nope" in capsys.readouterr().err


def test_resume_unknown_program_fails_loud(engine, capsys):
    rc = main(["resume", "--program", "nope"], engine=engine)
    assert rc == 1
    assert "nope" in capsys.readouterr().err


def test_hold_reason_stored_verbatim(engine):
    pid = _known_program(engine)
    reason = "Blocked by: X, Y — resume-at 3pm <operator>"
    main(["hold", "--program", pid, "--reason", reason], engine=engine)
    with Session(engine) as s:
        assert get_hold(s, pid).reason == reason


def test_hold_idempotent(engine):
    pid = _known_program(engine)
    assert main(["hold", "--program", pid, "--reason", "first"], engine=engine) == 0
    assert main(["hold", "--program", pid, "--reason", "second"], engine=engine) == 0
    with Session(engine) as s:
        assert get_hold(s, pid).reason == "second"


def test_hold_durable_across_reconstruction(tmp_path):
    path = f"sqlite:///{tmp_path}/durable.db"
    e1 = make_engine(path)
    init_db(e1)
    pid = _known_program(e1)
    main(["hold", "--program", pid, "--reason", "held reason"], engine=e1)
    e1.dispose()

    e2 = make_engine(path)
    init_db(e2)
    with Session(e2) as s:
        row = get_hold(s, pid)
        assert row is not None and row.reason == "held reason"
    assert main(["resume", "--program", pid], engine=e2) == 0
    e2.dispose()

    e3 = make_engine(path)
    init_db(e3)
    with Session(e3) as s:
        assert get_hold(s, pid) is None
    e3.dispose()


def test_hold_and_resume_single_issue_program_without_edges(engine):
    """A one-issue program has an issue_advances row but NO issue_edges row; hold /
    resume must still recognise it (program_exists reads persisted issues, not only
    edges) instead of refusing it as unknown."""
    pid = "single-issue"
    with Session(engine) as s:
        set_issue_advances(s, program_id=pid, issue_id="only", advances=[])
        assert program_exists(s, pid) is True
    assert main(["hold", "--program", pid, "--reason", "wait"], engine=engine) == 0
    with Session(engine) as s:
        assert get_hold(s, pid).reason == "wait"
    assert main(["resume", "--program", pid], engine=engine) == 0
    with Session(engine) as s:
        assert get_hold(s, pid) is None


def test_program_exists_recognises_program_source_only(engine):
    """A persisted ProgramSource alone (approved program, issues not yet persisted)
    is a known program; a program with no row of any kind is still unknown."""
    with Session(engine) as s:
        set_program_source(s, program_id="src-only", repo="r", brief_json="{}")
        assert program_exists(s, "src-only") is True
        assert program_exists(s, "nothing-at-all") is False


def test_release_records_actor_and_reason_and_refuses_missing_reason(engine, capsys):
    """release-held-program (SIMULATION scenario 5): a release records who + why; an empty reason is refused (code-enforced) and leaves the program held."""
    pid = _known_program(engine)
    assert main(["hold", "--program", pid, "--reason", "disk full"], engine=engine) == 0
    rc = main(["release", "--program", pid, "--actor", "owner", "--reason", ""], engine=engine)
    assert rc == 1
    assert "reason" in capsys.readouterr().err
    with Session(engine) as s:
        assert get_hold(s, pid) is not None
        assert list_hold_releases(s, pid) == []
    assert main(["release", "--program", pid, "--actor", "owner", "--reason", "cleared: disk freed"], engine=engine) == 0
    with Session(engine) as s:
        assert get_hold(s, pid) is None
        rows = list_hold_releases(s, pid)
        assert len(rows) == 1
        assert rows[0].actor == "owner"
        assert rows[0].reason == "cleared: disk freed"


def test_release_is_targeted_and_leaves_other_held_program_held(engine):
    """release-held-program (SIMULATION scenario 5): releasing one held program never sweeps up a different, still-valid held program (targeted by exact program_id)."""
    p1 = _known_program(engine, "prog-1")
    p2 = _known_program(engine, "prog-2")
    assert main(["hold", "--program", p1, "--reason", "r1"], engine=engine) == 0
    assert main(["hold", "--program", p2, "--reason", "r2"], engine=engine) == 0
    assert main(["release", "--program", p1, "--actor", "owner", "--reason", "done"], engine=engine) == 0
    with Session(engine) as s:
        assert get_hold(s, p1) is None
        held2 = get_hold(s, p2)
        assert held2 is not None and held2.reason == "r2"
        assert len(list_hold_releases(s, p1)) == 1
        assert list_hold_releases(s, p2) == []
