"""Relaunch prior failure into planning: a program node's launch carries the previous
attempt's WORK failure record into the new run's need (DARK, RELAUNCH_PRIOR_FAILURE).

Hermetic: in-memory SQLite, tmp_path event ledgers, fake create_run, injected
poll/sleep/emit seams. The real events ledger is never touched.
SIMULATION matrix: E-RPF-1 .. E-RPF-8.
"""
from __future__ import annotations

import pytest
from sqlmodel import Session, SQLModel, create_engine

from loom.config import Config, reset_config
from loom.core.events import (
    EventLedger,
    event_relaunch_prior_failure_attached,
    event_relaunch_prior_failure_unavailable,
)
from loom.plan.contracts import RunBrief
from loom.plan.execute_bindings import (
    PRIOR_FAILURE_NO_FAILURE_CLASS,
    PRIOR_FAILURE_NO_PRIOR_RUN,
    PRIOR_FAILURE_NOT_WORK,
    PRIOR_FAILURE_TAIL_ABSENT,
    PriorFailure,
    prefix_need_with_repo_id,
    render_prior_failure,
    runner_launch,
)
from loom.storage import Run, RunStatus

pytestmark = pytest.mark.unit

PID = "prog-1"
IID = "issue-1"
REPO_URL = "https://github.com/o/r.git"
HEADER = "PRIOR ATTEMPT FAILURE"
PLAIN_NEED = prefix_need_with_repo_id("N\n\nb", REPO_URL)


@pytest.fixture(autouse=True)
def _knob_clean(monkeypatch):
    monkeypatch.delenv("RELAUNCH_PRIOR_FAILURE", raising=False)
    reset_config()
    yield
    monkeypatch.delenv("RELAUNCH_PRIOR_FAILURE", raising=False)
    reset_config()


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setenv("RELAUNCH_PRIOR_FAILURE", "true")
    reset_config()


@pytest.fixture
def engine():
    eng = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(eng)
    return eng


@pytest.fixture
def ledger(tmp_path):
    return EventLedger(tmp_path / "events.jsonl", now=lambda: 0.0)


class _FakeCreateRun:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def __call__(self, _engine, _runner, **kwargs):
        self.calls.append({k: kwargs.get(k) for k in
                           ("need", "brief", "program_id", "plane_issue_id")})
        return "new-run"


def _seed_run(engine, run_id, status, failure_class, created_ts):
    with Session(engine) as session:
        session.add(Run(run_id=run_id, user_id="u", program_id=PID, plane_issue_id=IID,
                        status=status, failure_class=failure_class,
                        created_ts=created_ts))
        session.commit()


def _seed_tail(ledger, run_id, tail):
    ledger.append(kind="run_failure", run_id=run_id, detail={"error_tail": tail})


def _launch(engine, ledger, *, program_id=PID):
    fake = _FakeCreateRun()
    launch = runner_launch(
        engine, None, user_id="u", repo_url=REPO_URL, now=lambda: 0.0,
        program_id=program_id, poll_status=lambda _rid: RunStatus.done,
        sleep=lambda _s: None, run_brief=RunBrief(program="p"), create_run=fake,
        emit_prefix=lambda _repo_id: None, prior_failure_ledger=ledger,
    )
    outcome = launch(IID, "N", "<p>b</p>")
    assert outcome.success is True
    assert len(fake.calls) == 1
    return fake.calls[0]


def _events(ledger, kind):
    return [e for e in ledger.read() if e["kind"] == kind]


def _single_unavailable(ledger):
    evs = _events(ledger, event_relaunch_prior_failure_unavailable)
    assert len(evs) == 1
    assert _events(ledger, event_relaunch_prior_failure_attached) == []
    return evs[0]["detail"]


def test_knob_defaults_off_and_env_overridable(monkeypatch):
    """E-RPF-1: the knob is default-off and env-overridable."""
    assert Config().relaunch_prior_failure is False
    monkeypatch.setenv("RELAUNCH_PRIOR_FAILURE", "true")
    assert Config().relaunch_prior_failure is True


def test_off_path_byte_identical(engine, ledger):
    """E-RPF-2: knob off -> need, brief and ledger identical to the pre-change path even
    when a work-failed prior run and its run_failure row exist."""
    _seed_run(engine, "r1", RunStatus.failed, "work", 1.0)
    _seed_tail(ledger, "r1", "Boom")
    before = ledger.read()
    call = _launch(engine, ledger)
    assert call["need"] == PLAIN_NEED
    assert HEADER not in call["need"]
    assert "Boom" not in call["need"]
    assert call["brief"].model_dump() == RunBrief(
        program="p", program_downstream=[]).model_dump()
    assert ledger.read() == before


