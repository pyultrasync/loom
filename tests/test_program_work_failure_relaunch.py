"""program-work-failure-evidence-relaunch (DARK, PROGRAM_WORK_FAILURE_RELAUNCH): a program
issue's FIRST work-class run failure is relaunched exactly once through the same launch
seam, so RELAUNCH_PRIOR_FAILURE attaches the failure evidence to the relaunch's need.

Hermetic: FakePlane + sqlite tmp engine, the REAL runner_launch with a fake create_run
that writes scripted terminal Run rows, injected sleep, tmp_path event ledger.
SIMULATION matrix: E-PWFR-1 .. E-PWFR-7 (nearest rows: scenario 5 wave/DAG
composition, E13/E14 failure meaning).
"""
from __future__ import annotations

import pytest
from sqlmodel import Session

from loom import config as config_mod
from loom.core.events import (
    EventLedger,
    event_program_halt_deferred,
    event_program_work_failure_relaunch_skipped,
    event_program_work_failure_relaunched,
)
from loom.plan import executor as executor_mod
from loom.plan import work_relaunch
from loom.plan.contracts import IssueSpec, ProgramBrief, ProgramPlan
from loom.plan.edges import get_halt, list_program_nodes
from loom.plan.execute_bindings import PriorFailure, render_prior_failure, runner_launch
from loom.plan.executor import HALT_HIGH_SEVERITY, execute_program, program_tick_drive
from loom.plan.persist import persist_plan
from loom.storage import Run, RunStatus, init_db, make_engine
from tests.fakes.plane import FakePlane

pytestmark = pytest.mark.unit

REPO = "https://github.com/o/r.git"
TAIL = "AssertionError: widget missing"
_KNOBS = ("PROGRAM_WORK_FAILURE_RELAUNCH", "RELAUNCH_PRIOR_FAILURE",
          "REFUSE_UNCHANGED_RELAUNCH", "PROGRAM_DURABLE_HALT")


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("LOOM_PROGRAM_LEASE_DIR", str(tmp_path / "leases"))
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "cp.sqlite"))
    monkeypatch.setenv("LOOM_HOME", str(tmp_path / "home"))
    for k in _KNOBS:
        monkeypatch.delenv(k, raising=False)
    config_mod.reset_config()
    yield
    config_mod.reset_config()


def _on(monkeypatch, *knobs: str) -> None:
    for k in knobs:
        monkeypatch.setenv(k, "true")
    config_mod.reset_config()


def _setup(tmp_path):
    tmp_path.mkdir(parents=True, exist_ok=True)
    engine = make_engine(f"sqlite:///{tmp_path}/pwfr.db")
    init_db(engine)
    plane = FakePlane()
    plan = ProgramPlan(
        brief=ProgramBrief(goal="goal pwfr",
                           config_answers={"program": "pwfr", "repo": REPO, "user_id": "u"}),
        issues=[IssueSpec(title="A", need="need-A", complexity="standard",
                          model_hint="haiku", priority="none", acceptance=["acc-A"],
                          estimate_pts=1, scope_tag="s", advances=["uc-a"])],
        edges=[],
    )
    res = persist_plan(plan, plane, engine)
    ledger = EventLedger(tmp_path / "state" / "events.jsonl", now=lambda: 0.0)
    return engine, plane, res.program_id, res.issue_ids[0], ledger


class _ScriptedCreateRun:
    """Inserts one Run row per call with the next scripted (status, failure_class)."""

    def __init__(self, script):
        self.script = list(script)
        self.needs: list[str] = []
        self.run_ids: list[str] = []

    def __call__(self, engine, _runner, *, need, program_id, plane_issue_id, **_kw):
        status, cls = self.script[len(self.needs)]
        run_id = f"run-{len(self.needs) + 1}"
        with Session(engine) as s:
            s.add(Run(run_id=run_id, user_id="u", need=need, program_id=program_id,
                      plane_issue_id=plane_issue_id, status=status, failure_class=cls,
                      created_ts=100.0 + len(self.needs)))
            s.commit()
        self.needs.append(need)
        self.run_ids.append(run_id)
        return run_id


