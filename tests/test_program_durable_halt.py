"""program-durable-halt + program-single-owner (regression analysis 2026-09-10 §5 item
17; evidence 2026-09-09 06:24-06:41, five superseded programs re-admitted after #384).
Hermetic: FakePlane + sqlite tmp engines, no model/network. SIMULATION nearest matrix
row: scenario 5 (wave/DAG composition)."""
from __future__ import annotations

import time

import pytest
from sqlmodel import Session, select

from loom import config as config_mod
from loom.core.events import (
    EventLedger,
    event_program_dead_blocked,
    event_program_halt_cleared,
    event_program_halt_deferred,
    event_program_halt_recorded,
    event_program_halt_release_declined,
    event_program_halt_released,
    event_program_halted_skip,
    event_program_idle_tick,
    event_program_single_owner_refused,
    event_program_stalled,
)
from loom.plan.__main__ import main
from loom.plan.contracts import IssueSpec, ProgramBrief, ProgramPlan, UseCase
from loom.plan.edges import (
    get_halt,
    get_hold,
    list_halts,
    list_program_nodes,
    set_hold,
    upsert_program_node,
)
from loom.plan.executor import (
    HALT_ACKNOWLEDGED_AT_RESUME,
    HALT_FAILED_NODE,
    HALT_FAILED_NODE_WITH_DEPENDENTS,
    HALT_HIGH_SEVERITY,
    LaunchOutcome,
    execute_program,
    program_tick_drive,
)
from loom.plan.idle_advance import advance_idle_programs
from loom.plan.persist import SingleOwnerConflict, persist_plan
from loom.plan.status_cmd import render_status
from loom.plane.schemas import IssueUpdate
from loom.storage import Run, RunStatus, init_db, make_engine
from tests.fakes.plane import FakePlane

pytestmark = [pytest.mark.unit, pytest.mark.slow]

REPO = "https://example.com/r"


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("LOOM_PROGRAM_LEASE_DIR", str(tmp_path / "leases"))
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "cp.sqlite"))
    monkeypatch.setenv("LOOM_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PROGRAM_DURABLE_HALT", "false")
    # PROGRAM_SINGLE_OWNER defaults on; pinned off here so the off-path tests keep their meaning.
    monkeypatch.setenv("PROGRAM_SINGLE_OWNER", "false")
    monkeypatch.setenv("PROGRAM_ADVANCE_NONBLOCKING", "false")
    monkeypatch.setenv("LOCAL_BOARD_PROGRAM_NODES_HOLD", "false")
    config_mod.reset_config()
    yield
    config_mod.reset_config()


def _on(monkeypatch, *knobs: str) -> None:
    for k in knobs:
        monkeypatch.setenv(k, "true")
    config_mod.reset_config()


def _issue(t: str, advances: list[str] | None = None) -> IssueSpec:
    return IssueSpec(
        title=t, need=f"need-{t}", complexity="standard", model_hint="haiku",
        priority="none", acceptance=[f"acc-{t}"], estimate_pts=1, scope_tag="s",
        advances=advances or [],
    )


def _engine(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path}/halt.db")
    init_db(engine)
    return engine


def _ledger(tmp_path):
    return EventLedger(tmp_path / "state" / "events.jsonl")


def _diamond(engine, plane, slug="g", repo=REPO):
    """A -> {B, C} -> D."""
    plan = ProgramPlan(
        brief=ProgramBrief(goal=f"goal {slug}",
                           config_answers={"program": slug, "repo": repo, "user_id": "u"}),
        issues=[_issue("A"), _issue("B"), _issue("C"), _issue("D")],
        edges=[(0, 1), (0, 2), (1, 3), (2, 3)],
    )
    res = persist_plan(plan, plane, engine)
    return res.program_id, res.issue_ids


class _Launch:
    def __init__(self, outcomes=None):
        self.outcomes = outcomes or {}
        self.calls: list[str] = []

    def __call__(self, issue_id, name, brief_html):
        self.calls.append(issue_id)
        success, severity = self.outcomes.get(issue_id, (True, "LOW"))
        return LaunchOutcome(issue_id=issue_id, success=success, severity=severity)


def _plane_state(plane, pid, issue_id, name):
    states = {st.name: st.id for st in plane.list_states(pid).results}
    plane.update_issue(pid, issue_id, IssueUpdate(state=states[name]))


def _stamp(engine, pid, issue_id, status: RunStatus, need=""):
    with Session(engine) as s:
        upsert_program_node(s, program_id=pid, issue_id=issue_id, need=need,
                            status=status.value, pr_url="")


def _fail(engine, plane, pid, ids, *failed: int, done: tuple[int, ...] = (0,)):
    """Leave the program as runs would: `done` nodes Done on Plane + done rows,
    `failed` nodes Cancelled on Plane + failed rows."""
    for i in done:
        _plane_state(plane, pid, ids[i], "Done")
        _stamp(engine, pid, ids[i], RunStatus.done)
    for i in failed:
        _plane_state(plane, pid, ids[i], "Cancelled")
        _stamp(engine, pid, ids[i], RunStatus.failed)


def _kinds(ledger, kind):
    return [e for e in ledger.read() if e["kind"] == kind]


# ── inertness lock (knob OFF) ─────────────────────────────────────────────


def test_knob_off_records_nothing_and_keeps_launching_independent_nodes(tmp_path):
    """DARK default: a failed node with dependents writes NO program_halts row and the
    tick keeps launching independent nodes exactly as before (C still launches)."""
    engine, plane = _engine(tmp_path), FakePlane()
    pid, ids = _diamond(engine, plane)
    _fail(engine, plane, pid, ids, 1)
    ledger = _ledger(tmp_path)
    L = _Launch()

    res = program_tick_drive(engine, plane, pid, launch=L, ledger=ledger)

    assert res.halted is False and L.calls == [ids[2]]
    with Session(engine) as s:
        assert list_halts(s, pid) == []
    kinds = {e["kind"] for e in ledger.read()}
    assert not kinds & {event_program_halt_recorded, event_program_halted_skip}


def test_knob_off_high_failures_record_nothing(tmp_path):
    engine, plane = _engine(tmp_path), FakePlane()
    pid, ids = _diamond(engine, plane)
    res = execute_program(engine, plane, pid, launch=_Launch({ids[0]: (False, "HIGH")}),
                          escalate=lambda o: None)
    assert res.halted is True
    pid2, ids2 = _diamond(engine, plane, slug="g2")
    res2 = program_tick_drive(engine, plane, pid2, launch=_Launch({ids2[0]: (False, "HIGH")}))
    assert res2.failed == [ids2[0]] and res2.halted is False
    with Session(engine) as s:
        assert list_halts(s, pid) == [] and list_halts(s, pid2) == []


def test_knob_off_cli_persist_ledger_is_inert(tmp_path, capsys, monkeypatch):
    """The CLI's persist ledger adapter drops the kind-less best-effort notes exactly
    as the no-op default did: for a brief without a repo only the resume and
    save-record events land."""
    monkeypatch.setenv("PROGRAM_IDENTIFIER_UNIQUE", "false")
    monkeypatch.setenv("PROGRAM_SAVE_RETRY_ADOPT", "false")
    config_mod.reset_config()
    engine, plane = _engine(tmp_path), FakePlane()
    plan = ProgramPlan(brief=ProgramBrief(goal="no repo", config_answers={"program": "nr"}),
                       issues=[_issue("A")])
    path = tmp_path / "plan.json"
    path.write_text(plan.model_dump_json())
    ledger = _ledger(tmp_path)
    assert main(["persist", "--plan", str(path)], plane_client=plane, engine=engine) == 0
    assert {e["kind"] for e in ledger.read()} == {"approved_plan_checkpoint_resume", "program_save_record_written"}


# ── default-on: unset/blank reader resolves on ──


@pytest.mark.parametrize("raw", [None, "", "  ", "true", "on", "1"])
def test_durable_halt_reader_default_on(monkeypatch, raw):
    """program-durable-halt-default-on: unset, blank or any non-off word reads ON."""
    if raw is None:
        monkeypatch.delenv("PROGRAM_DURABLE_HALT", raising=False)
    else:
        monkeypatch.setenv("PROGRAM_DURABLE_HALT", raw)
    config_mod.reset_config()
    assert config_mod.config().program_durable_halt is True


@pytest.mark.parametrize("raw", ["false", "0", "no", "off", "OFF"])
def test_durable_halt_reader_explicit_off(monkeypatch, raw):
    """program-durable-halt-default-on: only an explicit false/0/no/off reads OFF."""
    monkeypatch.setenv("PROGRAM_DURABLE_HALT", raw)
    config_mod.reset_config()
    assert config_mod.config().program_durable_halt is False


def test_unset_knob_records_halt_that_persists(tmp_path, monkeypatch):
    """program-durable-halt-default-on: with the knob unset, a failed node with
    unfinished dependents records a halt that holds across ticks."""
    monkeypatch.delenv("PROGRAM_DURABLE_HALT", raising=False)
    config_mod.reset_config()
    engine, plane = _engine(tmp_path), FakePlane()
    pid, ids = _diamond(engine, plane)
    _fail(engine, plane, pid, ids, 1)
    L = _Launch()
    ledger = _ledger(tmp_path)
    res = program_tick_drive(engine, plane, pid, launch=L, ledger=ledger)
    assert L.calls == [] and res.halted is True and res.halt_issue == ids[1]
    config_mod.reset_config()
    res2 = program_tick_drive(engine, plane, pid, launch=L, ledger=ledger)
    assert L.calls == [] and res2.halted is True
    with Session(engine) as s:
        assert get_halt(s, pid).reason == HALT_FAILED_NODE_WITH_DEPENDENTS


# ── knob ON: failed node with unfinished dependents halts durably ─────────


def test_failed_node_with_dependents_records_halt_and_admits_nothing(tmp_path, monkeypatch):
    _on(monkeypatch, "PROGRAM_DURABLE_HALT")
    engine, plane = _engine(tmp_path), FakePlane()
    pid, ids = _diamond(engine, plane)
    _fail(engine, plane, pid, ids, 1)
    ledger = _ledger(tmp_path)
    L = _Launch()

    res = program_tick_drive(engine, plane, pid, launch=L, ledger=ledger)

    # the halting tick itself admits nothing — C is NOT launched beside a dead program
    assert L.calls == [] and res.halted is True and res.halt_issue == ids[1]
    with Session(engine) as s:
        row = get_halt(s, pid)
    assert row.reason == HALT_FAILED_NODE_WITH_DEPENDENTS and row.halt_issue == ids[1]
    recorded = _kinds(ledger, event_program_halt_recorded)
    assert len(recorded) == 1 and recorded[0]["detail"]["halt_issue"] == ids[1]
    assert _kinds(ledger, event_program_halted_skip)[-1]["detail"]["caller"] == "program_tick_drive"

    # second tick: skipped BEFORE the scheduler (no blocker re-derivation, no Plane
    # reads). The skip is reported ONCE PER HALT EPOCH, so the standing halt adds no
    # further events — the tick still returns the typed halted result.
    before = len(ledger.read())
    res2 = program_tick_drive(engine, plane, pid, launch=L, ledger=ledger)
    new = ledger.read()[before:]
    assert L.calls == [] and res2.halted is True and res2.halt_issue == ids[1]
    assert new == []
    assert len(_kinds(ledger, event_program_halted_skip)) == 1
    assert len(_kinds(ledger, event_program_halt_recorded)) == 1


def test_halt_survives_a_scheduler_that_would_readmit(tmp_path, monkeypatch):
    """The stored halt is consulted BEFORE the scheduler: with B's Plane issue moved
    back to a launchable state the scheduler would admit C (and, on main, did);
    under the knob the halted program admits nothing (the 2026-09-09 shape: a
    scheduler change re-admitted superseded programs)."""
    _on(monkeypatch, "PROGRAM_DURABLE_HALT")
    engine, plane = _engine(tmp_path), FakePlane()
    pid, ids = _diamond(engine, plane)
    _fail(engine, plane, pid, ids, 1)
    program_tick_drive(engine, plane, pid, launch=_Launch())
    _plane_state(plane, pid, ids[1], "Backlog")  # scheduler would re-admit B now
    L = _Launch()
    res = program_tick_drive(engine, plane, pid, launch=L)
    assert res.halted is True and L.calls == []


