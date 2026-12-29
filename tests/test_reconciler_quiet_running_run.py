"""SIMULATION E4 (crashed/stuck run observability) — quiet running-run notice: a
`running` run whose latest own recorded activity (events.jsonl + quota_ledger rows,
baseline its start) is older than RECONCILER_QUIET_RUN_SEC is REPORTED once per quiet
episode via a typed run_quiet_running (B48 no-silent-seams); status and every Run
column are never touched. Default-on via RECONCILER_QUIET_RUN_EVENT (explicit off restores the old inert tick)."""

import pytest
from sqlmodel import Session

from loom.config import config, reset_config
from loom.core import events, reconciler
from loom.core.events import EventLedger
from loom.storage import Run, RunStatus, init_db, make_engine, record_quota

pytestmark = pytest.mark.unit

NOW = 1_700_000_000.0
LIMIT = 600


@pytest.fixture(autouse=True)
def _fresh_config():
    reset_config()
    yield
    reset_config()


def _mk_engine(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    return engine


def _add_run(engine, run_id, status, created_ts, updated_ts, proc_start_ts=None):
    with Session(engine) as session:
        session.add(Run(
            run_id=run_id, user_id="u", repo_url="r", status=status,
            created_ts=created_ts, updated_ts=updated_ts, proc_start_ts=proc_start_ts,
        ))
        session.commit()


def _quota(engine, run_id, ts):
    with Session(engine) as session:
        record_quota(session, user_id="u", run_id=run_id, input_tokens=1,
                     output_tokens=1, now=lambda: ts)


def _ledger(tmp_path, at):
    return EventLedger(tmp_path / "events.jsonl", now=lambda: at)


def _quiet(led):
    return [e for e in led.read() if e["kind"] == events.event_run_quiet_running]


def _run_row(engine, run_id):
    with Session(engine) as session:
        run = session.get(Run, run_id)
        return run.status, run.updated_ts


def _pass(engine, led, at=NOW):
    return reconciler.report_quiet_running_runs(
        engine, ledger=led, now=lambda: at, quiet_limit_sec=LIMIT)


class _Runner:
    def __init__(self):
        self._runs = {}

    def reap(self):
        return None


def test_past_limit_emits_one_event_status_unchanged(tmp_path):
    """E4: a running run quiet past the limit gets exactly one typed event; the row's
    status and updated_ts are unchanged."""
    engine = _mk_engine(tmp_path)
    _add_run(engine, "r1", RunStatus.running, NOW - 1000, NOW - 1000)
    _quota(engine, "r1", NOW - 900)
    led = _ledger(tmp_path, NOW)
    assert _pass(engine, led) == ["r1"]
    quiet = _quiet(led)
    assert len(quiet) == 1
    detail = quiet[0]["detail"]
    assert detail["run_id"] == "r1"
    assert detail["quiet_sec"] == 900
    assert detail["run_status"] == "running"
    assert _run_row(engine, "r1") == (RunStatus.running, NOW - 1000)


def test_within_limit_no_event(tmp_path):
    """E4: a recent quota row means the run is not quiet — no event."""
    engine = _mk_engine(tmp_path)
    _add_run(engine, "r1", RunStatus.running, NOW - 1000, NOW - 1000)
    _quota(engine, "r1", NOW - 100)
    led = _ledger(tmp_path, NOW)
    assert _pass(engine, led) == []
    assert _quiet(led) == []


def test_event_ledger_activity_counts(tmp_path):
    """E4: a recent events.jsonl row for the run counts as activity."""
    engine = _mk_engine(tmp_path)
    _add_run(engine, "r1", RunStatus.running, NOW - 1000, NOW - 1000)
    _ledger(tmp_path, NOW - 50).append(kind="wave_executed", run_id="r1")
    led = _ledger(tmp_path, NOW)
    assert _pass(engine, led) == []
    assert _quiet(led) == []


def test_second_pass_no_new_event(tmp_path):
    """E4: dedup is ledger-derived — a still-quiet run is reported once per episode."""
    engine = _mk_engine(tmp_path)
    _add_run(engine, "r1", RunStatus.running, NOW - 1000, NOW - 1000)
    led = _ledger(tmp_path, NOW)
    assert _pass(engine, led) == ["r1"]
    assert _pass(engine, led) == []
    assert len(_quiet(led)) == 1


def test_new_activity_starts_new_episode(tmp_path):
    """E4: activity after a report opens a new quiet episode, reported again."""
    engine = _mk_engine(tmp_path)
    _add_run(engine, "r1", RunStatus.running, NOW - 1000, NOW - 1000)
    assert _pass(engine, _ledger(tmp_path, NOW)) == ["r1"]
    _quota(engine, "r1", NOW + 10)
    later = NOW + 10 + LIMIT + 1
    led = _ledger(tmp_path, later)
    assert _pass(engine, led, at=later) == ["r1"]
    assert len(_quiet(led)) == 2


def test_non_running_run_no_event(tmp_path):
    """E4: only `running` runs are observed — queued/failed rows are never reported."""
    engine = _mk_engine(tmp_path)
    _add_run(engine, "q1", RunStatus.queued, NOW - 5000, NOW - 5000)
    _add_run(engine, "f1", RunStatus.failed, NOW - 5000, NOW - 5000)
    led = _ledger(tmp_path, NOW)
    assert _pass(engine, led) == []
    assert _quiet(led) == []


def test_no_activity_uses_start_baseline(tmp_path):
    """E4: with no quota/event rows the baseline is the latest of the run's start stamps."""
    engine = _mk_engine(tmp_path)
    _add_run(engine, "r1", RunStatus.running, NOW - 5000, NOW - 5000, proc_start_ts=NOW - 700)
    led = _ledger(tmp_path, NOW)
    assert _pass(engine, led) == ["r1"]
    quiet = _quiet(led)
    assert len(quiet) == 1
    assert quiet[0]["detail"]["quiet_sec"] == 700


def test_config_defaults_on(monkeypatch):
    """E4: the knob is default-on (unset or blank = on), explicit off words read off; 7200s limit."""
    monkeypatch.delenv("RECONCILER_QUIET_RUN_EVENT", raising=False)
    monkeypatch.delenv("RECONCILER_QUIET_RUN_SEC", raising=False)
    reset_config()
    assert config().reconciler_quiet_run_event is True
    assert config().reconciler_quiet_run_sec == 7200
    monkeypatch.setenv("RECONCILER_QUIET_RUN_EVENT", "")
    reset_config()
    assert config().reconciler_quiet_run_event is True
    monkeypatch.setenv("RECONCILER_QUIET_RUN_EVENT", "true")
    reset_config()
    assert config().reconciler_quiet_run_event is True
    for raw in ("false", "0", "no", "off", " OFF "):
        monkeypatch.setenv("RECONCILER_QUIET_RUN_EVENT", raw)
        reset_config()
        assert config().reconciler_quiet_run_event is False, raw


def test_tick_switch_off_is_inert(tmp_path, monkeypatch):
    """E4 regression lock: explicit off == the pass is never entered and no event lands."""
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "ckpt.sqlite"))
    monkeypatch.setenv("RECONCILER_QUIET_RUN_EVENT", "false")
    reset_config()
    calls = []

    def _recorder(eng, **kwargs):
        calls.append(eng)
        return []

    monkeypatch.setattr(reconciler, "report_quiet_running_runs", _recorder)
    engine = _mk_engine(tmp_path)
    _add_run(engine, "r1", RunStatus.running, NOW - 5000, NOW - 5000)
    reconciler.tick(engine, _Runner(), None, refs_for=lambda r: [], wall_now=lambda: NOW)
    assert calls == []
    assert _quiet(_ledger(tmp_path, NOW)) == []
    assert _run_row(engine, "r1")[0] == RunStatus.running


