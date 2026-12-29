"""owner-cancel-run-command: `python -m loom.plan cancel-run` cancels a NOT-executing run the
actor owns through loom.owner_cancel → loom.server.runs.cancel_run (SIMULATION R2,
GRAPH-SPEC §5.5).

Hermetic: tmp-path sqlite engine and ledger, empty tmp LOOM_HOME, the CLI driven in-process
with injected engine/ledger — no network, no subprocess, injected clock only.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlmodel import Session

from loom import owner_cancel as oc
from loom.config import config, reset_config
from loom.core.events import EventLedger, event_run_owner_cancel_refused, event_run_owner_cancelled
from loom.plan.__main__ import main as plan_main
from loom.runner import Runner
from loom.server import runs
from loom.storage import Run, RunStatus, init_db, make_engine

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "ckpt.sqlite"))
    monkeypatch.setenv("LOOM_HOME", str(tmp_path / "home"))
    reset_config()
    yield monkeypatch
    reset_config()


def _engine(tmp_path: Path):
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    return engine


def _seed(engine, run_id: str = "r1", status: RunStatus = RunStatus.resource_paused,
          user_id: str = "u1") -> None:
    with Session(engine) as session:
        session.add(Run(run_id=run_id, user_id=user_id, status=status, pgid=4242,
                        pause_state={"i1": {"return_state": "Approved"}},
                        created_ts=1.0, updated_ts=1.0))
        session.commit()


def _row(engine, run_id: str = "r1") -> dict:
    with Session(engine) as session:
        return session.get(Run, run_id).model_dump()


def _ledger(tmp_path: Path) -> EventLedger:
    return EventLedger(tmp_path / "state" / "events.jsonl")


def _cli(engine, ledger, run_id: str = "r1", actor: str = "u1") -> int:
    return plan_main(["cancel-run", "--run", run_id, "--actor", actor],
                     engine=engine, ledger=ledger)


def _spy(env) -> list[dict]:
    calls: list[dict] = []
    original = runs.cancel_run

    def spy(*args, **kwargs):
        calls.append(kwargs)
        return original(*args, **kwargs)

    env.setattr(runs, "cancel_run", spy)
    return calls


@pytest.mark.parametrize(
    "status", sorted(oc.CANCELLABLE_STATUSES, key=lambda s: s.value))
def test_owner_cancel_matches_page_cancel(tmp_path, env, status):
    """R2: the owner cancel leaves the row exactly as the page's own cancel_run does."""
    engine, ledger = _engine(tmp_path), _ledger(tmp_path)
    _seed(engine, "r1", status)
    _seed(engine, "r2", status)
    runs.cancel_run(engine, Runner(), run_id="r2", now=lambda: 50.0,
                    home=config().loom_home, plane=None)
    res = oc.owner_cancel(engine, "r1", actor="u1", source=oc.SOURCE_CLI, now=lambda: 50.0,
                          ledger=ledger, home=config().loom_home)
    assert res.outcome is oc.CancelOutcome.CANCELLED
    owner_row, page_row = _row(engine, "r1"), _row(engine, "r2")
    owner_row.pop("run_id")
    page_row.pop("run_id")
    assert owner_row == page_row
    assert owner_row["status"] == RunStatus.cancelled


def test_cli_cancel_writes_exactly_one_typed_event(tmp_path, env):
    """R2: a CLI cancel writes exactly one run_owner_cancelled record."""
    engine, ledger = _engine(tmp_path), _ledger(tmp_path)
    _seed(engine)
    assert _cli(engine, ledger) == 0
    records = ledger.read()
    assert len(records) == 1
    (rec,) = records
    assert rec["kind"] == event_run_owner_cancelled
    assert rec["run_id"] == "r1"
    assert rec["detail"] == {"reason": oc.CANCEL_REASON_OWNER, "actor": "u1", "source": "cli",
                             "prior_status": "resource_paused"}
    assert _row(engine)["status"] == RunStatus.cancelled