def test_failed_node_halts_the_program_while_any_work_remains(tmp_path, monkeypatch):
    """The #384 shape: B failed and D (its only dependent) is already done, so NOTHING
    hangs on B — but C is still unlaunched. A program with a failed node the machinery
    never re-admits does not keep launching its OTHER issues: it halts (reason
    failed_node, no stranded dependent) until an operator resumes. On 2026-09-09 this
    is exactly what the scheduler did to three superseded programs."""
    _on(monkeypatch, "PROGRAM_DURABLE_HALT")
    engine, plane = _engine(tmp_path), FakePlane()
    pid, ids = _diamond(engine, plane)
    # A done, B failed but D (its only dependent) already done, C independent
    _fail(engine, plane, pid, ids, 1, done=(0, 3))
    L = _Launch()
    res = program_tick_drive(engine, plane, pid, launch=L)
    assert res.halted is True and res.halt_issue == ids[1] and L.calls == []
    with Session(engine) as s:
        assert get_halt(s, pid).reason == HALT_FAILED_NODE


def test_live_high_failure_halts_the_program(tmp_path, monkeypatch):
    """program_tick_drive (the production path): a HIGH-severity failed launch —
    runner_launch reports every terminal run failure as HIGH — halts durably."""
    _on(monkeypatch, "PROGRAM_DURABLE_HALT")
    engine, plane = _engine(tmp_path), FakePlane()
    pid, ids = _diamond(engine, plane)
    ledger = _ledger(tmp_path)
    res = program_tick_drive(engine, plane, pid, launch=_Launch({ids[0]: (False, "HIGH")}),
                             ledger=ledger)
    assert res.failed == [ids[0]] and res.halted is True and res.halt_issue == ids[0]
    assert _kinds(ledger, event_program_halted_skip) == []  # this tick DID admit
    with Session(engine) as s:
        assert get_halt(s, pid).reason == HALT_HIGH_SEVERITY
    L = _Launch()
    assert program_tick_drive(engine, plane, pid, launch=L, ledger=ledger).halted is True
    assert L.calls == []


def test_execute_program_high_halt_is_durable_and_rerun_admits_nothing(tmp_path, monkeypatch):
    _on(monkeypatch, "PROGRAM_DURABLE_HALT")
    engine, plane = _engine(tmp_path), FakePlane()
    pid, ids = _diamond(engine, plane)
    ledger = _ledger(tmp_path)
    res = execute_program(engine, plane, pid, launch=_Launch({ids[0]: (False, "HIGH")}),
                          escalate=lambda o: None, ledger=ledger)
    assert res.halted is True
    with Session(engine) as s:
        row = get_halt(s, pid)
    assert row.reason == HALT_HIGH_SEVERITY and row.halt_issue == ids[0]
    L2 = _Launch()
    res2 = execute_program(engine, plane, pid, launch=L2, escalate=lambda o: None,
                           ledger=ledger)
    assert res2.halted is True and res2.halt_issue == ids[0] and L2.calls == []
    skips = _kinds(ledger, event_program_halted_skip)
    assert len(skips) == 1 and skips[0]["detail"]["caller"] == "execute_program"


def test_idle_advance_skips_halted_program_with_typed_events(tmp_path, monkeypatch):
    _on(monkeypatch, "PROGRAM_DURABLE_HALT")
    engine, plane = _engine(tmp_path), FakePlane()
    pid, ids = _diamond(engine, plane)
    _fail(engine, plane, pid, ids, 1)
    program_tick_drive(engine, plane, pid, launch=_Launch())
    ledger = _ledger(tmp_path)
    L = _Launch()

    advance_idle_programs(engine, None, plane, ledger=ledger, launch_factory=lambda *a: L)

    assert L.calls == []
    idle = _kinds(ledger, event_program_idle_tick)
    assert len(idle) == 1 and idle[0]["detail"]["reason"] == "halted"
    assert _kinds(ledger, event_program_halted_skip)[-1]["detail"]["caller"] == "program_tick_drive"
    assert _kinds(ledger, event_program_stalled) == []


def test_idle_advance_halting_tick_is_not_a_stall(tmp_path, monkeypatch):
    """The tick that RECORDS the halt (A done, B failed, C/D unlaunched) launches
    nothing — that is a halt, never a false program_stalled operator notice."""
    _on(monkeypatch, "PROGRAM_DURABLE_HALT")
    engine, plane = _engine(tmp_path), FakePlane()
    pid, ids = _diamond(engine, plane)
    _fail(engine, plane, pid, ids, 1)
    ledger = _ledger(tmp_path)
    advance_idle_programs(engine, None, plane, ledger=ledger, launch_factory=lambda *a: _Launch())
    idle = _kinds(ledger, event_program_idle_tick)
    assert [i["detail"]["reason"] for i in idle] == ["halted"]
    assert _kinds(ledger, event_program_stalled) == []
    assert _kinds(ledger, event_program_halt_recorded)[0]["detail"]["halt_issue"] == ids[1]


def test_knob_off_resume_writes_nothing(tmp_path, monkeypatch, capsys):
    """DARK default: resume on a program with a failed node writes no halt rows,
    lands no halt event, prints only the prior line."""
    engine, plane = _engine(tmp_path), FakePlane()
    pid, ids = _diamond(engine, plane)
    _fail(engine, plane, pid, ids, 1)
    with Session(engine) as s:
        set_hold(s, program_id=pid, reason="x")
    ledger = _ledger(tmp_path)
    assert main(["resume", "--program", pid], engine=engine, ledger=ledger) == 0
    assert capsys.readouterr().out == f"resumed program {pid}\n"
    with Session(engine) as s:
        assert list_halts(s, pid) == []
    assert ledger.read() == []


# ── resume = acknowledgement; heal = the failure went away ────────────────


@pytest.mark.slow
def test_resume_acknowledges_every_halted_issue_at_once(tmp_path, monkeypatch, capsys):
    """Two failed blockers (B and C both block D): one resume acknowledges both,
    lands program_halt_cleared, and the program never ping-pongs back into a halt
    on the same issues; a NEW failure still halts."""
    _on(monkeypatch, "PROGRAM_DURABLE_HALT")
    engine, plane = _engine(tmp_path), FakePlane()
    pid, ids = _diamond(engine, plane)
    _fail(engine, plane, pid, ids, 1, 2)
    ledger = _ledger(tmp_path)
    program_tick_drive(engine, plane, pid, launch=_Launch(), ledger=ledger)
    with Session(engine) as s:
        assert sorted(r.halt_issue for r in list_halts(s, pid) if r.halted) == sorted(ids[1:3])

    assert main(["resume", "--program", pid], engine=engine, ledger=ledger) == 0
    assert "cleared durable halt" in capsys.readouterr().out
    cleared = _kinds(ledger, event_program_halt_cleared)
    assert len(cleared) == 1
    assert sorted(a["halt_issue"] for a in cleared[0]["detail"]["acknowledged"]) == sorted(ids[1:3])

    for _ in range(3):  # no re-halt on acknowledged issues, pass after pass
        res = program_tick_drive(engine, plane, pid, launch=_Launch(), ledger=ledger)
        assert res.halted is False
    with Session(engine) as s:
        assert get_halt(s, pid) is None
    assert len(_kinds(ledger, event_program_halt_recorded)) == 2

    # a NEW failing node (A re-recorded failed with dependents) halts again
    _fail(engine, plane, pid, ids, 0, done=())
    res = program_tick_drive(engine, plane, pid, launch=_Launch(), ledger=ledger)
    assert res.halted is True and res.halt_issue == ids[0]


def test_resume_after_execute_high_halt_is_not_undone_by_the_next_tick(tmp_path, monkeypatch):
    """The same failed issue reached from two rules (HIGH halt, then failed-with-
    dependents on the next tick) is ONE acknowledged issue: resume once, C launches."""
    _on(monkeypatch, "PROGRAM_DURABLE_HALT")
    engine, plane = _engine(tmp_path), FakePlane()
    pid, ids = _diamond(engine, plane)
    _plane_state(plane, pid, ids[0], "Done")
    _stamp(engine, pid, ids[0], RunStatus.done)
    ex = _Launch({ids[1]: (False, "HIGH")})
    execute_program(engine, plane, pid, launch=ex, escalate=lambda o: None)
    with Session(engine) as s:
        assert get_halt(s, pid).reason == HALT_HIGH_SEVERITY
    assert main(["resume", "--program", pid], engine=engine) == 0
    L = _Launch()
    res = program_tick_drive(engine, plane, pid, launch=L)
    assert res.halted is False
    # C (independent of B) is done exactly once — by execute before the halt when
    # the scheduler ordered it first, else by this tick — never withheld by a re-halt
    assert (ids[2] in ex.calls) != (L.calls == [ids[2]])
    with Session(engine) as s:
        assert get_halt(s, pid) is None


def test_resume_of_a_held_program_pre_acknowledges_its_failed_nodes(tmp_path, monkeypatch):
    """A held program with an existing failed blocker (the real 09-09 DB shape:
    3b797aca / 3c3fdd06 / ad05e1f7) needs ONE resume, not two."""
    _on(monkeypatch, "PROGRAM_DURABLE_HALT")
    engine, plane = _engine(tmp_path), FakePlane()
    pid, ids = _diamond(engine, plane)
    _fail(engine, plane, pid, ids, 1)
    with Session(engine) as s:
        set_hold(s, program_id=pid, reason="superseded")
    ledger = _ledger(tmp_path)
    assert main(["resume", "--program", pid], engine=engine, ledger=ledger) == 0
    with Session(engine) as s:
        rows = list_halts(s, pid)
    assert [(r.halt_issue, r.halted, r.reason) for r in rows] == [
        (ids[1], False, HALT_ACKNOWLEDGED_AT_RESUME)]
    L = _Launch()
    res = program_tick_drive(engine, plane, pid, launch=L, ledger=ledger)
    assert res.halted is False and L.calls == [ids[2]]
    assert _kinds(ledger, event_program_halt_recorded) == []


def _run_row(engine, pid, issue_id, status: RunStatus, ts: float, *, program=None):
    """A run of record whose TERMINAL time is ``ts`` (created earlier — the
    reconciler requeue reuses a row: old created_ts, new updated_ts)."""
    with Session(engine) as s:
        s.add(Run(user_id="u", program_id=program or pid, plane_issue_id=issue_id,
                  status=status, created_ts=ts - 1000.0, updated_ts=ts))
        s.commit()


def test_machinery_never_unhalts_only_resume_does(tmp_path, monkeypatch):
    """A halt outlives a run the reconciler later repairs: the node mirror may read
    done, but the program's Plane state and dependents still need the operator —
    the halt stays until `resume` (no self-heal, no scheduler re-derivation)."""
    _on(monkeypatch, "PROGRAM_DURABLE_HALT")
    engine, plane = _engine(tmp_path), FakePlane()
    pid, ids = _diamond(engine, plane)
    _fail(engine, plane, pid, ids, 1)
    ledger = _ledger(tmp_path)
    program_tick_drive(engine, plane, pid, launch=_Launch(), ledger=ledger)
    _fail(engine, plane, pid, ids, done=(1,))  # the run was retried and shipped
    for _ in range(2):
        res = program_tick_drive(engine, plane, pid, launch=_Launch(), ledger=ledger)
        assert res.halted is True and res.halt_issue == ids[1]
    assert main(["resume", "--program", pid], engine=engine, ledger=ledger) == 0
    L = _Launch()
    assert program_tick_drive(engine, plane, pid, launch=L, ledger=ledger).halted is False
    assert L.calls == [ids[2]]