def _launch(engine, pid, ledger, script):
    fake = _ScriptedCreateRun(script)

    def _poll(run_id):
        with Session(engine) as s:
            return s.get(Run, run_id).status

    launch = runner_launch(
        engine, None, user_id="u", repo_url=REPO, now=lambda: 0.0, program_id=pid,
        poll_status=_poll, sleep=lambda _s: None, create_run=fake,
        emit_prefix=lambda _r: None, prior_failure_ledger=ledger,
    )
    return launch, fake


def _seed_tail(ledger, run_id):
    ledger.append(kind="run_failure", run_id=run_id, detail={"error_tail": TAIL})


def _kinds(ledger, kind):
    return [e for e in ledger.read() if e["kind"] == kind]


def _node_status(engine, pid, iid):
    with Session(engine) as s:
        return {n.issue_id: n.status for n in list_program_nodes(s, pid)}[iid]


FAILED_WORK = (RunStatus.failed, "work")
DONE = (RunStatus.done, None)


def test_first_work_failure_relaunches_once_with_evidence(tmp_path, monkeypatch):
    """E-PWFR-1: first work failure -> exactly one relaunch whose need carries the
    rendered prior failure; one relaunched event naming the failed run."""
    _on(monkeypatch, "PROGRAM_WORK_FAILURE_RELAUNCH", "RELAUNCH_PRIOR_FAILURE")
    engine, plane, pid, iid, ledger = _setup(tmp_path)
    _seed_tail(ledger, "run-1")
    launch, fake = _launch(engine, pid, ledger, [FAILED_WORK, DONE])

    res = program_tick_drive(engine, plane, pid, launch=launch, ledger=ledger)

    assert len(fake.needs) == 2
    prior = PriorFailure(run_id="run-1", failure_class="work", error_tail=TAIL)
    assert fake.needs[1] == fake.needs[0] + "\n\n" + render_prior_failure(prior)
    evs = _kinds(ledger, event_program_work_failure_relaunched)
    assert len(evs) == 1 and evs[0]["detail"]["failed_run_id"] == "run-1"
    assert res.succeeded == [iid] and res.failed == []
    assert _node_status(engine, pid, iid) == RunStatus.done.value


def test_second_work_failure_does_not_relaunch(tmp_path, monkeypatch):
    """E-PWFR-2: the relaunch fails work too -> never a third launch; today's halt."""
    _on(monkeypatch, "PROGRAM_WORK_FAILURE_RELAUNCH", "RELAUNCH_PRIOR_FAILURE",
        "PROGRAM_DURABLE_HALT")
    engine, plane, pid, iid, ledger = _setup(tmp_path)
    _seed_tail(ledger, "run-1")
    launch, fake = _launch(engine, pid, ledger, [FAILED_WORK, FAILED_WORK])

    res = program_tick_drive(engine, plane, pid, launch=launch, ledger=ledger)

    assert len(fake.needs) == 2
    assert res.failed == [iid]
    with Session(engine) as s:
        assert get_halt(s, pid).reason == HALT_HIGH_SEVERITY
    assert len(_kinds(ledger, event_program_work_failure_relaunched)) == 1


def test_prior_work_failure_from_earlier_process_counts(tmp_path, monkeypatch):
    """E-PWFR-3: a durable failed/work row from an earlier process makes this failure
    the second -> no relaunch, typed skip not_first_work_failure."""
    _on(monkeypatch, "PROGRAM_WORK_FAILURE_RELAUNCH", "RELAUNCH_PRIOR_FAILURE")
    engine, plane, pid, iid, ledger = _setup(tmp_path)
    with Session(engine) as s:
        s.add(Run(run_id="old-run", user_id="u", program_id=pid, plane_issue_id=iid,
                  status=RunStatus.failed, failure_class="work", created_ts=1.0))
        s.commit()
    launch, fake = _launch(engine, pid, ledger, [FAILED_WORK])

    res = program_tick_drive(engine, plane, pid, launch=launch, ledger=ledger)

    assert len(fake.needs) == 1 and res.failed == [iid]
    assert _kinds(ledger, event_program_work_failure_relaunched) == []
    skips = _kinds(ledger, event_program_work_failure_relaunch_skipped)
    assert [e["detail"]["reason"] for e in skips] == [work_relaunch.SKIP_NOT_FIRST]