def test_tick_switch_on_emits_once(tmp_path, monkeypatch):
    """E4: switch on — two ticks on a run quiet 900s emit exactly one event."""
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "ckpt.sqlite"))
    monkeypatch.setenv("RECONCILER_QUIET_RUN_EVENT", "true")
    monkeypatch.setenv("RECONCILER_QUIET_RUN_SEC", "600")
    reset_config()
    engine = _mk_engine(tmp_path)
    _add_run(engine, "r1", RunStatus.running, NOW - 900, NOW - 900)
    for _ in range(2):
        reconciler.tick(engine, _Runner(), None, refs_for=lambda r: [], wall_now=lambda: NOW)
    assert len(_quiet(_ledger(tmp_path, NOW))) == 1
    assert _run_row(engine, "r1")[0] == RunStatus.running


def test_tick_switch_unset_emits_by_default(tmp_path, monkeypatch):
    """E4: switch unset (default-on) — a tick on a run quiet 900s records one event."""
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "ckpt.sqlite"))
    monkeypatch.delenv("RECONCILER_QUIET_RUN_EVENT", raising=False)
    monkeypatch.setenv("RECONCILER_QUIET_RUN_SEC", "600")
    reset_config()
    engine = _mk_engine(tmp_path)
    _add_run(engine, "r1", RunStatus.running, NOW - 900, NOW - 900)
    reconciler.tick(engine, _Runner(), None, refs_for=lambda r: [], wall_now=lambda: NOW)
    assert len(_quiet(_ledger(tmp_path, NOW))) == 1
    assert _run_row(engine, "r1")[0] == RunStatus.running
