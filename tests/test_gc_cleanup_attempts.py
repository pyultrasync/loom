"""Hermetic tests for bound-workspace-cleanup-attempts (loom.core.gc).

SIMULATION E4 (workspace reclaim): a worktree that cannot be removed must not be
retried on every GC pass forever. The per-subject cleanup bounds attempts and
emits exactly one typed give-up event; a cleanable subject still cleans and emits
no give-up. All state under tmp_path; injected now=, no real sleeps, no network.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from sqlmodel import Session

from loom.config import reset_config
from loom.core.gc import run_gc
from loom.storage import Run, RunStatus, init_db, make_engine
from loom.workspace.worktrees import Lease, _write_lease

pytestmark = pytest.mark.unit

FIXED = 1_000_000.0
AGE = 86_400


@pytest.fixture(autouse=True)
def _fresh_config(monkeypatch):
    for k in ("GC_AGE_SEC", "EVENTS_KEEP_DAYS", "GC_CLEANUP_MAX_ATTEMPTS"):
        monkeypatch.delenv(k, raising=False)
    reset_config()
    yield
    reset_config()


class SpyRemove:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def __call__(self, lease: Lease, *, home: Path, force: bool = False, **kw) -> None:
        self.calls.append(lease.run_id)


def _make_engine(tmp_path: Path):
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    return engine


def _insert(engine, run_id: str, status: RunStatus, *, updated_ts: float) -> None:
    with Session(engine) as session:
        session.add(Run(run_id=run_id, user_id="u", status=status, updated_ts=updated_ts))
        session.commit()


def _lease_for(home: Path, run_id: str) -> None:
    _write_lease(home, Lease(
        repo_url="https://github.com/a/r", mirror="", user_id="u", run_id=run_id,
        slug="s", path=str(home / "work" / "u" / run_id / "s"),
        branch=f"impl/s-{run_id}", state="leased", created_ts=1.0))


def _giveups(events_path: Path) -> list[dict]:
    if not events_path.exists():
        return []
    return [json.loads(ln) for ln in events_path.read_text().splitlines()
            if json.loads(ln)["kind"] == "gc_worktree_cleanup_gave_up"]


def test_gives_up_exactly_once_after_bounded_attempts(tmp_path, monkeypatch):
    """E4: an un-removable subject is bounded — the give-up event fires exactly
    once on the pass the cap is reached, and later passes make no further attempt
    and emit no further event (durable across passes/restarts)."""
    monkeypatch.setenv("GC_CLEANUP_MAX_ATTEMPTS", "3")
    reset_config()
    engine = _make_engine(tmp_path)
    home = tmp_path / "home"
    _insert(engine, "stuck", RunStatus.done, updated_ts=FIXED - AGE - 5)
    _lease_for(home, "stuck")
    ckpt = tmp_path / "state" / "checkpoints.sqlite"
    ckpt.parent.mkdir(parents=True, exist_ok=True)
    events = ckpt.parent / "events.jsonl"

    def boom(lease, *, home, force=False, **kw):
        raise OSError("Directory not empty")

    reports = [run_gc(engine, home=home, checkpoint_path=ckpt, now=lambda: FIXED,
                      remove_workspace=boom) for _ in range(5)]

    assert [r.cleanup_given_up for r in reports] == [0, 0, 1, 0, 0]
    given = _giveups(events)
    assert len(given) == 1
    assert given[0]["run_id"] == "stuck"
    assert given[0]["detail"]["attempts"] == 3
    assert "Directory not empty" in given[0]["detail"]["reason"]
    assert json.loads((home / "gc-cleanup-attempts.json").read_text()) == {"stuck": 3}


def test_cleanable_subject_cleans_and_emits_no_giveup(tmp_path, monkeypatch):
    """E4: a subject the seam CAN remove is torn down normally and produces no
    give-up event and no persisted attempt counter."""
    monkeypatch.setenv("GC_CLEANUP_MAX_ATTEMPTS", "3")
    reset_config()
    engine = _make_engine(tmp_path)
    home = tmp_path / "home"
    _insert(engine, "ok", RunStatus.done, updated_ts=FIXED - AGE - 5)
    _lease_for(home, "ok")
    ckpt = tmp_path / "state" / "checkpoints.sqlite"
    ckpt.parent.mkdir(parents=True, exist_ok=True)
    spy = SpyRemove()

    report = run_gc(engine, home=home, checkpoint_path=ckpt, now=lambda: FIXED,
                    remove_workspace=spy)

    assert spy.calls == ["ok"]
    assert report.worktrees_removed == 1
    assert report.cleanup_given_up == 0
    assert _giveups(ckpt.parent / "events.jsonl") == []
    assert not (home / "gc-cleanup-attempts.json").exists()