@pytest.mark.slow
def test_acknowledged_issue_rehalts_only_on_a_new_failed_run(tmp_path, monkeypatch):
    """The acknowledgement covers failures observed up to the resume: a failed run of
    the same issue that post-dates it (a retry that failed again) halts the program
    again; the mirror re-stamping the OLD failure (updated_ts bumps every poll) does
    not."""
    _on(monkeypatch, "PROGRAM_DURABLE_HALT")
    engine, plane = _engine(tmp_path), FakePlane()
    pid, ids = _diamond(engine, plane)
    _fail(engine, plane, pid, ids, 1)
    _run_row(engine, pid, ids[1], RunStatus.failed, ts=100.0)
    ledger = _ledger(tmp_path)
    program_tick_drive(engine, plane, pid, launch=_Launch(), ledger=ledger)
    assert main(["resume", "--program", pid], engine=engine, ledger=ledger) == 0
    # the mirror re-stamps B failed (a newer node updated_ts, the SAME old run)
    _stamp(engine, pid, ids[1], RunStatus.failed)
    res = program_tick_drive(engine, plane, pid, launch=_Launch(), ledger=ledger)
    assert res.halted is False
    assert len(_kinds(ledger, event_program_halt_recorded)) == 1
    # rewind the acknowledgement 10 s (deterministic: evidence must sit between the
    # ack and now — a future-dated row never re-arms)
    with Session(engine) as s:
        row = next(r for r in list_halts(s, pid))
        row.acknowledged_at -= 10.0
        s.add(row)
        s.commit()
        acked_at = row.acknowledged_at
    # a NEW failed run of B bound to ANOTHER program does not count ...
    _run_row(engine, pid, ids[1], RunStatus.failed, ts=acked_at + 5.0, program="other")
    assert program_tick_drive(engine, plane, pid, launch=_Launch(), ledger=ledger).halted is False
    # ... nor a run dated in the FUTURE (clock skew / hand edit) ...
    _run_row(engine, pid, ids[1], RunStatus.failed, ts=acked_at + 10_000.0)
    assert program_tick_drive(engine, plane, pid, launch=_Launch(), ledger=ledger).halted is False
    with Session(engine) as s:  # drop the skewed row again
        for r in s.exec(select(Run).where(Run.updated_ts == acked_at + 10_000.0)).all():
            s.delete(r)
        s.commit()
    # ... a NEW failed run of B after the acknowledgement re-halts
    _run_row(engine, pid, ids[1], RunStatus.failed, ts=acked_at + 5.0)
    res = program_tick_drive(engine, plane, pid, launch=_Launch(), ledger=ledger)
    assert res.halted is True and res.halt_issue == ids[1]
    assert len(_kinds(ledger, event_program_halt_recorded)) == 2


def test_high_failure_after_acknowledgement_rehalts_even_without_a_run_row(
        tmp_path, monkeypatch):
    """The HIGH path's evidence is the launch itself (failed_at=now): an acknowledged
    issue whose retry the launch reports HIGH — cancelled run, or no run row at all —
    halts the program again."""
    _on(monkeypatch, "PROGRAM_DURABLE_HALT")
    engine, plane = _engine(tmp_path), FakePlane()
    pid, ids = _diamond(engine, plane)
    ledger = _ledger(tmp_path)
    program_tick_drive(engine, plane, pid, launch=_Launch({ids[0]: (False, "HIGH")}),
                       ledger=ledger)
    assert main(["resume", "--program", pid], engine=engine, ledger=ledger) == 0
    _plane_state(plane, pid, ids[0], "Backlog")  # operator re-opens A for a retry
    res = execute_program(engine, plane, pid, launch=_Launch({ids[0]: (False, "HIGH")}),
                          escalate=lambda o: None, ledger=ledger)
    assert res.halted is True and res.halt_issue == ids[0]
    assert len(_kinds(ledger, event_program_halt_recorded)) == 2
    # cancelled-run evidence counts for the dependents rule too: resume, then a
    # cancelled retry newer than the acknowledgement re-halts on the next tick
    assert main(["resume", "--program", pid], engine=engine, ledger=ledger) == 0
    with Session(engine) as s:
        row = next(r for r in list_halts(s, pid))
        row.acknowledged_at -= 10.0
        s.add(row)
        s.commit()
        acked = row.acknowledged_at
    _fail(engine, plane, pid, ids, 0, done=())
    _run_row(engine, pid, ids[0], RunStatus.cancelled, ts=acked + 5.0)
    res = program_tick_drive(engine, plane, pid, launch=_Launch(), ledger=ledger)
    assert res.halted is True and res.halt_issue == ids[0]
    assert len(_kinds(ledger, event_program_halt_recorded)) == 3


def test_second_resume_acknowledges_a_refailed_node_in_one_step(tmp_path, monkeypatch):
    """resume pre-acknowledges every currently-failed node with a fresh epoch, even
    one acknowledged before: ONE resume, never a third."""
    _on(monkeypatch, "PROGRAM_DURABLE_HALT")
    engine, plane = _engine(tmp_path), FakePlane()
    pid, ids = _diamond(engine, plane)
    _fail(engine, plane, pid, ids, 1)
    _run_row(engine, pid, ids[1], RunStatus.failed, ts=100.0)
    ledger = _ledger(tmp_path)
    program_tick_drive(engine, plane, pid, launch=_Launch(), ledger=ledger)
    assert main(["resume", "--program", pid], engine=engine, ledger=ledger) == 0
    with Session(engine) as s:
        set_hold(s, program_id=pid, reason="investigating")
        row = next(r for r in list_halts(s, pid))
        row.acknowledged_at -= 10.0  # deterministic ordering: ack < new failure < now
        s.add(row)
        s.commit()
        acked_at = row.acknowledged_at
    _run_row(engine, pid, ids[1], RunStatus.failed, ts=acked_at + 5.0)  # B failed again
    assert main(["resume", "--program", pid], engine=engine, ledger=ledger) == 0
    assert len(_kinds(ledger, event_program_halt_cleared)) == 2
    L = _Launch()
    res = program_tick_drive(engine, plane, pid, launch=L, ledger=ledger)
    assert res.halted is False and L.calls == [ids[2]]


def test_fully_terminal_program_does_not_halt(tmp_path, monkeypatch):
    """Every issue terminal (A, C done; B, D failed): a halt exists to STOP admission
    and there is nothing left to admit — no halt row, no acknowledgement owed (the
    stall detector, not the halt, owns a fully terminal program)."""
    _on(monkeypatch, "PROGRAM_DURABLE_HALT")
    engine, plane = _engine(tmp_path), FakePlane()
    pid, ids = _diamond(engine, plane)
    _fail(engine, plane, pid, ids, 1, 3, done=(0, 2))
    res = program_tick_drive(engine, plane, pid, launch=_Launch())
    assert res.halted is False
    with Session(engine) as s:
        assert list_halts(s, pid) == []


def test_status_surface_shows_the_halt(tmp_path, monkeypatch):
    _on(monkeypatch, "PROGRAM_DURABLE_HALT")
    engine, plane = _engine(tmp_path), FakePlane()
    pid, ids = _diamond(engine, plane)
    _fail(engine, plane, pid, ids, 1)
    program_tick_drive(engine, plane, pid, launch=_Launch())
    out = render_status(pid, engine=engine, plane_client=plane)
    assert out.splitlines()[0].startswith(f"HALTED issue={ids[1]} reason=")
    main(["resume", "--program", pid], engine=engine)
    assert "HALTED" not in render_status(pid, engine=engine, plane_client=plane)


# ── single owner per deliverable ─────────────────────────────────────────


def _uc_plan(slug: str, uc_ids: list[str], repo=REPO, advances=None) -> ProgramPlan:
    ucs = [UseCase(id=u, actor="op", scenario=f"s-{u}", expected_outcome=f"o-{u}")
           for u in uc_ids]
    return ProgramPlan(
        brief=ProgramBrief(goal=slug, use_cases=ucs, config_answers={"program": slug, "repo": repo}),
        issues=[_issue("A", advances=uc_ids[:1] if advances is None else advances)],
    )


def test_single_owner_knob_off_persists_a_colliding_program(tmp_path):
    engine, plane = _engine(tmp_path), FakePlane()
    persist_plan(_uc_plan("parity-r2", ["uc-alpha"]), plane, engine)
    res = persist_plan(_uc_plan("parity-r3", ["uc-alpha"]), plane, engine)
    assert res.program_id in plane._projects


@pytest.mark.parametrize("raw", [None, "", "  "])
def test_single_owner_default_on(monkeypatch, raw):
    """SIMULATION E-program-single-owner: PROGRAM_SINGLE_OWNER is default-on; blank reads on."""
    if raw is None:
        monkeypatch.delenv("PROGRAM_SINGLE_OWNER", raising=False)
    else:
        monkeypatch.setenv("PROGRAM_SINGLE_OWNER", raw)
    config_mod.reset_config()
    assert config_mod.config().program_single_owner is True


@pytest.mark.parametrize("raw", ["0", "false", "no", "off", " FALSE ", "Off"])
def test_single_owner_explicit_off_honoured(monkeypatch, raw):
    """SIMULATION E-program-single-owner: an explicit off spelling still turns it off."""
    monkeypatch.setenv("PROGRAM_SINGLE_OWNER", raw)
    config_mod.reset_config()
    assert config_mod.config().program_single_owner is False


def test_single_owner_unset_refuses_colliding_program(tmp_path, monkeypatch):
    """SIMULATION E-program-single-owner: with the setting absent, the on behaviour runs;
    a colliding second program is refused before any Plane write."""
    monkeypatch.delenv("PROGRAM_SINGLE_OWNER", raising=False)
    config_mod.reset_config()
    engine, plane = _engine(tmp_path), FakePlane()
    persist_plan(_uc_plan("parity-r2", ["uc-alpha"]), plane, engine)
    projects_before = set(plane._projects)
    with pytest.raises(SingleOwnerConflict):
        persist_plan(_uc_plan("parity-r3", ["uc-alpha"]), plane, engine)
    assert set(plane._projects) == projects_before


def test_single_owner_refuses_before_any_plane_write(tmp_path, monkeypatch):
    _on(monkeypatch, "PROGRAM_SINGLE_OWNER")
    engine, plane = _engine(tmp_path), FakePlane()
    owner = persist_plan(_uc_plan("parity-r2", ["uc-alpha", "uc-beta"]), plane, engine)
    projects_before = set(plane._projects)
    notes: list[dict] = []

    with pytest.raises(SingleOwnerConflict) as exc:
        persist_plan(_uc_plan("parity-r3", ["uc-beta", "uc-theta"]), plane, engine,
                     ledger=notes.append)

    assert set(plane._projects) == projects_before  # no half-created project
    assert exc.value.owners == [
        {"program_id": owner.program_id, "slug": "parity-r2", "overlap": ["uc-beta"]}]
    assert owner.program_id in str(exc.value) and "hold" in str(exc.value)
    assert notes[0]["kind"] == event_program_single_owner_refused
    assert notes[0]["owners"][0]["program_id"] == owner.program_id


def test_single_owner_same_slug_conflicts_even_without_use_cases(tmp_path, monkeypatch):
    _on(monkeypatch, "PROGRAM_SINGLE_OWNER")
    engine, plane = _engine(tmp_path), FakePlane()
    _diamond(engine, plane, slug="same")
    with pytest.raises(SingleOwnerConflict):
        _diamond(engine, plane, slug="same")


def test_single_owner_overlap_is_symmetric_over_issue_advances(tmp_path, monkeypatch):
    """The owner side counts its issue_advances rows, not only its brief use cases."""
    _on(monkeypatch, "PROGRAM_SINGLE_OWNER")
    engine, plane = _engine(tmp_path), FakePlane()
    owner = ProgramPlan(brief=ProgramBrief(goal="o", config_answers={"program": "o", "repo": REPO}),
                        issues=[_issue("A", advances=["uc-x"])])
    persist_plan(owner, plane, engine)
    with pytest.raises(SingleOwnerConflict):
        persist_plan(_uc_plan("n", ["uc-x"]), plane, engine)


def test_single_owner_active_covers_advances_less_and_running_owners(tmp_path, monkeypatch):
    """An owner whose only issue has empty advances and no edge (universe from its
    program_nodes row once launched) with a node running IS active -> refused."""
    _on(monkeypatch, "PROGRAM_SINGLE_OWNER")
    engine, plane = _engine(tmp_path), FakePlane()
    owner = persist_plan(_uc_plan("s1", ["uc-y"], advances=[]), plane, engine)
    _stamp(engine, owner.program_id, owner.issue_ids[0], RunStatus.running)
    with pytest.raises(SingleOwnerConflict):
        persist_plan(_uc_plan("s2", ["uc-y"]), plane, engine)