def test_on_attaches_prior_work_failure(engine, ledger, on):
    """E-RPF-3: knob on -> the LATEST run's work failure is rendered into the need and
    one attached event fires."""
    _seed_run(engine, "r0", RunStatus.failed, "work", 0.5)
    _seed_run(engine, "r1", RunStatus.failed, "work", 1.0)
    _seed_tail(ledger, "r0", "Older")
    _seed_tail(ledger, "r1", "Boom")
    call = _launch(engine, ledger)
    rendered = render_prior_failure(
        PriorFailure(run_id="r1", failure_class="work", error_tail="Boom"))
    assert call["need"] == f"{PLAIN_NEED}\n\n{rendered}"
    assert call["need"].endswith(rendered)
    assert '"failure_class": "work"' in call["need"]
    assert "Boom" in call["need"]
    assert "Older" not in call["need"]
    evs = _events(ledger, event_relaunch_prior_failure_attached)
    assert len(evs) == 1
    assert evs[0]["detail"]["prior_run_id"] == "r1"
    assert evs[0]["detail"]["error_tail_chars"] == 4
    assert evs[0]["detail"]["program_id"] == PID
    assert evs[0]["detail"]["issue_id"] == IID
    assert _events(ledger, event_relaunch_prior_failure_unavailable) == []


def test_on_no_prior_run(engine, ledger, on):
    """E-RPF-4: no prior run -> unavailable(no_prior_run), launch proceeds."""
    call = _launch(engine, ledger)
    detail = _single_unavailable(ledger)
    assert detail["reason"] == PRIOR_FAILURE_NO_PRIOR_RUN
    assert detail["prior_run_id"] == ""
    assert call["need"] == PLAIN_NEED
    assert HEADER not in call["need"]


@pytest.mark.parametrize(("status", "failure_class"), [
    (RunStatus.failed, None),
    (RunStatus.cancelled, "work"),
])
def test_on_prior_run_no_failure_class(engine, ledger, on, status, failure_class):
    """E-RPF-5: a prior run with no failure class of its own (unclassified failure or a
    cancellation) -> unavailable(prior_run_no_failure_class), launch proceeds."""
    _seed_run(engine, "r1", status, failure_class, 1.0)
    _seed_tail(ledger, "r1", "Boom")
    call = _launch(engine, ledger)
    detail = _single_unavailable(ledger)
    assert detail["reason"] == PRIOR_FAILURE_NO_FAILURE_CLASS
    assert detail["prior_run_id"] == "r1"
    assert HEADER not in call["need"]


def test_on_error_tail_absent(engine, ledger, on):
    """E-RPF-6: work-failed prior run whose run_failure row is gone (GC-pruned) ->
    unavailable(error_tail_absent); another run's tail is never borrowed."""
    _seed_run(engine, "r1", RunStatus.failed, "work", 1.0)
    _seed_tail(ledger, "other-run", "Unrelated")
    call = _launch(engine, ledger)
    detail = _single_unavailable(ledger)
    assert detail["reason"] == PRIOR_FAILURE_TAIL_ABSENT
    assert detail["prior_run_id"] == "r1"
    assert HEADER not in call["need"]
    assert "Unrelated" not in call["need"]


def test_on_prior_non_work_class_excluded(engine, ledger, on):
    """E-RPF-7: a non-work failure class is never fed forward ->
    unavailable(prior_run_not_work_failure)."""
    _seed_run(engine, "r1", RunStatus.failed, "transient", 1.0)
    _seed_tail(ledger, "r1", "Boom")
    call = _launch(engine, ledger)
    detail = _single_unavailable(ledger)
    assert detail["reason"] == PRIOR_FAILURE_NOT_WORK
    assert detail["prior_run_id"] == "r1"
    assert HEADER not in call["need"]
    assert "Boom" not in call["need"]


def test_adhoc_launch_untouched_with_knob_on(engine, ledger, on):
    """E-RPF-8: an ad-hoc launch (program_id None) skips the block even with the knob
    on: no ledger write, need unchanged."""
    call = _launch(engine, ledger, program_id=None)
    assert ledger.read() == []
    assert call["need"] == PLAIN_NEED
