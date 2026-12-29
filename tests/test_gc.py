"""Hermetic B34 terminal-resource-GC tests (loom.core.gc.run_gc).

SIMULATION E4 (workspace reclaim) — B34 extends E4's doctor reap to
terminal-status age-based GC: worktree/lease teardown through the ONE
remove_workspace seam, move-never-drop archiving of checkpoint rows and event
lines, per-category counts, and injected-clock age windows.  All state lives
under tmp_path; no real sleeps, no network.
"""

from __future__ import annotations

import inspect
import json
import sqlite3
from pathlib import Path

import pytest
from sqlmodel import Session

import loom.core.gc as gc_mod
from loom.config import config, reset_config
from loom.core.gc import GCReport, _gc_worktrees, run_gc
from loom.storage import Run, RunStatus, init_db, make_engine
from loom.workspace.worktrees import Lease, _write_lease, load_leases

pytestmark = pytest.mark.unit

FIXED = 1_000_000.0
AGE = 86_400
KEEP_DAYS = 30
DAY = 86_400


@pytest.fixture(autouse=True)
def _fresh_config(monkeypatch):
    monkeypatch.delenv("GC_AGE_SEC", raising=False)
    monkeypatch.delenv("EVENTS_KEEP_DAYS", raising=False)
    reset_config()
    yield
    reset_config()


class SpyRemove:
    """Records seam invocations; never touches the filesystem."""

    def __init__(self) -> None:
        self.calls: list[tuple[Lease, Path, bool]] = []

    def __call__(self, lease: Lease, *, home: Path, force: bool = False, **kw) -> None:
        self.calls.append((lease, home, force))

    @property
    def run_ids(self) -> list[str]:
        return [lease.run_id for lease, _, _ in self.calls]


def test_run_gc_sweeps_stale_mirror_lock_and_emits_event(tmp_path):
    """B60/E4: run_gc's boot/GC pass sweeps a stale mirror lock and writes an
    events.jsonl record naming the swept path (ts from the injectable now=)."""
    engine = _make_engine(tmp_path)
    home = tmp_path / "home"
    mdir = home / "mirrors" / "u" / "local" / "catalogd.git"
    mdir.mkdir(parents=True)
    lock = mdir.parent / (mdir.name + ".lock")
    lock.write_text("")
    ckpt = tmp_path / "state" / "checkpoints.sqlite"
    ckpt.parent.mkdir(parents=True)
    report = run_gc(engine, home=home, checkpoint_path=ckpt, now=lambda: FIXED)
    assert report.mirror_locks_swept == 1
    assert not lock.exists()
    events = (ckpt.parent / "events.jsonl").read_text().splitlines()
    swept = [json.loads(ln) for ln in events
             if json.loads(ln)["kind"] == "mirror_lock_swept"]
    assert len(swept) == 1
    assert swept[0]["detail"]["path"] == str(lock)
    assert swept[0]["ts"] == FIXED


def _make_engine(tmp_path: Path, name: str = "loom.db"):
    engine = make_engine(f"sqlite:///{tmp_path / name}")
    init_db(engine)
    return engine


def _insert(engine, run_id: str, status: RunStatus, *, updated_ts: float,
            user_id: str = "u") -> None:
    with Session(engine) as session:
        session.add(Run(run_id=run_id, user_id=user_id, status=status,
                        updated_ts=updated_ts))
        session.commit()


def _lease_for(home: Path, run_id: str, *, state: str = "leased") -> Lease:
    lease = Lease(repo_url="https://github.com/a/r", mirror="", user_id="u",
                  run_id=run_id, slug="s", path=str(home / "work" / "u" / run_id / "s"),
                  branch=f"impl/s-{run_id}", state=state, created_ts=1.0)
    _write_lease(home, lease)
    return lease