@pytest.mark.slow
def test_single_owner_releases_other_repo_held_halted_finished_and_cancelled_owners(
        tmp_path, monkeypatch):
    _on(monkeypatch, "PROGRAM_SINGLE_OWNER", "PROGRAM_DURABLE_HALT")
    engine, plane = _engine(tmp_path), FakePlane()
    # other repo: never an owner
    persist_plan(_uc_plan("x-r1", ["uc-alpha"], repo="https://example.com/other"), plane, engine)
    persist_plan(_uc_plan("x-r2", ["uc-alpha"]), plane, engine)  # persists: no owner yet
    # held owner releases
    held = persist_plan(_uc_plan("x-r3", ["uc-gamma"]), plane, engine)
    with Session(engine) as s:
        set_hold(s, program_id=held.program_id, reason="superseded")
    persist_plan(_uc_plan("x-r4", ["uc-gamma"]), plane, engine)
    # halted owner with LAUNCHABLE work still owns (the operator releases by
    # holding): A->B plus independent C on uc-4; A failed (Plane Cancelled) halts
    # it, B is dead-blocked, C could still launch after a resume
    chain = _uc_plan("x-c1", ["uc-delta"])
    chain.issues += [_issue("B", advances=["uc-delta"]), _issue("C", advances=["uc-delta"])]
    chain.edges = [(0, 1)]
    halted = persist_plan(chain, plane, engine)
    _fail(engine, plane, halted.program_id, halted.issue_ids, 0, done=())
    program_tick_drive(engine, plane, halted.program_id, launch=_Launch())
    with Session(engine) as s:
        assert get_halt(s, halted.program_id) is not None
    with pytest.raises(SingleOwnerConflict):
        persist_plan(_uc_plan("x-c2", ["uc-delta"]), plane, engine)
    with Session(engine) as s:
        set_hold(s, program_id=halted.program_id, reason="superseded")
    persist_plan(_uc_plan("x-c2", ["uc-delta"]), plane, engine)
    # finished owner (every issue terminal) releases
    done = persist_plan(_uc_plan("x-r5", ["uc-eps"]), plane, engine)
    _stamp(engine, done.program_id, done.issue_ids[0], RunStatus.done)
    persist_plan(_uc_plan("x-r6", ["uc-eps"]), plane, engine)
    # cancelled-run owner releases: the node mirror left the row `running`, but the
    # issue's only run is cancelled and nothing live owns it
    cancelled = persist_plan(_uc_plan("x-r7", ["uc-zeta"]), plane, engine)
    _stamp(engine, cancelled.program_id, cancelled.issue_ids[0], RunStatus.running)
    with Session(engine) as s:
        s.add(Run(user_id="u", program_id=cancelled.program_id,
                  plane_issue_id=cancelled.issue_ids[0], status=RunStatus.cancelled,
                  created_ts=1.0, updated_ts=2.0))
        s.commit()
    persist_plan(_uc_plan("x-r8", ["uc-zeta"]), plane, engine)
    # ... but x-r2 (active, uc-1) still owns uc-1
    with pytest.raises(SingleOwnerConflict):
        persist_plan(_uc_plan("x-r9", ["uc-alpha"]), plane, engine)
    # ... and an owner with a LIVE run beside a cancelled one still owns
    live = persist_plan(_uc_plan("x-l1", ["uc-eta"]), plane, engine)
    _stamp(engine, live.program_id, live.issue_ids[0], RunStatus.running)
    with Session(engine) as s:
        s.add(Run(user_id="u", program_id=live.program_id, plane_issue_id=live.issue_ids[0],
                  status=RunStatus.cancelled, created_ts=1.0, updated_ts=2.0))
        s.add(Run(user_id="u", program_id=live.program_id, plane_issue_id=live.issue_ids[0],
                  status=RunStatus.running, created_ts=3.0, updated_ts=3.0))
        s.commit()
    with pytest.raises(SingleOwnerConflict):
        persist_plan(_uc_plan("x-l2", ["uc-eta"]), plane, engine)


def test_single_owner_ignores_plans_without_a_repo_address(tmp_path, monkeypatch):
    _on(monkeypatch, "PROGRAM_SINGLE_OWNER")
    engine, plane = _engine(tmp_path), FakePlane()
    persist_plan(_uc_plan("nr-1", ["uc-alpha"], repo=""), plane, engine)
    persist_plan(_uc_plan("nr-2", ["uc-alpha"], repo=""), plane, engine)  # no owner binding


@pytest.mark.slow
def test_dead_blocked_program_is_named_once_and_releases_ownership(tmp_path, monkeypatch):
    """The real 3b797aca shape after resume: the failed blocker's dependents can never
    launch. The driver names it ONCE (program_dead_blocked, reason dead_blocked —
    never `advanced []` forever, never a false stall) and the program no longer owns
    its deliverables, so the lineage can be re-planned."""
    _on(monkeypatch, "PROGRAM_DURABLE_HALT", "PROGRAM_SINGLE_OWNER")
    engine, plane = _engine(tmp_path), FakePlane()
    chain = _uc_plan("dead-1", ["uc-d"])
    chain.issues.append(_issue("B", advances=["uc-d"]))
    chain.edges = [(0, 1)]
    owner = persist_plan(chain, plane, engine)
    pid, ids = owner.program_id, owner.issue_ids
    _fail(engine, plane, pid, ids, 0, done=())
    ledger = _ledger(tmp_path)
    advance_idle_programs(engine, None, plane, ledger=ledger, launch_factory=lambda *a: _Launch())
    assert _kinds(ledger, event_program_idle_tick)[-1]["detail"]["reason"] == "halted"
    # halted AND everything left is dead-blocked: it holds nothing — the lineage
    # can be re-planned without waiting for a resume (dead-0 is held right away so
    # it does not become the owner that would refuse the resume below)
    dead0 = persist_plan(_uc_plan("dead-0", ["uc-d"]), plane, engine)
    with Session(engine) as s:
        set_hold(s, program_id=dead0.program_id, reason="x")
    assert main(["resume", "--program", pid], engine=engine, ledger=ledger) == 0
    for _ in range(3):
        advance_idle_programs(engine, None, plane, ledger=ledger,
                              launch_factory=lambda *a: _Launch())
    idle = [i["detail"]["reason"] for i in _kinds(ledger, event_program_idle_tick)]
    # ONE dead_blocked tick, then the program is HELD (a stored stop) and ticks no
    # more — never a zombie re-deriving its non-admission every pass
    assert idle[-1] == "dead_blocked" and idle.count("dead_blocked") == 1
    dead = _kinds(ledger, event_program_dead_blocked)
    assert len(dead) == 1
    assert dead[0]["detail"]["dead_issue_ids"] == [ids[1]]
    assert dead[0]["detail"]["failed_blockers"] == [ids[0]]
    assert _kinds(ledger, event_program_stalled) == []
    with Session(engine) as s:
        assert get_hold(s, pid).reason.startswith("dead-blocked: ")
    persist_plan(_uc_plan("dead-2", ["uc-d"]), plane, engine)  # dead owner released
    # resuming a dead program is allowed (it would own nothing) and re-holds next tick
    assert main(["resume", "--program", pid], engine=engine, ledger=ledger) == 0
    advance_idle_programs(engine, None, plane, ledger=ledger, launch_factory=lambda *a: _Launch())
    with Session(engine) as s:
        assert get_hold(s, pid) is not None
    # ONE notice per HOLD WRITE: the first hold, and the re-hold that follows the
    # operator's resume (a machinery stop that undoes an operator action is never
    # silent). Ticks under a standing hold add none.
    assert len(_kinds(ledger, event_program_dead_blocked)) == 2


def test_knob_off_idle_advance_keeps_the_stall_detector(tmp_path, monkeypatch):
    """Hold knob pinned off: the dead-blocked detector never runs — a chain with a failed
    root and an unlaunched dependent reads `stalled` exactly as on main, and no
    program_dead_blocked lands."""
    monkeypatch.setenv("PROGRAM_HOLD_DEAD_FAILED", "false")
    config_mod.reset_config()
    engine, plane = _engine(tmp_path), FakePlane()
    chain = _uc_plan("off-1", ["uc-o"])
    chain.issues.append(_issue("B", advances=["uc-o"]))
    chain.edges = [(0, 1)]
    owner = persist_plan(chain, plane, engine)
    _fail(engine, plane, owner.program_id, owner.issue_ids, 0, done=())
    ledger = _ledger(tmp_path)
    advance_idle_programs(engine, None, plane, ledger=ledger, launch_factory=lambda *a: _Launch())
    assert [i["detail"]["reason"] for i in _kinds(ledger, event_program_idle_tick)] == ["stalled"]
    assert _kinds(ledger, event_program_dead_blocked) == []
    assert len(_kinds(ledger, event_program_stalled)) == 1


@pytest.mark.slow
def test_dead_blocked_names_only_the_blockers_and_yields_to_launchable_work(
        tmp_path, monkeypatch):
    """A→B plus an independent failed leaf L and an independent launchable C: the
    program is NOT dead while C can launch; once C is done it is dead, the notice
    names A (not L) as B's blocker."""
    _on(monkeypatch, "PROGRAM_DURABLE_HALT")
    engine, plane = _engine(tmp_path), FakePlane()
    plan = _uc_plan("dead-x", ["uc-x"])
    plan.issues += [_issue("B", advances=["uc-x"]), _issue("L", advances=["uc-x"]),
                    _issue("C", advances=["uc-x"])]
    plan.edges = [(0, 1)]
    res = persist_plan(plan, plane, engine)
    pid, ids = res.program_id, res.issue_ids
    _fail(engine, plane, pid, ids, 0, 2, done=())
    program_tick_drive(engine, plane, pid, launch=_Launch())  # halts on A
    assert main(["resume", "--program", pid], engine=engine) == 0
    ledger = _ledger(tmp_path)
    L = _Launch()
    advance_idle_programs(engine, None, plane, ledger=ledger, launch_factory=lambda *a: L)
    assert L.calls == [ids[3]]  # C launched: not dead yet
    assert _kinds(ledger, event_program_dead_blocked) == []
    advance_idle_programs(engine, None, plane, ledger=ledger, launch_factory=lambda *a: _Launch())
    dead = _kinds(ledger, event_program_dead_blocked)
    assert len(dead) == 1
    assert dead[0]["detail"]["dead_issue_ids"] == [ids[1]]
    assert dead[0]["detail"]["failed_blockers"] == [ids[0]]
    assert dead[0]["detail"]["blocked_by"] == {ids[1]: [ids[0]]}


def test_dead_blocked_covers_a_stale_running_row_with_a_cancelled_run(tmp_path, monkeypatch):
    """The real 3c3fdd06 shape: A failed, B dead, C's node row says `running` but its
    only run was cancelled (the mirror excludes cancelled runs) — C is finished,
    nothing launchable remains: named dead, not `advanced []` forever."""
    _on(monkeypatch, "PROGRAM_DURABLE_HALT")
    engine, plane = _engine(tmp_path), FakePlane()
    plan = _uc_plan("dead-r", ["uc-r"])
    plan.issues += [_issue("B", advances=["uc-r"]), _issue("C", advances=["uc-r"])]
    plan.edges = [(0, 1), (0, 2)]
    res = persist_plan(plan, plane, engine)
    pid, ids = res.program_id, res.issue_ids
    _fail(engine, plane, pid, ids, 0, done=())
    # the DEPENDENT C carries the stale `running` row with only a cancelled run;
    # B is the unlaunched dependent
    _stamp(engine, pid, ids[2], RunStatus.running)
    _run_row(engine, pid, ids[2], RunStatus.cancelled, ts=5.0)
    with Session(engine) as s:
        set_hold(s, program_id=pid, reason="x")
    ledger = _ledger(tmp_path)
    assert main(["resume", "--program", pid], engine=engine, ledger=ledger) == 0
    # ONE resume: A was pre-acknowledged (it blocks unfinished B), no re-halt
    advance_idle_programs(engine, None, plane, ledger=ledger, launch_factory=lambda *a: _Launch())
    assert [i["detail"]["reason"] for i in _kinds(ledger, event_program_idle_tick)] == ["dead_blocked"]
    assert _kinds(ledger, event_program_dead_blocked)[0]["detail"]["dead_issue_ids"] == [ids[1]]
    assert _kinds(ledger, event_program_halt_recorded) == []