def _knob_off_run(tmp_path, sub):
    engine, plane, pid, iid, ledger = _setup(tmp_path / sub)
    launch, fake = _launch(engine, pid, ledger, [FAILED_WORK])
    res = program_tick_drive(engine, plane, pid, launch=launch, ledger=ledger)
    return res, fake, ledger, _node_status(engine, pid, iid), iid


def test_knob_off_is_inert(tmp_path, monkeypatch):
    """E-PWFR-4: defaults -> one launch, no program_work_failure_* events, and the
    result equals the same run with the helper call absent."""
    monkeypatch.setenv("PROGRAM_SAVE_RETRY_ADOPT", "false")
    config_mod.reset_config()
    res, fake, ledger, status, iid = _knob_off_run(tmp_path, "a")
    assert len(fake.needs) == 1
    assert not [e for e in ledger.read() if e["kind"].startswith("program_work_failure")]

    monkeypatch.setattr(executor_mod, "relaunch_after_first_work_failure",
                        lambda *a: a[5])
    base, _, _, base_status, base_iid = _knob_off_run(tmp_path, "b")
    assert res.failed == [iid] and base.failed == [base_iid]
    assert (res.halted, status) == (base.halted, base_status)
    assert status == RunStatus.failed.value


def test_evidence_switch_off_records_reason(tmp_path, monkeypatch):
    """E-PWFR-5: relaunch on but RELAUNCH_PRIOR_FAILURE off -> no relaunch, typed skip."""
    _on(monkeypatch, "PROGRAM_WORK_FAILURE_RELAUNCH")
    engine, plane, pid, _iid, ledger = _setup(tmp_path)
    launch, fake = _launch(engine, pid, ledger, [FAILED_WORK])

    program_tick_drive(engine, plane, pid, launch=launch, ledger=ledger)

    assert len(fake.needs) == 1
    skips = _kinds(ledger, event_program_work_failure_relaunch_skipped)
    assert len(skips) == 1
    assert skips[0]["detail"]["reason"] == work_relaunch.SKIP_EVIDENCE_SWITCH_OFF
    assert skips[0]["detail"]["failure_class"] == "work"


def test_transient_failure_never_relaunches(tmp_path, monkeypatch):
    """E-PWFR-6: a transient failure is the reconciler's -> skip not_work_failure and
    the halt deferral still fires."""
    _on(monkeypatch, "PROGRAM_WORK_FAILURE_RELAUNCH", "RELAUNCH_PRIOR_FAILURE",
        "PROGRAM_DURABLE_HALT")
    engine, plane, pid, _iid, ledger = _setup(tmp_path)
    launch, fake = _launch(engine, pid, ledger, [(RunStatus.failed, "transient")])

    program_tick_drive(engine, plane, pid, launch=launch, ledger=ledger)

    assert len(fake.needs) == 1
    skips = _kinds(ledger, event_program_work_failure_relaunch_skipped)
    assert [e["detail"]["reason"] for e in skips] == [work_relaunch.SKIP_NOT_WORK]
    assert skips[0]["detail"]["failure_class"] == "transient"
    assert len(_kinds(ledger, event_program_halt_deferred)) == 1


def test_execute_program_path_relaunches_once(tmp_path, monkeypatch):
    """E-PWFR-7: execute_program drives the same single relaunch."""
    _on(monkeypatch, "PROGRAM_WORK_FAILURE_RELAUNCH", "RELAUNCH_PRIOR_FAILURE")
    engine, plane, pid, iid, ledger = _setup(tmp_path)
    _seed_tail(ledger, "run-1")
    launch, fake = _launch(engine, pid, ledger, [FAILED_WORK, DONE])

    res = execute_program(engine, plane, pid, launch=launch,
                          escalate=lambda _o: None, ledger=ledger)

    assert len(fake.needs) == 2
    assert res.succeeded == [iid] and res.failed == []