def test_cli_calls_page_cancel_path(tmp_path, env):
    """R2: the CLI cancels through loom.server.runs.cancel_run, never a second path."""
    engine, ledger = _engine(tmp_path), _ledger(tmp_path)
    _seed(engine)
    calls = _spy(env)
    assert _cli(engine, ledger) == 0
    assert len(calls) == 1
    (kw,) = calls
    assert kw["run_id"] == "r1"
    assert kw["home"] == config().loom_home
    assert kw["plane"] is None


def test_non_owner_refused(tmp_path, env):
    """R2: a non-owner is refused with a typed event and the row is untouched."""
    engine, ledger = _engine(tmp_path), _ledger(tmp_path)
    _seed(engine)
    before = _row(engine)
    assert _cli(engine, ledger, actor="u2") == 1
    (rec,) = ledger.read()
    assert rec["kind"] == event_run_owner_cancel_refused
    assert rec["detail"]["reason"] == oc.REFUSE_NOT_OWNER
    assert _row(engine) == before


@pytest.mark.parametrize("status", [RunStatus.running, RunStatus.resuming, RunStatus.queued])
def test_executing_refused(tmp_path, env, status):
    """R2: running/resuming/queued runs are refused as executing; the row is untouched."""
    engine, ledger = _engine(tmp_path), _ledger(tmp_path)
    _seed(engine, status=status)
    before = _row(engine)
    assert _cli(engine, ledger) == 1
    (rec,) = ledger.read()
    assert rec["kind"] == event_run_owner_cancel_refused
    assert rec["detail"]["reason"] == oc.REFUSE_EXECUTING
    assert rec["detail"]["observed_status"] == status.value
    assert _row(engine) == before
    assert not [r for r in ledger.read() if r["kind"] == event_run_owner_cancelled]


@pytest.mark.parametrize("status", [RunStatus.done, RunStatus.failed])
def test_terminal_refused(tmp_path, env, status):
    """R2: a terminal run is refused as already terminal; the row is untouched."""
    engine, ledger = _engine(tmp_path), _ledger(tmp_path)
    _seed(engine, status=status)
    before = _row(engine)
    assert _cli(engine, ledger) == 1
    (rec,) = ledger.read()
    assert rec["kind"] == event_run_owner_cancel_refused
    assert rec["detail"]["reason"] == oc.REFUSE_TERMINAL
    assert _row(engine) == before


def test_missing_run_refused(tmp_path, env):
    """R2: an unknown run id is refused with a typed run_not_found event."""
    engine, ledger = _engine(tmp_path), _ledger(tmp_path)
    assert _cli(engine, ledger, run_id="nope") == 1
    (rec,) = ledger.read()
    assert rec["kind"] == event_run_owner_cancel_refused
    assert rec["detail"]["reason"] == oc.REFUSE_RUN_NOT_FOUND
    assert rec["run_id"] == "nope"


def test_cancel_loses_to_an_approval_accepted_first(tmp_path, env):
    """R2: an approval accepted between the read and the claim wins; the cancel is refused."""
    engine, ledger = _engine(tmp_path), _ledger(tmp_path)
    _seed(engine, status=RunStatus.awaiting_approval)
    calls = _spy(env)

    def approve_then_now() -> float:
        with Session(engine) as session:
            session.get(Run, "r1").status = RunStatus.resuming
            session.commit()
        return 50.0

    res = oc.owner_cancel(engine, "r1", actor="u1", source=oc.SOURCE_PAGE, now=approve_then_now,
                          ledger=ledger, home=config().loom_home)
    assert res.reason == oc.REFUSE_STATUS_CHANGED
    assert _row(engine)["status"] == RunStatus.resuming
    assert calls == []
    (rec,) = ledger.read()
    assert rec["kind"] == event_run_owner_cancel_refused
    assert not [r for r in ledger.read() if r["kind"] == event_run_owner_cancelled]
