"""Refuse an unchanged relaunch after two identical work failures: a program node's
launch is refused before create_run when its last two runs both failed work-class with
an EQUAL FailureSignature and an unchanged operator-authored need (DARK,
REFUSE_UNCHANGED_RELAUNCH).

Hermetic: in-memory SQLite, tmp_path event ledgers, fake create_run, injected
poll/sleep/emit seams. The real events ledger is never touched.
SIMULATION matrix: E-RUR-1 .. E-RUR-15.
"""
from __future__ import annotations

import pytest
from sqlmodel import Session, SQLModel, create_engine

from loom.config import Config, reset_config
from loom.core.events import (
    EventLedger,
    event_relaunch_prior_failure_attached,
    event_relaunch_prior_failure_unavailable,
    event_relaunch_refused_unchanged,
)
from loom.plan.contracts import RunBrief
from loom.plan.execute_bindings import (
    REFUSE_UNCHANGED_REASON,
    PriorFailure,
    operator_need,
    prefix_need_with_repo_id,
    render_prior_failure,
    runner_launch,
)
from loom.storage import Run, RunStatus

pytestmark = pytest.mark.unit

PID = "prog-1"
IID = "issue-1"
REPO_URL = "https://github.com/o/r.git"
PLAIN_NEED = prefix_need_with_repo_id("N\n\nb", REPO_URL)


@pytest.fixture(autouse=True)
def _knob_clean(monkeypatch):
    for name in ("REFUSE_UNCHANGED_RELAUNCH", "RELAUNCH_PRIOR_FAILURE"):
        monkeypatch.delenv(name, raising=False)
    reset_config()
    yield
    for name in ("REFUSE_UNCHANGED_RELAUNCH", "RELAUNCH_PRIOR_FAILURE"):
        monkeypatch.delenv(name, raising=False)
    reset_config()


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setenv("REFUSE_UNCHANGED_RELAUNCH", "true")
    reset_config()


@pytest.fixture
def off(monkeypatch):
    monkeypatch.setenv("REFUSE_UNCHANGED_RELAUNCH", "false")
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


def _seed_run(engine, run_id, status, failure_class, created_ts, need=PLAIN_NEED):
    with Session(engine) as session:
        session.add(Run(run_id=run_id, user_id="u", program_id=PID, plane_issue_id=IID,
                        status=status, failure_class=failure_class,
                        created_ts=created_ts, need=need))
        session.commit()


def _seed_sig(ledger, run_id, stage="vp", rule="r1"):
    ledger.append(kind="run_failure", run_id=run_id,
                  detail={"failure_class": "work", "stage": stage,
                          "classifying_rule": rule, "error_tail": "x"})


def _seed_two_identical(engine, ledger):
    _seed_run(engine, "r1", RunStatus.failed, "work", 1.0)
    _seed_run(engine, "r2", RunStatus.failed, "work", 2.0)
    _seed_sig(ledger, "r1")
    _seed_sig(ledger, "r2")


def _launch(engine, ledger, *, name="N", html="<p>b</p>", program_id=PID):
    fake = _FakeCreateRun()
    launch = runner_launch(
        engine, None, user_id="u", repo_url=REPO_URL, now=lambda: 0.0,
        program_id=program_id, poll_status=lambda _rid: RunStatus.done,
        sleep=lambda _s: None, run_brief=RunBrief(program="p"), create_run=fake,
        emit_prefix=lambda _repo_id: None, prior_failure_ledger=ledger,
    )
    return launch(IID, name, html), fake.calls


def _events(ledger, kind):
    return [e for e in ledger.read() if e["kind"] == kind]


def _assert_launched(outcome, calls, ledger):
    assert outcome.success is True
    assert len(calls) == 1
    assert _events(ledger, event_relaunch_refused_unchanged) == []


def _assert_refused(outcome, calls, ledger):
    assert calls == []
    assert outcome.success is False
    assert outcome.severity == "HIGH"
    assert outcome.run_id == ""
    evs = _events(ledger, event_relaunch_refused_unchanged)
    assert len(evs) == 1
    return evs[0]["detail"]