def test_high_failure_of_a_reconciler_owned_class_defers_the_halt(tmp_path, monkeypatch):
    """A launch that returns HIGH for a run whose failure_class is transient /
    environment / resource is the reconciler's (requeue / pause + resume) — typed
    program_halt_deferred, no halt row; a work-class (or classless) failure halts."""
    _on(monkeypatch, "PROGRAM_DURABLE_HALT")
    engine, plane = _engine(tmp_path), FakePlane()
    pid, ids = _diamond(engine, plane)
    ledger = _ledger(tmp_path)

    def _launch_transient(issue_id, name, html):
        with Session(engine) as s:
            s.add(Run(user_id="u", program_id=pid, plane_issue_id=issue_id,
                      status=RunStatus.failed, failure_class="transient",
                      created_ts=1.0, updated_ts=2.0))
            s.commit()
        return LaunchOutcome(issue_id=issue_id, success=False, severity="HIGH")

    res = program_tick_drive(engine, plane, pid, launch=_launch_transient, ledger=ledger)
    assert res.failed == [ids[0]] and res.halted is False
    # the deferral carries its class under a key of its OWN: loom/ui/feed.py selects
    # operator failure rows on detail["failure_class"], and an event whose meaning is
    # "this is NOT a halt, the reconciler owns it" must never render as a failure card
    for ev in _kinds(ledger, event_program_halt_deferred):
        assert "failure_class" not in ev["detail"]
    with Session(engine) as s:
        assert list_halts(s, pid) == []
    deferred = _kinds(ledger, event_program_halt_deferred)
    assert deferred[0]["detail"]["deferred_failure_class"] == "transient"


def test_substrate_repause_releases_the_halt_it_invalidates(tmp_path, monkeypatch):
    """A halt latched on a run the reconciler later reclassifies as a substrate-limit
    pause is released (typed program_halt_released); other halts stay."""
    _on(monkeypatch, "PROGRAM_DURABLE_HALT")
    from loom.core.reconciler import repause_misclassified_substrate_runs

    engine, plane = _engine(tmp_path), FakePlane()
    pid, ids = _diamond(engine, plane)
    ledger = _ledger(tmp_path)

    def _launch_work(issue_id, name, html):
        with Session(engine) as s:
            s.add(Run(run_id="limited", user_id="u", program_id=pid, plane_issue_id=issue_id,
                      status=RunStatus.failed, failure_class="work",
                      created_ts=1.0, updated_ts=2.0))
            s.commit()
        return LaunchOutcome(issue_id=issue_id, success=False, severity="HIGH")

    res = program_tick_drive(engine, plane, pid, launch=_launch_work, ledger=ledger)
    assert res.halted is True
    ledger.append(kind="work_failure", run_id="limited",
                  detail={"error": "You've hit your weekly limit. resets 3pm (America/New_York)"})
    assert repause_misclassified_substrate_runs(engine, ledger=ledger) == ["limited"]
    with Session(engine) as s:
        assert get_halt(s, pid) is None
    rel = _kinds(ledger, event_program_halt_released)
    assert rel[0]["detail"] == {"program_id": pid, "halt_issue": ids[0],
                                "halt_reason": HALT_HIGH_SEVERITY,
                                "released_by": "substrate_repause", "run_id": "limited"}


def test_resume_reports_pre_acknowledged_blockers_honestly(tmp_path, monkeypatch, capsys):
    """A held program with failed nodes (never halted): resume pre-acknowledges every
    node that WOULD halt the program on its first tick — executor.halting_blockers,
    the same predicate the tick records halts from, so one resume is enough — and
    says so; never 'cleared durable halt' for a halt that did not exist."""
    _on(monkeypatch, "PROGRAM_DURABLE_HALT")
    engine, plane = _engine(tmp_path), FakePlane()
    plan = _uc_plan("ack-1", ["uc-a"])
    plan.issues += [_issue("B", advances=["uc-a"]), _issue("L", advances=["uc-a"])]
    plan.edges = [(0, 1)]
    res = persist_plan(plan, plane, engine)
    pid, ids = res.program_id, res.issue_ids
    _fail(engine, plane, pid, ids, 0, 2, done=())
    with Session(engine) as s:
        set_hold(s, program_id=pid, reason="x")
    ledger = _ledger(tmp_path)
    assert main(["resume", "--program", pid], engine=engine, ledger=ledger) == 0
    out = capsys.readouterr().out
    assert "cleared durable halt" not in out and "acknowledged 2 failed blocker(s)" in out
    ev = _kinds(ledger, event_program_halt_cleared)[0]["detail"]
    assert ev["acknowledged"] == [] and ev["pre_acknowledged"] == sorted([ids[0], ids[2]])
    with Session(engine) as s:
        rows = list_halts(s, pid)
        # written ACKNOWLEDGED in one transaction — never halted-then-cleared, so an
        # interrupted resume can leave no halt the operator did not cause
        assert [r.halt_issue for r in rows] == sorted([ids[0], ids[2]])
        assert not any(r.halted for r in rows) and all(r.acknowledged_at > 0 for r in rows)
    # and ONE resume is enough: the next tick re-derives the same blockers and halts
    # on none of them
    assert program_tick_drive(engine, plane, pid, launch=_Launch()).halted is False


def test_single_owner_repo_key_normalizes_git_suffix_and_slash(tmp_path, monkeypatch):
    _on(monkeypatch, "PROGRAM_SINGLE_OWNER")
    engine, plane = _engine(tmp_path), FakePlane()
    persist_plan(_uc_plan("k-1", ["uc-alpha"], repo="https://github.com/o/plumtrack"), plane, engine)
    for variant in ("https://github.com/o/plumtrack.git", "https://github.com/o/plumtrack/",
                    "HTTPS://github.com/o/PlumTrack", "git@github.com:o/plumtrack.git",
                    "git@github.com:o/plumtrack"):
        with pytest.raises(SingleOwnerConflict):
            persist_plan(_uc_plan("k-2", ["uc-alpha"], repo=variant), plane, engine)


def test_resume_refuses_to_create_a_second_active_owner(tmp_path, monkeypatch, capsys):
    _on(monkeypatch, "PROGRAM_SINGLE_OWNER")
    engine, plane = _engine(tmp_path), FakePlane()
    o1 = persist_plan(_uc_plan("o1", ["uc-alpha"]), plane, engine)
    with Session(engine) as s:
        set_hold(s, program_id=o1.program_id, reason="superseded")
    o2 = persist_plan(_uc_plan("o2", ["uc-alpha"]), plane, engine)
    ledger = _ledger(tmp_path)
    assert main(["resume", "--program", o1.program_id], engine=engine, ledger=ledger) == 1
    assert o2.program_id in capsys.readouterr().err
    refused = _kinds(ledger, event_program_single_owner_refused)
    assert refused[0]["detail"]["stage"] == "resume"
    with Session(engine) as s:
        assert get_hold(s, o1.program_id) is not None  # still held
    # once o2 is held, o1 resumes
    with Session(engine) as s:
        set_hold(s, program_id=o2.program_id, reason="superseded")
    assert main(["resume", "--program", o1.program_id], engine=engine, ledger=ledger) == 0


@pytest.mark.usefixtures("plane_board")
def test_run_cli_reports_single_owner_refusal_as_exit_1(tmp_path, monkeypatch, capsys):
    # REQUIRE_BRIEF_CHECKOUT defaults on and fires before persist; this brief carries no
    # checkout, so pin it off here to keep asserting the single-owner refusal.
    monkeypatch.setenv("REQUIRE_BRIEF_CHECKOUT", "false")
    _on(monkeypatch, "PROGRAM_SINGLE_OWNER")
    engine, plane = _engine(tmp_path), FakePlane()
    _diamond(engine, plane, slug="cli-same")
    plan = ProgramPlan(
        brief=ProgramBrief(goal="cli goal", config_answers={"program": "cli-same", "repo": REPO}),
        issues=[_issue("A")],
    )
    brief_path = tmp_path / "brief.json"
    brief_path.write_text(plan.brief.model_dump_json())

    def transport(prompt):
        if "PLAN_REVIEWER" in prompt["system_brief"]:
            return '{"approved": true}'
        return plan.model_dump_json()

    ledger = _ledger(tmp_path)
    rc = main(["run", "--brief", str(brief_path)], transport=transport,
              plane_client=plane, engine=engine, ledger=ledger)
    assert rc == 1
    assert "already has an active owner" in capsys.readouterr().err
    assert event_program_single_owner_refused in {e["kind"] for e in ledger.read()}


def test_persist_cli_reports_single_owner_refusal_as_exit_1(tmp_path, monkeypatch, capsys):
    _on(monkeypatch, "PROGRAM_SINGLE_OWNER")
    engine, plane = _engine(tmp_path), FakePlane()
    persist_plan(_uc_plan("p-1", ["uc-alpha"]), plane, engine)
    path = tmp_path / "plan.json"
    path.write_text(_uc_plan("p-2", ["uc-alpha"]).model_dump_json())
    assert main(["persist", "--plan", str(path)], plane_client=plane, engine=engine) == 1
    assert "already has an active owner" in capsys.readouterr().err
    assert event_program_single_owner_refused in {e["kind"] for e in _ledger(tmp_path).read()}


def test_config_knob_pins(monkeypatch):
    cfg = config_mod.config()
    assert cfg.program_durable_halt is False and cfg.program_single_owner is False
    monkeypatch.setenv("PROGRAM_DURABLE_HALT", "true")
    monkeypatch.setenv("PROGRAM_SINGLE_OWNER", "TRUE")
    config_mod.reset_config()
    cfg = config_mod.config()
    assert cfg.program_durable_halt is True and cfg.program_single_owner is True


# ── red-review regression locks (2026-09-15 round 1) ─────────────────────


def test_derived_halt_catches_a_failure_from_an_EARLIER_process(tmp_path, monkeypatch):
    """The #384 population: a program whose node was stamped failed by an earlier
    process (or off the executor loop, e.g. the DAG-panel refresh) carries NO
    in-process launch outcome for the tick to halt on. The halt is DERIVED from the
    durable node/run state, so an edgeless sibling is never admitted beside it."""
    _on(monkeypatch, "PROGRAM_DURABLE_HALT")
    engine, plane = _engine(tmp_path), FakePlane()
    plan = _uc_plan("edgeless-1", ["uc-edgeless"])
    plan.issues.append(_issue("E", advances=["uc-edgeless"]))  # no edges at all
    res = persist_plan(plan, plane, engine)
    pid, ids = res.program_id, res.issue_ids
    _fail(engine, plane, pid, ids, 0, done=())  # A failed in a PREVIOUS process
    ledger, L = _ledger(tmp_path), _Launch()

    out = program_tick_drive(engine, plane, pid, launch=L, ledger=ledger)

    assert out.halted is True and out.halt_issue == ids[0] and L.calls == []
    with Session(engine) as s:
        assert get_halt(s, pid).reason == HALT_FAILED_NODE
    assert len(_kinds(ledger, event_program_halt_recorded)) == 1


def test_execute_program_classifies_the_run_the_seam_named(tmp_path, monkeypatch):
    """execute_program must classify the run of record the launch seam NAMED, not the
    latest failed row by updated_ts: a stale transient row (a reconciler touch bumps
    updated_ts) would otherwise defer the halt of a work-class failure — the #384
    regression, through the other driver."""
    _on(monkeypatch, "PROGRAM_DURABLE_HALT")
    engine, plane = _engine(tmp_path), FakePlane()
    pid, ids = _diamond(engine, plane)
    with Session(engine) as s:
        s.add(Run(run_id="stale", user_id="u", program_id=pid, plane_issue_id=ids[0],
                  status=RunStatus.failed, failure_class="transient",
                  created_ts=1.0, updated_ts=99.0))  # newest by updated_ts
        s.add(Run(run_id="of-record", user_id="u", program_id=pid, plane_issue_id=ids[0],
                  status=RunStatus.failed, failure_class="work",
                  created_ts=2.0, updated_ts=3.0))
        s.commit()

    def _launch(issue_id, name, html):
        return LaunchOutcome(issue_id=issue_id, success=False, severity="HIGH",
                             run_id="of-record")

    res = execute_program(engine, plane, pid, launch=_launch, escalate=lambda o: None,
                          ledger=_ledger(tmp_path))
    assert res.halted is True
    with Session(engine) as s:
        assert get_halt(s, pid).reason == HALT_HIGH_SEVERITY


def test_runner_launch_carries_the_run_id_of_record(tmp_path):
    """The production launch seam names its run on BOTH terminal branches — the field
    LaunchOutcome.run_id (B61) existed for this and the seam never filled it, which is
    why the halt path could not ask about the right run."""
    from loom.plan.execute_bindings import runner_launch

    def _create(engine, rnr, *, user_id, repo_url, need, now, program_id=None,
                plane_issue_id=None, brief=None):
        return "run-42"

    for status, success in ((RunStatus.done, True), (RunStatus.failed, False)):
        launch = runner_launch(
            None, None, user_id="u", repo_url="acme/widget", now=lambda: 0.0,
            poll_status=lambda _rid, _s=status: _s, sleep=lambda s: None,
            create_run=_create, emit_prefix=lambda _r: None,
        )
        out = launch("i1", "name", "<p>html</p>")
        assert out.success is success and out.run_id == "run-42"