def _make_checkpoint_db(path: Path, rows_by_thread: dict[str, int]) -> None:
    """checkpoints.sqlite with the live langgraph schema and per-thread rows
    in BOTH tables (rows_by_thread[thread] rows each)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.execute(
        "CREATE TABLE checkpoints (thread_id TEXT, checkpoint_ns TEXT, "
        "checkpoint_id TEXT, parent_checkpoint_id TEXT, type TEXT, "
        "checkpoint BLOB, metadata BLOB, "
        "PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id))")
    conn.execute(
        "CREATE TABLE writes (thread_id TEXT, checkpoint_ns TEXT, "
        "checkpoint_id TEXT, task_id TEXT, idx INTEGER, channel TEXT, "
        "type TEXT, value BLOB, "
        "PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id, task_id, idx))")
    for thread, n in rows_by_thread.items():
        for i in range(n):
            conn.execute(
                "INSERT INTO checkpoints VALUES (?,?,?,?,?,?,?)",
                (thread, "", f"ck{i}", None, "msgpack", b"\x01" + str(i).encode(),
                 b'{"m":1}'))
            conn.execute(
                "INSERT INTO writes VALUES (?,?,?,?,?,?,?,?)",
                (thread, "", f"ck{i}", f"t{i}", i, "chan", "msgpack",
                 b"\x02" + str(i).encode()))
    conn.commit()
    conn.close()


def _rows(db: Path, table: str, thread: str) -> list[tuple]:
    conn = sqlite3.connect(str(db))
    try:
        return conn.execute(
            f"SELECT * FROM {table} WHERE thread_id=? ORDER BY checkpoint_id",
            (thread,)).fetchall()
    finally:
        conn.close()


def _run(engine, tmp_path: Path, *, home: Path | None = None,
         now=lambda: FIXED, spy: SpyRemove | None = None, **kw) -> GCReport:
    return run_gc(
        engine,
        home=home if home is not None else tmp_path / "home",
        checkpoint_path=kw.pop("checkpoint_path", tmp_path / "state" / "checkpoints.sqlite"),
        age_sec=kw.pop("age_sec", AGE),
        keep_days=kw.pop("keep_days", KEEP_DAYS),
        now=now,
        remove_workspace=spy if spy is not None else SpyRemove(),
        **kw,
    )


# ── selection ─────────────────────────────────────────────────────────────────


def test_selects_only_terminal_and_old_runs(tmp_path: Path) -> None:
    """SIMULATION E4: only runs BOTH terminal (done/failed/cancelled) AND older
    than GC_AGE_SEC are selected; a young done run, a running run, and a
    resource_paused run are never torn down."""
    engine = _make_engine(tmp_path)
    home = tmp_path / "home"
    old = FIXED - AGE - 1
    _insert(engine, "done-old", RunStatus.done, updated_ts=old)
    _insert(engine, "failed-old", RunStatus.failed, updated_ts=old)
    _insert(engine, "cancelled-old", RunStatus.cancelled, updated_ts=old)
    _insert(engine, "done-young", RunStatus.done, updated_ts=FIXED - 10)
    _insert(engine, "running-old", RunStatus.running, updated_ts=old)
    _insert(engine, "paused-old", RunStatus.resource_paused, updated_ts=old)
    for rid in ("done-old", "failed-old", "cancelled-old", "done-young",
                "running-old", "paused-old"):
        _lease_for(home, rid)
    spy = SpyRemove()

    report = _run(engine, tmp_path, home=home, spy=spy)

    assert sorted(spy.run_ids) == ["cancelled-old", "done-old", "failed-old"]
    assert report.worktrees_removed == 3


def test_worktree_teardown_uses_seam_and_counts(tmp_path: Path) -> None:
    """SIMULATION E4: teardown goes through the injected remove_workspace seam
    with (lease, home=, force=True); counts match; and gc.py contains no direct
    filesystem deletion of a worktree path (no shutil.rmtree/os.remove/os.unlink)."""
    engine = _make_engine(tmp_path)
    home = tmp_path / "home"
    _insert(engine, "t1", RunStatus.done, updated_ts=FIXED - AGE - 5)
    _insert(engine, "t2", RunStatus.failed, updated_ts=FIXED - AGE - 5)
    written = {rid: _lease_for(home, rid) for rid in ("t1", "t2")}
    spy = SpyRemove()

    report = _run(engine, tmp_path, home=home, spy=spy)

    assert len(spy.calls) == 2
    for lease, call_home, force in spy.calls:
        assert call_home == home
        assert force is True
        assert lease.path == written[lease.run_id].path
    assert report.worktrees_removed == report.leases_released == 2

    src = inspect.getsource(gc_mod)
    assert "shutil.rmtree" not in src
    assert "os.remove(" not in src
    assert "os.unlink" not in src


def test_requeued_run_not_torn_down_removal_time_gate(tmp_path: Path) -> None:
    """SIMULATION E4 / B35 risk-note: a run selected as terminal but currently
    QUEUED (requeued out of terminal) is skipped by the removal-time status
    re-check — the concurrency gate over the selection→removal window."""
    engine = _make_engine(tmp_path)
    home = tmp_path / "home"
    _insert(engine, "R", RunStatus.queued, updated_ts=FIXED - AGE - 5)
    _lease_for(home, "R")
    spy = SpyRemove()
    report = GCReport()

    _gc_worktrees(engine, home, {"R"}, report, spy)

    assert spy.calls == []
    assert report.worktrees_removed == 0
    assert load_leases(home)[0].state == "leased"


# ── checkpoints ───────────────────────────────────────────────────────────────


def test_checkpoint_rows_moved_intact(tmp_path: Path) -> None:
    """SIMULATION E4: checkpoint/writes rows for a GC'd thread MOVE to
    checkpoints-archive.sqlite byte-identical and vanish from the main DB; a
    non-GC'd thread's rows are untouched and never archived."""
    engine = _make_engine(tmp_path)
    _insert(engine, "R", RunStatus.done, updated_ts=FIXED - AGE - 5)
    _insert(engine, "K", RunStatus.running, updated_ts=FIXED - AGE - 5)
    ckpt = tmp_path / "state" / "checkpoints.sqlite"
    _make_checkpoint_db(ckpt, {"R": 2, "K": 3})
    before_r = {t: _rows(ckpt, t, "R") for t in ("checkpoints", "writes")}
    before_k = {t: _rows(ckpt, t, "K") for t in ("checkpoints", "writes")}

    report = _run(engine, tmp_path, checkpoint_path=ckpt)

    archive = ckpt.parent / "checkpoints-archive.sqlite"
    for table in ("checkpoints", "writes"):
        assert _rows(archive, table, "R") == before_r[table]  # byte-identical
        assert _rows(ckpt, table, "R") == []                  # gone from main
        assert _rows(ckpt, table, "K") == before_k[table]     # untouched
        assert _rows(archive, table, "K") == []               # never archived
    assert report.checkpoint_rows_archived == 4  # 2 checkpoints + 2 writes


# ── events ────────────────────────────────────────────────────────────────────


def test_events_pruned_line_conservation(tmp_path: Path) -> None:
    """SIMULATION E4: old event lines are appended to events-archive.jsonl and
    removed from events.jsonl; fresh lines and an unparseable line survive in
    place; archive ∪ remaining == original with no loss or duplication."""
    engine = _make_engine(tmp_path)
    events = tmp_path / "state" / "events.jsonl"
    events.parent.mkdir(parents=True, exist_ok=True)
    cutoff = FIXED - KEEP_DAYS * DAY
    old = [json.dumps({"ts": cutoff - 10 - i, "kind": "old", "i": i}) for i in range(3)]
    fresh = [json.dumps({"ts": cutoff + 10 + i, "kind": "new", "i": i}) for i in range(2)]
    bad = "{bad"
    original = [old[0], fresh[0], bad, old[1], old[2], fresh[1]]
    events.write_text("".join(f"{line}\n" for line in original), encoding="utf-8")

    report = _run(engine, tmp_path, events_path=events)

    archive_lines = (events.parent / "events-archive.jsonl").read_text(
        encoding="utf-8").splitlines()
    remaining = events.read_text(encoding="utf-8").splitlines()
    assert archive_lines == old
    assert remaining == [fresh[0], bad, fresh[1]]
    assert set(archive_lines) | set(remaining) == set(original)
    assert len(archive_lines) + len(remaining) == len(original)
    assert report.event_lines_pruned == 3


# ── counts / degenerates ──────────────────────────────────────────────────────


def test_counts_match_fixture(tmp_path: Path) -> None:
    """SIMULATION E4: a combined fixture — every GCReport field equals the
    fixture-derived expected count."""
    engine = _make_engine(tmp_path)
    home = tmp_path / "home"
    _insert(engine, "g1", RunStatus.done, updated_ts=FIXED - AGE - 5)
    _insert(engine, "g2", RunStatus.cancelled, updated_ts=FIXED - AGE - 5)
    _insert(engine, "live", RunStatus.running, updated_ts=FIXED - AGE - 5)
    for rid in ("g1", "g2", "live"):
        _lease_for(home, rid)
    _lease_for(home, "g1-closed", state="closed")  # closed lease never counted
    ckpt = tmp_path / "state" / "checkpoints.sqlite"
    _make_checkpoint_db(ckpt, {"g1": 1, "g2": 2, "live": 4})
    events = ckpt.parent / "events.jsonl"
    cutoff = FIXED - KEEP_DAYS * DAY
    events.write_text(
        "".join(json.dumps({"ts": ts}) + "\n"
                for ts in (cutoff - 1, cutoff - 2, cutoff + 1)), encoding="utf-8")
    spy = SpyRemove()

    report = _run(engine, tmp_path, home=home, checkpoint_path=ckpt, spy=spy)

    assert report.worktrees_removed == 2
    assert report.leases_released == 2
    assert report.checkpoint_rows_archived == 6  # (1+2) rows × 2 tables
    assert report.event_lines_pruned == 2


def test_degenerate_cases_are_zero_noops(tmp_path: Path) -> None:
    """SIMULATION E4: no terminal runs / missing events.jsonl / absent or
    table-less checkpoint DB — each pass returns GCReport(0,0,0,0), never raises."""
    zero = GCReport()

    # (a) no terminal runs at all (plus nothing else on disk).
    engine_a = _make_engine(tmp_path, "a.db")
    _insert(engine_a, "r", RunStatus.running, updated_ts=0.0)
    assert _run(engine_a, tmp_path) == zero

    # (b) terminal-old run but missing events.jsonl / no leases / no checkpoint DB.
    engine_b = _make_engine(tmp_path, "b.db")
    _insert(engine_b, "t", RunStatus.done, updated_ts=0.0)
    assert _run(engine_b, tmp_path) == zero

    # (c) checkpoint DB present but EMPTY (no tables).
    empty = tmp_path / "state" / "empty.sqlite"
    empty.parent.mkdir(parents=True, exist_ok=True)
    sqlite3.connect(str(empty)).close()
    assert _run(engine_b, tmp_path, checkpoint_path=empty) == zero


# ── injected clock ────────────────────────────────────────────────────────────


def test_age_and_keep_days_use_injected_now(tmp_path: Path) -> None:
    """SIMULATION E4: wall-clock age is driven ENTIRELY by the injected ``now``
    seam — flipping now flips run selection across the GC_AGE_SEC boundary and
    event pruning across the EVENTS_KEEP_DAYS boundary, with no real time."""
    engine = _make_engine(tmp_path)
    home = tmp_path / "home"
    _insert(engine, "edge", RunStatus.done, updated_ts=FIXED - AGE)  # exactly at cutoff
    _lease_for(home, "edge")
    events = tmp_path / "state" / "events.jsonl"
    events.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps({"ts": FIXED - KEEP_DAYS * DAY})  # exactly at cutoff

    # now = FIXED - 1: run is 1s too young (updated_ts > cutoff); line ts >= cutoff → kept.
    events.write_text(line + "\n", encoding="utf-8")
    spy_young = SpyRemove()
    report = _run(engine, tmp_path, home=home, now=lambda: FIXED - 1, spy=spy_young)
    assert spy_young.calls == []
    assert report.event_lines_pruned == 0

    # now = FIXED + 1: run qualifies (updated_ts <= cutoff); line ts < cutoff → pruned.
    spy_old = SpyRemove()
    report = _run(engine, tmp_path, home=home, now=lambda: FIXED + 1, spy=spy_old)
    assert spy_old.run_ids == ["edge"]
    assert report.event_lines_pruned == 1


# ── config knobs ──────────────────────────────────────────────────────────────


def test_config_defaults_and_override(tmp_path: Path, monkeypatch) -> None:
    """SIMULATION E4: config defaults (GC_AGE_SEC=86400, EVENTS_KEEP_DAYS=30)
    and env override via reset_config — run_gc with age_sec/keep_days left None
    honors the env values."""
    assert config().gc_age_sec == 86400
    assert config().events_keep_days == 30

    monkeypatch.setenv("GC_AGE_SEC", "10")
    monkeypatch.setenv("EVENTS_KEEP_DAYS", "1")
    reset_config()

    engine = _make_engine(tmp_path)
    home = tmp_path / "home"
    _insert(engine, "quick", RunStatus.done, updated_ts=FIXED - 11)  # older than 10s
    _lease_for(home, "quick")
    events = tmp_path / "state" / "events.jsonl"
    events.parent.mkdir(parents=True, exist_ok=True)
    events.write_text(
        json.dumps({"ts": FIXED - DAY - 1}) + "\n"  # older than 1 day → pruned
        + json.dumps({"ts": FIXED - 100}) + "\n",   # fresh → kept
        encoding="utf-8")
    spy = SpyRemove()

    report = run_gc(engine, home=home,
                    checkpoint_path=tmp_path / "state" / "checkpoints.sqlite",
                    now=lambda: FIXED, remove_workspace=spy)

    assert spy.run_ids == ["quick"]
    assert report.event_lines_pruned == 1
    assert len(events.read_text(encoding="utf-8").splitlines()) == 1


def test_gc_checkpoints_second_pass_is_idempotent(tmp_path):
    """Regression: the archive-table DDL replayed verbatim on every pass, so the
    SECOND gc pass crashed with 'table checkpoints already exists' — killing the
    whole 300s GC tick forever after the first archive (found in loom-server.err
    during the first live self-deploy verification, 2026-08-05)."""
    import sqlite3

    from loom.core.gc import GCReport, _gc_checkpoints
    cp = tmp_path / "checkpoints.sqlite"
    con = sqlite3.connect(str(cp))
    con.execute("CREATE TABLE checkpoints (thread_id TEXT, data BLOB)")
    con.execute("CREATE TABLE writes (thread_id TEXT, data BLOB)")
    con.executemany("INSERT INTO checkpoints VALUES (?, ?)",
                    [("r1", b"x"), ("r2", b"y")])
    con.commit(); con.close()
    r1 = GCReport()
    _gc_checkpoints(cp, {"r1"}, r1)
    assert r1.checkpoint_rows_archived == 1
    r2 = GCReport()
    _gc_checkpoints(cp, {"r2"}, r2)  # crashed before the fix
    assert r2.checkpoint_rows_archived == 1