def test_knob_defaults_on_and_env_overridable(monkeypatch):
    """E-RUR-1: the knob is default-on (unset or blank = on); an explicit off word is off."""
    assert Config().refuse_unchanged_relaunch is True
    monkeypatch.setenv("REFUSE_UNCHANGED_RELAUNCH", "")
    assert Config().refuse_unchanged_relaunch is True
    for v in ("false", "0", "no", "off", " OFF "):
        monkeypatch.setenv("REFUSE_UNCHANGED_RELAUNCH", v)
        assert Config().refuse_unchanged_relaunch is False, v
    monkeypatch.setenv("REFUSE_UNCHANGED_RELAUNCH", "true")
    assert Config().refuse_unchanged_relaunch is True


def test_off_path_byte_identical(engine, ledger, off):
    """E-RUR-2: knob explicitly off -> the launch proceeds unchanged even with two
    identical work failures and an unchanged need; the ledger is untouched."""
    _seed_two_identical(engine, ledger)
    before = ledger.read()
    outcome, calls = _launch(engine, ledger)
    _assert_launched(outcome, calls, ledger)
    assert calls[0]["need"] == PLAIN_NEED
    assert ledger.read() == before


def test_default_unset_refuses_unchanged_third_launch(engine, ledger):
    """E-RUR-14: knob unset (default-on), two identical work failures, unchanged need ->
    refused before create_run with exactly one typed refusal event."""
    _seed_two_identical(engine, ledger)
    outcome, calls = _launch(engine, ledger)
    detail = _assert_refused(outcome, calls, ledger)
    assert detail["prior_run_ids"] == ["r1", "r2"]
    assert detail["reason"] == REFUSE_UNCHANGED_REASON


def test_default_blank_refuses_unchanged_third_launch(engine, ledger, monkeypatch):
    """E-RUR-15: knob blank reads on -> the unchanged relaunch is refused."""
    monkeypatch.setenv("REFUSE_UNCHANGED_RELAUNCH", "")
    reset_config()
    _seed_two_identical(engine, ledger)
    outcome, calls = _launch(engine, ledger)
    _assert_refused(outcome, calls, ledger)


def test_on_refuses_unchanged_third_launch(engine, ledger, on):
    """E-RUR-3: knob on, two identical work failures, unchanged need -> refused before
    create_run with exactly one typed refusal event."""
    _seed_two_identical(engine, ledger)
    outcome, calls = _launch(engine, ledger)
    detail = _assert_refused(outcome, calls, ledger)
    assert detail["issue_id"] == IID
    assert detail["program_id"] == PID
    assert detail["prior_run_ids"] == ["r1", "r2"]
    assert detail["reason"] == REFUSE_UNCHANGED_REASON
    assert detail["signature"] == {
        "failure_class": "work", "stage": "vp", "classifying_rule": "r1"}


def test_on_description_edited_launches(engine, ledger, on):
    """E-RUR-4: an edited description is a changed need -> run created, no refusal."""
    _seed_two_identical(engine, ledger)
    outcome, calls = _launch(engine, ledger, html="<p>b2</p>")
    _assert_launched(outcome, calls, ledger)


def test_on_title_edited_launches(engine, ledger, on):
    """E-RUR-5: an edited title is a changed need -> run created, no refusal."""
    _seed_two_identical(engine, ledger)
    outcome, calls = _launch(engine, ledger, name="N2")
    _assert_launched(outcome, calls, ledger)


def test_on_single_prior_failure_launches(engine, ledger, on):
    """E-RUR-6: only one prior work failure -> run created, no refusal."""
    _seed_run(engine, "r1", RunStatus.failed, "work", 1.0)
    _seed_sig(ledger, "r1")
    outcome, calls = _launch(engine, ledger)
    _assert_launched(outcome, calls, ledger)