def test_dead_blocked_yields_to_a_LIVE_sibling_run(tmp_path, monkeypatch):
    """A tick that launches nothing because a sibling's run is already LIVE is not a
    dead program: the "something launchable remains" guard keeps it out of the
    dead-blocked verdict, so a live program is never durably HELD out of the fleet."""
    _on(monkeypatch, "PROGRAM_DURABLE_HALT")
    engine, plane = _engine(tmp_path), FakePlane()
    plan = _uc_plan("live-1", ["uc-live"])
    plan.issues += [_issue("B", advances=["uc-live"]), _issue("C", advances=["uc-live"])]
    plan.edges = [(0, 1)]
    res = persist_plan(plan, plane, engine)
    pid, ids = res.program_id, res.issue_ids
    _fail(engine, plane, pid, ids, 0, done=())      # A failed -> B dead-blocked
    assert main(["resume", "--program", pid], engine=engine) == 0  # acknowledge A
    _stamp(engine, pid, ids[2], RunStatus.running)  # C is LIVE
    with Session(engine) as s:
        s.add(Run(run_id="live-c", user_id="u", program_id=pid, plane_issue_id=ids[2],
                  status=RunStatus.running, created_ts=1.0, updated_ts=1.0))
        s.commit()
    ledger = _ledger(tmp_path)

    advance_idle_programs(engine, None, plane, ledger=ledger,
                          launch_factory=lambda *a: _Launch())

    assert _kinds(ledger, event_program_dead_blocked) == []
    with Session(engine) as s:
        assert get_hold(s, pid) is None


def test_live_run_and_reconciler_owned_failure_keep_an_issue_unfinished(tmp_path, monkeypatch):
    """The two ownership carve-outs: a terminal node row with a LIVE run, and a latest
    failure of a reconciler-owned class, both leave the issue UNFINISHED — otherwise
    the program releases its deliverables while a run executes or a requeue is
    pending, and a competing program can be persisted over live work."""
    _on(monkeypatch, "PROGRAM_SINGLE_OWNER")
    from loom.plan.persist import dead_blocked_issue_ids, unfinished_issue_ids, would_own

    engine, plane = _engine(tmp_path), FakePlane()
    plan = _uc_plan("live-2", ["uc-live2"])
    plan.issues.append(_issue("B", advances=["uc-live2"]))
    plan.edges = [(0, 1)]
    res = persist_plan(plan, plane, engine)
    pid, ids = res.program_id, res.issue_ids
    _fail(engine, plane, pid, ids, 0, done=())
    _stamp(engine, pid, ids[1], RunStatus.failed)  # node row says terminal
    with Session(engine) as s:
        s.add(Run(run_id="live-b", user_id="u", program_id=pid, plane_issue_id=ids[1],
                  status=RunStatus.running, created_ts=1.0, updated_ts=1.0))
        s.commit()
        assert ids[1] in unfinished_issue_ids(s, pid)  # live run beats the node row
        assert ids[1] not in dead_blocked_issue_ids(s, pid)  # and is not dead-blocked
        assert would_own(s, pid) is True
    # now the run is a TRANSIENT failure the reconciler will requeue: still unfinished
    # (the terminal node row does NOT end it), so the work is not written off
    with Session(engine) as s:
        row = s.exec(select(Run).where(Run.run_id == "live-b")).one()
        row.status, row.failure_class = RunStatus.failed, "transient"
        s.add(row)
        s.commit()
        assert ids[1] in unfinished_issue_ids(s, pid)
    # a WORK-class failure of the same run finishes it: nothing launchable remains
    with Session(engine) as s:
        row = s.exec(select(Run).where(Run.run_id == "live-b")).one()
        row.failure_class = "work"
        s.add(row)
        s.commit()
        assert ids[1] not in unfinished_issue_ids(s, pid)
        assert would_own(s, pid) is False


def test_transient_blocker_is_never_a_dead_blocker(tmp_path, monkeypatch):
    """A blocker whose failure the reconciler owns is about to be requeued — declaring
    its dependents dead would apply a work-class disposition to a transient failure."""
    _on(monkeypatch, "PROGRAM_DURABLE_HALT")
    from loom.plan.persist import dead_blocked_issue_ids

    engine, plane = _engine(tmp_path), FakePlane()
    plan = _uc_plan("trans-1", ["uc-trans"])
    plan.issues.append(_issue("B", advances=["uc-trans"]))
    plan.edges = [(0, 1)]
    res = persist_plan(plan, plane, engine)
    pid, ids = res.program_id, res.issue_ids
    _fail(engine, plane, pid, ids, 0, done=())
    with Session(engine) as s:
        s.add(Run(run_id="t1", user_id="u", program_id=pid, plane_issue_id=ids[0],
                  status=RunStatus.failed, failure_class="transient",
                  created_ts=1.0, updated_ts=1.0))
        s.commit()
        assert dead_blocked_issue_ids(s, pid) == {}


def test_halted_skip_is_reported_once_per_halt_epoch(tmp_path, monkeypatch):
    """A halt stands until an operator resumes while the server loop consults it every
    liveness beat: the skip is reported once per HALT EPOCH (not per tick), and a
    re-halt after an acknowledgement reports again."""
    _on(monkeypatch, "PROGRAM_DURABLE_HALT")
    engine, plane = _engine(tmp_path), FakePlane()
    pid, ids = _diamond(engine, plane)
    _fail(engine, plane, pid, ids, 1)
    ledger = _ledger(tmp_path)
    for _ in range(20):
        assert program_tick_drive(engine, plane, pid, launch=_Launch(),
                                  ledger=ledger).halted is True
    assert len(_kinds(ledger, event_program_halted_skip)) == 1
    assert main(["resume", "--program", pid], engine=engine, ledger=ledger) == 0
    _stamp(engine, pid, ids[2], RunStatus.failed)  # a NEW failure: a new halt epoch
    program_tick_drive(engine, plane, pid, launch=_Launch(), ledger=ledger)
    program_tick_drive(engine, plane, pid, launch=_Launch(), ledger=ledger)
    assert len(_kinds(ledger, event_program_halted_skip)) == 2


def test_status_halt_lines_are_knob_gated(tmp_path, monkeypatch):
    """With the knob off no halt is ENFORCED, so the status surface must not report
    halts written by an earlier knob-on window — it would contradict the behavior."""
    _on(monkeypatch, "PROGRAM_DURABLE_HALT")
    engine, plane = _engine(tmp_path), FakePlane()
    pid, ids = _diamond(engine, plane)
    _fail(engine, plane, pid, ids, 1)
    program_tick_drive(engine, plane, pid, launch=_Launch())
    assert "HALTED" in render_status(pid, engine=engine, plane_client=plane)
    monkeypatch.setenv("PROGRAM_DURABLE_HALT", "false")
    config_mod.reset_config()
    assert "HALTED" not in render_status(pid, engine=engine, plane_client=plane)


def test_substrate_release_acknowledges_and_keeps_provenance(tmp_path, monkeypatch):
    """The reconciler's release is an ACKNOWLEDGEMENT, never a delete: the row keeps
    its reason + evidence (the halt's provenance) and its acknowledged epoch, so a
    stale re-derivation cannot re-halt on the same evidence."""
    _on(monkeypatch, "PROGRAM_DURABLE_HALT")
    from loom.core.reconciler import repause_misclassified_substrate_runs

    engine, plane = _engine(tmp_path), FakePlane()
    pid, _ids = _diamond(engine, plane)
    ledger = _ledger(tmp_path)

    def _launch_work(issue_id, name, html):
        with Session(engine) as s:
            s.add(Run(run_id="limited-2", user_id="u", program_id=pid,
                      plane_issue_id=issue_id, status=RunStatus.failed,
                      failure_class="work", created_ts=1.0, updated_ts=2.0))
            s.commit()
        return LaunchOutcome(issue_id=issue_id, success=False, severity="HIGH",
                             run_id="limited-2")

    program_tick_drive(engine, plane, pid, launch=_launch_work, ledger=ledger)
    with Session(engine) as s:
        assert get_halt(s, pid) is not None
    ledger.append(kind="work_failure", run_id="limited-2",
                  detail={"error": "You've hit your weekly limit. resets 3pm (America/New_York)"})
    assert repause_misclassified_substrate_runs(
        engine, ledger=ledger, now=lambda: 500.0) == ["limited-2"]
    with Session(engine) as s:
        rows = list_halts(s, pid)
        assert len(rows) == 1 and rows[0].halted is False
        assert rows[0].reason == HALT_HIGH_SEVERITY  # provenance kept
        assert rows[0].evidence_run_id == "limited-2" and rows[0].acknowledged_at == 500.0
    assert len(_kinds(ledger, event_program_halt_released)) == 1


def test_substrate_release_never_touches_a_halt_latched_on_another_run(tmp_path, monkeypatch):
    """Only the halt whose OWN evidence run was reclassified is released — a legitimate
    halt latched on an earlier run keeps standing."""
    _on(monkeypatch, "PROGRAM_DURABLE_HALT")
    from loom.core.reconciler import repause_misclassified_substrate_runs
    from loom.plan.edges import record_halt

    engine, plane = _engine(tmp_path), FakePlane()
    pid, ids = _diamond(engine, plane)
    with Session(engine) as s:
        record_halt(s, program_id=pid, reason=HALT_HIGH_SEVERITY, halt_issue=ids[0],
                    evidence_run_id="run-A", failed_at=1.0)
        s.add(Run(run_id="run-B", user_id="u", program_id=pid, plane_issue_id=ids[0],
                  status=RunStatus.failed, failure_class="work",
                  created_ts=1.0, updated_ts=2.0))
        s.commit()
    ledger = _ledger(tmp_path)
    ledger.append(kind="work_failure", run_id="run-B",
                  detail={"error": "You've hit your weekly limit. resets 3pm (America/New_York)"})
    assert repause_misclassified_substrate_runs(
        engine, ledger=ledger, now=lambda: 500.0) == ["run-B"]
    with Session(engine) as s:
        assert get_halt(s, pid) is not None and get_halt(s, pid).evidence_run_id == "run-A"
    assert _kinds(ledger, event_program_halt_released) == []
    # and the declined release is TYPED: an operator who expected the un-halt is told
    # which run actually owns the halt (no silent no-op)
    declined = _kinds(ledger, event_program_halt_release_declined)
    assert len(declined) == 1
    assert declined[0]["detail"]["halt_evidence_run_id"] == "run-A"
    assert declined[0]["detail"]["repaused_run_id"] == "run-B"


# ── ownership: identity, shapes, addresses ───────────────────────────────


def test_positional_use_case_ids_never_establish_ownership(tmp_path, monkeypatch):
    """`uc-1` is brief-local NUMBERING, not an identity (brief_shape normalizes every
    scenario id into the uc- vocabulary), so two unrelated programs that both number
    from 1 must not collide — otherwise the second real program on a repo can never be
    persisted. A DESCRIPTIVE shared id still refuses."""
    _on(monkeypatch, "PROGRAM_SINGLE_OWNER")
    engine, plane = _engine(tmp_path), FakePlane()
    persist_plan(_uc_plan("auth-refactor", ["uc-1", "uc-auth-token"]), plane, engine)
    res = persist_plan(_uc_plan("docs-refresh", ["uc-1", "uc-2"]), plane, engine)
    assert res.program_id in plane._projects  # positional overlap is not an overlap
    with pytest.raises(SingleOwnerConflict) as exc:
        persist_plan(_uc_plan("third", ["uc-1", "uc-auth-token"]), plane, engine)
    assert exc.value.owners[0]["overlap"] == ["uc-auth-token"]  # the identifying id only


def test_empty_slug_never_owns_another_empty_slug_on_resume(tmp_path, monkeypatch):
    """A ProgramSource with no stored brief has slug "" — it names no target, so it can
    never be the slug-owner that refuses another program's resume."""
    _on(monkeypatch, "PROGRAM_SINGLE_OWNER")
    from loom.plan.edges import ProgramSource

    engine, plane = _engine(tmp_path), FakePlane()
    one = persist_plan(_uc_plan("slugless-1", ["uc-s1"]), plane, engine)
    two = persist_plan(_uc_plan("slugless-2", ["uc-s2"]), plane, engine)
    with Session(engine) as s:
        for pid in (one.program_id, two.program_id):
            row = s.get(ProgramSource, pid)
            row.brief_json = ""
            s.add(row)
        set_hold(s, program_id=two.program_id, reason="x")
        s.commit()
    assert main(["resume", "--program", two.program_id], engine=engine) == 0


def test_unparseable_stored_brief_is_typed_never_a_traceback(tmp_path, monkeypatch):
    """ProgramBrief is extra='forbid', so a rolled-back or newer-loom field makes a
    STORED brief invalid. A stored shape defect must not kill persist or resume (the
    only documented un-halt): the reader falls back to an empty brief and says so."""
    _on(monkeypatch, "PROGRAM_SINGLE_OWNER")
    from loom.core.events import event_program_source_brief_unparseable
    from loom.plan.edges import ProgramSource

    engine, plane = _engine(tmp_path), FakePlane()
    owner = persist_plan(_uc_plan("broken-1", ["uc-broken"]), plane, engine)
    with Session(engine) as s:
        row = s.get(ProgramSource, owner.program_id)
        row.brief_json = '{"goal": "x", "unknown_legacy_field": 1}'
        s.add(row)
        s.commit()
    ledger = _ledger(tmp_path)
    plan = _uc_plan("broken-2", ["uc-broken"])
    path = tmp_path / "plan.json"
    path.write_text(plan.model_dump_json())
    # exit 1 (the owner still owns: its deliverables come from its issue_advances
    # rows, not only from the unreadable brief) — a typed refusal, NOT a traceback
    assert main(["persist", "--plan", str(path)], plane_client=plane, engine=engine) == 1
    notes = _kinds(ledger, event_program_source_brief_unparseable)
    assert notes and notes[0]["detail"]["program_id"] == owner.program_id
    with Session(engine) as s:
        set_hold(s, program_id=owner.program_id, reason="x")
    assert main(["resume", "--program", owner.program_id], engine=engine,
                ledger=ledger) == 0


def test_repo_key_strips_credentials_and_keeps_local_path_case(tmp_path, monkeypatch):
    """One repo, one owner key: a credentialed https remote is the SAME repo as the
    bare one. A local path is not case-folded — on the production Linux box
    /srv/git/Loom and /srv/git/loom are two different repositories."""
    from loom.plan.persist import repo_key

    assert repo_key("https://user:tok@github.com/o/r.git") == "github.com/o/r"
    assert repo_key("https://github.com/o/r") == "github.com/o/r"
    assert repo_key("git@github.com:o/R.git") == "github.com/o/r"
    assert repo_key("/srv/git/Loom") != repo_key("/srv/git/loom")
    assert repo_key("/srv/git/loom.git/") == "/srv/git/loom"

    _on(monkeypatch, "PROGRAM_SINGLE_OWNER")
    engine, plane = _engine(tmp_path), FakePlane()
    persist_plan(_uc_plan("cred-1", ["uc-cred"], repo="https://github.com/o/cred"),
                 plane, engine)
    with pytest.raises(SingleOwnerConflict):
        persist_plan(_uc_plan("cred-2", ["uc-cred"],
                              repo="https://user:tok@github.com/o/cred.git"), plane, engine)


# ── red-review regression locks (2026-09-15 round 2) ─────────────────────


def test_execute_program_halts_on_a_failure_from_an_EARLIER_process(tmp_path, monkeypatch):
    """The `execute` CLI is a second admission path: a node that failed in an earlier
    process has no in-process outcome, so the halt must be DERIVED before the entry
    consult — otherwise this driver re-launches the failed node and reports success
    (#384 through the other driver)."""
    _on(monkeypatch, "PROGRAM_DURABLE_HALT")
    engine, plane = _engine(tmp_path), FakePlane()
    pid, ids = _diamond(engine, plane)
    _fail(engine, plane, pid, ids, 0, done=())  # A failed in a PREVIOUS process
    with Session(engine) as s:
        s.add(Run(run_id="old", user_id="u", program_id=pid, plane_issue_id=ids[0],
                  status=RunStatus.failed, failure_class="work",
                  created_ts=1.0, updated_ts=2.0))
        s.commit()
    L = _Launch()
    res = execute_program(engine, plane, pid, launch=L, escalate=lambda o: None,
                          ledger=_ledger(tmp_path))
    assert res.halted is True and L.calls == []
    with Session(engine) as s:
        assert get_halt(s, pid).halt_issue == ids[0]


def test_exhausted_requeue_is_terminal_work_and_halts(tmp_path, monkeypatch):
    """reconciler.requeue_failed_runs GIVES UP at REQUEUE_MAX_ATTEMPTS and leaves the
    row failed/transient forever. A class-only ownership test would defer the halt of a
    node nothing will ever retry — a zombie program whose siblings keep launching. The
    ownership test is therefore LIVE: unexhausted transient defers, exhausted halts."""
    _on(monkeypatch, "PROGRAM_DURABLE_HALT")
    engine, plane = _engine(tmp_path), FakePlane()
    pid, ids = _diamond(engine, plane)
    _fail(engine, plane, pid, ids, 1, done=())
    with Session(engine) as s:
        s.add(Run(run_id="t-live", user_id="u", program_id=pid, plane_issue_id=ids[1],
                  status=RunStatus.failed, failure_class="transient", attempts=0,
                  created_ts=1.0, updated_ts=2.0))
        s.commit()
    assert program_tick_drive(engine, plane, pid, launch=_Launch()).halted is False
    with Session(engine) as s:
        row = s.exec(select(Run).where(Run.run_id == "t-live")).one()
        row.attempts = config_mod.config().requeue_max_attempts  # ceiling reached
        s.add(row)
        s.commit()
    res = program_tick_drive(engine, plane, pid, launch=_Launch())
    assert res.halted is True and res.halt_issue == ids[1]


def test_halt_path_never_downgrades_a_terminal_node_row(tmp_path, monkeypatch):
    """execute_program's halt path stamps `queued` over every unlaunched edge-universe
    node. The durable predicates read program_nodes.status, so resurrecting a node that
    is already DONE (or failed) in that mirror falsifies every one of them."""
    _on(monkeypatch, "PROGRAM_DURABLE_HALT")
    engine, plane = _engine(tmp_path), FakePlane()
    pid, ids = _diamond(engine, plane)
    # C is DONE from an earlier process (not a halting blocker, so the drive proceeds);
    # B fails HIGH in THIS pass, which is what reaches _stamp_remaining_blocked
    _fail(engine, plane, pid, ids, done=(0, 2))
    res = execute_program(engine, plane, pid, launch=_Launch({ids[1]: (False, "HIGH")}),
                          escalate=lambda o: None, ledger=_ledger(tmp_path))
    assert res.halted is True and res.halt_issue == ids[1]
    with Session(engine) as s:
        rows = {n.issue_id: n.status for n in list_program_nodes(s, pid)}
        assert rows[ids[2]] == RunStatus.done.value  # never downgraded to queued
        assert rows[ids[3]] == RunStatus.queued.value  # row-less nodes still stamped


def test_halt_evidence_is_the_run_the_seam_named(tmp_path, monkeypatch):
    """The halt latches on the run the launch seam NAMED, not on the newest row by
    updated_ts (a reconciler touch moves that). Otherwise the reconciler's release —
    which matches on evidence_run_id — misses: a quota exhaustion would leave the
    program durably halted, and a repause of the stale run would falsely release a
    genuine work-failure halt."""
    _on(monkeypatch, "PROGRAM_DURABLE_HALT")
    from loom.core.reconciler import repause_misclassified_substrate_runs

    engine, plane = _engine(tmp_path), FakePlane()
    pid, _ids = _diamond(engine, plane)
    ledger = _ledger(tmp_path)

    def _launch(issue_id, name, html):
        with Session(engine) as s:
            s.add(Run(run_id="stale", user_id="u", program_id=pid, plane_issue_id=issue_id,
                      status=RunStatus.failed, failure_class="work",
                      created_ts=1.0, updated_ts=99.0))
            s.add(Run(run_id="of-record", user_id="u", program_id=pid,
                      plane_issue_id=issue_id, status=RunStatus.failed,
                      failure_class="work", created_ts=2.0, updated_ts=3.0))
            s.commit()
        return LaunchOutcome(issue_id=issue_id, success=False, severity="HIGH",
                             run_id="of-record")

    program_tick_drive(engine, plane, pid, launch=_launch, ledger=ledger)
    with Session(engine) as s:
        assert get_halt(s, pid).evidence_run_id == "of-record"
    # and the release matches on it: the run of record was a substrate limit
    ledger.append(kind="work_failure", run_id="of-record",
                  detail={"error": "You've hit your weekly limit. resets 3pm (America/New_York)"})
    repause_misclassified_substrate_runs(engine, ledger=ledger, now=lambda: 500.0)
    with Session(engine) as s:
        assert get_halt(s, pid) is None
    assert len(_kinds(ledger, event_program_halt_released)) == 1


def test_a_high_failure_records_its_halt_even_with_nothing_else_unfinished(
        tmp_path, monkeypatch):
    """A HIGH failure the launch seam JUST reported is fresh evidence and records
    unconditionally. The "nothing unfinished" suppression belongs to the DERIVED path
    alone, because admission is decided from PLANE state, which can disagree with the
    node mirror: here the Cancelled write-back fails (best-effort, by design), so the
    issue is still admissible while its row reads terminal — suppressing the halt would
    let the next pass relaunch the failed node forever."""
    _on(monkeypatch, "PROGRAM_DURABLE_HALT")
    engine, plane = _engine(tmp_path), FakePlane()
    plan = _uc_plan("last-1", ["uc-last"])
    res = persist_plan(plan, plane, engine)
    pid, ids = res.program_id, res.issue_ids
    L = _Launch({ids[0]: (False, "HIGH")})
    out = program_tick_drive(engine, plane, pid, launch=L, ledger=_ledger(tmp_path))
    assert out.failed == [ids[0]] and out.halted is True
    with Session(engine) as s:
        assert get_halt(s, pid).halt_issue == ids[0]
    # and the next pass admits nothing, whatever Plane says about the issue
    _plane_state(plane, pid, ids[0], "Backlog")
    L2 = _Launch()
    assert program_tick_drive(engine, plane, pid, launch=L2).halted is True
    assert L2.calls == []


def test_idle_advance_survives_an_unparseable_stored_brief(tmp_path, monkeypatch):
    """One program with a stored brief that no longer validates must not kill the whole
    idle pass: the tolerant reader emits the typed note and every OTHER program still
    ticks."""
    _on(monkeypatch, "PROGRAM_DURABLE_HALT")
    from loom.core.events import event_program_source_brief_unparseable
    from loom.plan.edges import ProgramSource

    engine, plane = _engine(tmp_path), FakePlane()
    broken = persist_plan(_uc_plan("idle-broken", ["uc-ib"]), plane, engine)
    healthy = persist_plan(_uc_plan("idle-healthy", ["uc-ih"]), plane, engine)
    with Session(engine) as s:
        row = s.get(ProgramSource, broken.program_id)
        row.brief_json = '{"goal": "x", "unknown_legacy_field": 1}'
        s.add(row)
        s.commit()
    ledger = _ledger(tmp_path)
    L = _Launch()
    advance_idle_programs(engine, None, plane, ledger=ledger, launch_factory=lambda *a: L)
    assert healthy.issue_ids[0] in L.calls
    notes = _kinds(ledger, event_program_source_brief_unparseable)
    assert notes and notes[0]["detail"]["program_id"] == broken.program_id


def test_the_skip_event_is_never_lost_to_the_epoch_latch(tmp_path, monkeypatch):
    """The epoch latch is written AFTER the event: a ledger that fails must not consume
    the halt's only "consulted and admitted nothing" record."""
    _on(monkeypatch, "PROGRAM_DURABLE_HALT")
    engine, plane = _engine(tmp_path), FakePlane()
    pid, ids = _diamond(engine, plane)
    _fail(engine, plane, pid, ids, 1)
    real = _ledger(tmp_path)

    class _Boom:
        def __init__(self):
            self.armed = True

        def append(self, **kw):
            if self.armed and kw.get("kind") == event_program_halted_skip:
                self.armed = False
                raise OSError("ledger write failed")
            real.append(**kw)

        def read(self):
            return real.read()

    boom = _Boom()
    with pytest.raises(OSError):
        program_tick_drive(engine, plane, pid, launch=_Launch(), ledger=boom)
    # the epoch is NOT latched: the next healthy tick still reports the skip
    program_tick_drive(engine, plane, pid, launch=_Launch(), ledger=real)
    assert len(_kinds(real, event_program_halted_skip)) == 1