def test_on_different_signatures_launch(engine, ledger, on):
    """E-RUR-7: two work failures with different classifying_rule -> run created."""
    _seed_run(engine, "r1", RunStatus.failed, "work", 1.0)
    _seed_run(engine, "r2", RunStatus.failed, "work", 2.0)
    _seed_sig(ledger, "r1", rule="r1")
    _seed_sig(ledger, "r2", rule="r2")
    outcome, calls = _launch(engine, ledger)
    _assert_launched(outcome, calls, ledger)


def test_on_machinery_block_stripped_still_refused(engine, ledger, on):
    """E-RUR-8: a stored need carrying the machinery-appended prior-failure block is
    still the same operator need -> refused."""
    stored = PLAIN_NEED + "\n\n" + render_prior_failure(
        PriorFailure(run_id="r1", failure_class="work", error_tail="x"))
    assert operator_need(stored) == PLAIN_NEED
    _seed_run(engine, "r1", RunStatus.failed, "work", 1.0)
    _seed_run(engine, "r2", RunStatus.failed, "work", 2.0, need=stored)
    _seed_sig(ledger, "r1")
    _seed_sig(ledger, "r2")
    outcome, calls = _launch(engine, ledger)
    detail = _assert_refused(outcome, calls, ledger)
    assert detail["prior_run_ids"] == ["r1", "r2"]


@pytest.mark.parametrize("missing", ["r1", "r2"])
def test_on_missing_failure_record_launches(engine, ledger, on, missing):
    """E-RUR-9: either run lacking its run_failure record -> fail-open, run created."""
    _seed_run(engine, "r1", RunStatus.failed, "work", 1.0)
    _seed_run(engine, "r2", RunStatus.failed, "work", 2.0)
    for rid in ("r1", "r2"):
        if rid != missing:
            _seed_sig(ledger, rid)
    outcome, calls = _launch(engine, ledger)
    _assert_launched(outcome, calls, ledger)


def test_on_unreadable_ledger_launches(engine, ledger, on, tmp_path):
    """E-RUR-10: a non-JSON ledger line (unreadable) -> fail-open, run created."""
    _seed_two_identical(engine, ledger)
    with (tmp_path / "events.jsonl").open("a", encoding="utf-8") as fh:
        fh.write("not json\n")
    with pytest.raises(ValueError):
        ledger.read()
    outcome, calls = _launch(engine, ledger)
    assert outcome.success is True
    assert len(calls) == 1


def test_on_non_work_latest_launches(engine, ledger, on):
    """E-RUR-11: latest prior failure_class 'transient' -> run created, no refusal."""
    _seed_run(engine, "r1", RunStatus.failed, "work", 1.0)
    _seed_run(engine, "r2", RunStatus.failed, "transient", 2.0)
    _seed_sig(ledger, "r1")
    _seed_sig(ledger, "r2")
    outcome, calls = _launch(engine, ledger)
    _assert_launched(outcome, calls, ledger)


def test_adhoc_launch_untouched_with_knob_on(engine, ledger, on):
    """E-RUR-12: an ad-hoc launch (program_id None) skips the guard: no ledger write."""
    _seed_run(engine, "r1", RunStatus.failed, "work", 1.0)
    _seed_run(engine, "r2", RunStatus.failed, "work", 2.0)
    outcome, calls = _launch(engine, ledger, program_id=None)
    assert outcome.success is True
    assert len(calls) == 1
    assert calls[0]["need"] == PLAIN_NEED
    assert ledger.read() == []


def test_refusal_precedes_prior_failure_attach(engine, ledger, on, monkeypatch):
    """E-RUR-13: both knobs on, refusal case -> refused, and no relaunch_prior_failure_*
    event fires on the refused launch."""
    monkeypatch.setenv("RELAUNCH_PRIOR_FAILURE", "true")
    reset_config()
    _seed_two_identical(engine, ledger)
    outcome, calls = _launch(engine, ledger)
    _assert_refused(outcome, calls, ledger)
    assert _events(ledger, event_relaunch_prior_failure_attached) == []
    assert _events(ledger, event_relaunch_prior_failure_unavailable) == []