@pytest.mark.slow
def test_re_halting_the_SAME_issue_reports_its_skip_again(tmp_path, monkeypatch):
    """ACKNOWLEDGEMENT is the sole reset point of the epoch latch (clear_halt and the
    reconciler's release both clear it), so an acknowledged issue that fails AGAIN is a
    new halt epoch and reports its skip again."""
    _on(monkeypatch, "PROGRAM_DURABLE_HALT")
    engine, plane = _engine(tmp_path), FakePlane()
    pid, ids = _diamond(engine, plane)
    _fail(engine, plane, pid, ids, 1)
    ledger = _ledger(tmp_path)
    program_tick_drive(engine, plane, pid, launch=_Launch(), ledger=ledger)
    assert len(_kinds(ledger, event_program_halted_skip)) == 1
    assert main(["resume", "--program", pid], engine=engine, ledger=ledger) == 0
    # the SAME issue fails again, AFTER the acknowledgement (the epoch is rewound
    # rather than slept past — evidence dated in the future is clamped by design)
    with Session(engine) as s:
        for row in list_halts(s, pid):
            row.acknowledged_at -= 10.0
            s.add(row)
        s.add(Run(run_id="again", user_id="u", program_id=pid, plane_issue_id=ids[1],
                  status=RunStatus.failed, failure_class="work",
                  created_ts=time.time() - 1, updated_ts=time.time() - 1))
        s.commit()
    program_tick_drive(engine, plane, pid, launch=_Launch(), ledger=ledger)
    program_tick_drive(engine, plane, pid, launch=_Launch(), ledger=ledger)
    with Session(engine) as s:
        assert get_halt(s, pid).halt_issue == ids[1]
    assert len(_kinds(ledger, event_program_halted_skip)) == 2


def test_dead_blocked_yields_to_a_dependent_with_a_live_run(tmp_path, monkeypatch):
    """The dependent-side live-run guard: a dependent of a failed blocker that HAS a
    live run (a reconciler requeue in flight) is not dead — declaring it dead would
    hold the program and release its deliverables while a run executes."""
    _on(monkeypatch, "PROGRAM_DURABLE_HALT")
    from loom.plan.persist import dead_blocked_issue_ids

    engine, plane = _engine(tmp_path), FakePlane()
    plan = _uc_plan("livedep-1", ["uc-livedep"])
    plan.issues.append(_issue("B", advances=["uc-livedep"]))
    plan.edges = [(0, 1)]
    res = persist_plan(plan, plane, engine)
    pid, ids = res.program_id, res.issue_ids
    _fail(engine, plane, pid, ids, 0, done=())
    with Session(engine) as s:
        assert dead_blocked_issue_ids(s, pid) == {ids[1]: [ids[0]]}
        s.add(Run(run_id="live-dep", user_id="u", program_id=pid, plane_issue_id=ids[1],
                  status=RunStatus.running, created_ts=1.0, updated_ts=1.0))
        s.commit()
        assert dead_blocked_issue_ids(s, pid) == {}


def test_positional_ids_are_namespaced_by_slug_not_discarded(tmp_path, monkeypatch):
    """A positional id is brief-local NUMBERING: qualified with its owning slug, so two
    unrelated programs never collide on `uc-1` while a re-plan of the SAME program
    still does."""
    from loom.plan.persist import deliverable_keys

    assert deliverable_keys(["uc-1", "uc-auth"], "p1") == {"p1:uc-1": "uc-1",
                                                           "uc-auth": "uc-auth"}
    assert deliverable_keys(["uc1", "UC-07"], "p1") == {"p1:uc1": "uc1", "p1:UC-07": "UC-07"}
    # a program with NO slug names no target: its positional ids key nothing, so two
    # slug-less programs never own each other's uc-1 (the empty-slug invariant)
    assert deliverable_keys(["uc-1", "uc-auth"], "") == {"uc-auth": "uc-auth"}
    _on(monkeypatch, "PROGRAM_SINGLE_OWNER")
    engine, plane = _engine(tmp_path), FakePlane()
    persist_plan(_uc_plan("numbered-a", ["uc-1", "uc-2"]), plane, engine)
    res = persist_plan(_uc_plan("numbered-b", ["uc-1", "uc-2"]), plane, engine)
    assert res.program_id in plane._projects  # different programs, same numbering
    with pytest.raises(SingleOwnerConflict) as exc:  # the SAME program re-planned
        persist_plan(_uc_plan("numbered-a", ["uc-1"]), plane, engine)
    # the operator is shown the BARE id they can find in a brief — the slug-qualified
    # ownership key never leaves the comparison
    assert exc.value.owners[0]["overlap"] == ["uc-1"]
    assert "numbered-a:uc-1" not in str(exc.value)


# ── red-review regression locks (2026-09-15 round 3) ─────────────────────


def test_a_failed_resource_class_run_is_owned_by_nobody_and_halts(tmp_path, monkeypatch):
    """A run stored `failed` with class `resource` (what graph_main writes for a
    transport/network failure) is requeued by NOBODY: the reconciler's requeue accepts
    only transient/environment, and its resource path acts on the resource_paused
    STATUS, so this row's attempts counter never moves. Treating it as reconciler-owned
    deferred its halt forever — a silent zombie that kept admitting its siblings and
    (under single-owner) blocked its own re-plan."""
    _on(monkeypatch, "PROGRAM_DURABLE_HALT", "PROGRAM_SINGLE_OWNER")
    from loom.plan.persist import unfinished_issue_ids, would_own

    engine, plane = _engine(tmp_path), FakePlane()
    pid, ids = _diamond(engine, plane)
    _fail(engine, plane, pid, ids, 1, done=())
    with Session(engine) as s:
        s.add(Run(run_id="net", user_id="u", program_id=pid, plane_issue_id=ids[1],
                  status=RunStatus.failed, failure_class="resource", attempts=0,
                  created_ts=1.0, updated_ts=2.0))
        s.commit()
    L = _Launch()
    res = program_tick_drive(engine, plane, pid, launch=L, ledger=_ledger(tmp_path))
    assert res.halted is True and res.halt_issue == ids[1] and L.calls == []
    with Session(engine) as s:
        assert ids[1] not in unfinished_issue_ids(s, pid)  # nothing will retry it
        assert would_own(s, pid) is True  # C/D are still launchable after a resume


def test_an_unexhausted_transient_is_still_the_reconcilers(tmp_path, monkeypatch):
    """The other side of the same rule: a transient failure inside the requeue ceiling
    is the reconciler's — deferred, never halted (typed program_halt_deferred)."""
    _on(monkeypatch, "PROGRAM_DURABLE_HALT")
    engine, plane = _engine(tmp_path), FakePlane()
    pid, _ids = _diamond(engine, plane)
    ledger = _ledger(tmp_path)

    def _launch(issue_id, name, html):
        with Session(engine) as s:
            s.add(Run(run_id="t", user_id="u", program_id=pid, plane_issue_id=issue_id,
                      status=RunStatus.failed, failure_class="transient", attempts=0,
                      created_ts=1.0, updated_ts=2.0))
            s.commit()
        return LaunchOutcome(issue_id=issue_id, success=False, severity="HIGH", run_id="t")

    assert program_tick_drive(engine, plane, pid, launch=_launch, ledger=ledger).halted is False
    with Session(engine) as s:
        assert list_halts(s, pid) == []
    assert len(_kinds(ledger, event_program_halt_deferred)) == 1


def test_execute_on_a_standing_halt_derives_nothing(tmp_path, monkeypatch):
    """A standing halt short-circuits BEFORE the derivation: the operator's `execute` on
    a parked program must not re-scan the runs table per blocker on every invocation."""
    _on(monkeypatch, "PROGRAM_DURABLE_HALT")
    engine, plane = _engine(tmp_path), FakePlane()
    pid, ids = _diamond(engine, plane)
    _fail(engine, plane, pid, ids, 1)
    ledger = _ledger(tmp_path)
    execute_program(engine, plane, pid, launch=_Launch(), escalate=lambda o: None,
                    ledger=ledger)
    calls: list[str] = []
    import loom.plan.executor as E

    real = E.halting_blockers
    E.halting_blockers = lambda *a, **k: (calls.append("x"), real(*a, **k))[1]
    try:
        res = execute_program(engine, plane, pid, launch=_Launch(), escalate=lambda o: None,
                              ledger=ledger)
    finally:
        E.halting_blockers = real
    assert res.halted is True and calls == []


def test_slug_less_programs_never_own_each_others_positional_ids(tmp_path, monkeypatch):
    """single_owner_conflicts' empty-slug invariant, through the ownership KEY: a
    program with no slug names no target, so its positional ids key nothing. Two
    programs whose stored briefs no longer validate (slug "" via the tolerant read)
    must still be resumable."""
    _on(monkeypatch, "PROGRAM_SINGLE_OWNER")
    from loom.plan.edges import ProgramSource

    engine, plane = _engine(tmp_path), FakePlane()
    one = persist_plan(_uc_plan("pos-1", ["uc-1"]), plane, engine)
    two = persist_plan(_uc_plan("pos-2", ["uc-1"]), plane, engine)
    with Session(engine) as s:
        for pid in (one.program_id, two.program_id):
            row = s.get(ProgramSource, pid)
            row.brief_json = '{"goal": "x", "unknown_legacy_field": 1}'
            s.add(row)
        set_hold(s, program_id=two.program_id, reason="x")
        s.commit()
    assert main(["resume", "--program", two.program_id], engine=engine) == 0


def test_the_refusal_names_the_operators_own_deliverable_id(tmp_path, monkeypatch):
    """The qualified ownership key is internal: the refusal an operator reads names the
    BARE id they can find in a brief, never a synthetic `slug:uc-1`."""
    _on(monkeypatch, "PROGRAM_SINGLE_OWNER")
    engine, plane = _engine(tmp_path), FakePlane()
    persist_plan(_uc_plan("bare-1", ["uc-1", "uc-auth"]), plane, engine)
    with pytest.raises(SingleOwnerConflict) as exc:
        persist_plan(_uc_plan("bare-2", ["uc-auth"]), plane, engine)
    assert exc.value.owners[0]["overlap"] == ["uc-auth"]
    assert ":uc-" not in str(exc.value)


def test_idle_advance_skips_an_unparseable_brief_with_the_knob_off(tmp_path):
    """DARK default: an unreadable stored brief must never become a LAUNCH against the
    empty fallback contract (main failed loud and launched nothing). It is a typed
    per-program skip; every other program still ticks."""
    from loom.core.events import event_program_source_brief_unparseable
    from loom.plan.edges import ProgramSource

    engine, plane = _engine(tmp_path), FakePlane()
    broken = persist_plan(_uc_plan("off-broken", ["uc-ob"]), plane, engine)
    healthy = persist_plan(_uc_plan("off-healthy", ["uc-oh"]), plane, engine)
    with Session(engine) as s:
        row = s.get(ProgramSource, broken.program_id)
        row.brief_json = '{"goal": "x", "unknown_legacy_field": 1}'
        s.add(row)
        s.commit()
    ledger = _ledger(tmp_path)
    L = _Launch()
    advance_idle_programs(engine, None, plane, ledger=ledger, launch_factory=lambda *a: L)
    assert L.calls == [healthy.issue_ids[0]]  # the broken program launched NOTHING
    ticks = {e["detail"]["program_id"]: e["detail"]["reason"]
             for e in _kinds(ledger, event_program_idle_tick)}
    assert ticks[broken.program_id] == "unreadable-brief"
    assert _kinds(ledger, event_program_source_brief_unparseable)


def test_clear_halt_deduplicates_its_pre_acknowledge_ids(tmp_path):
    """clear_halt writes ONE row per pre-acknowledged id, in first-occurrence order,
    whatever the caller passes — the CLI passes a set difference today, but the
    acknowledgement must not depend on that."""
    from loom.plan.edges import clear_halt

    engine = _engine(tmp_path)
    with Session(engine) as s:
        assert clear_halt(s, "p1", pre_acknowledge=["i2", "i1", "i2"],
                          pre_ack_reason="r", now=lambda: 7.0) == []
        rows = list_halts(s, "p1")
    assert [r.halt_issue for r in rows] == ["i1", "i2"]  # list_halts sorts
    assert len(rows) == 2 and all(r.reason == "r" for r in rows)
    assert all(r.acknowledged_at == 7.0 and not r.halted for r in rows)
