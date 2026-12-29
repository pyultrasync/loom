"""loom.core.gc — B34 terminal-run resource GC (single pass, tick-invoked).

Long-lived deployments accumulate dead resources: worktrees/leases for runs that
finished long ago, checkpoint thread rows for terminal runs, and an ever-growing
events.jsonl. One GC pass — invoked by the running reconciler tick (the existing
periodic host; loom.liveness ships only beat/decide primitives, not a
run-iterating tick) — reclaims them for runs in a TERMINAL status
(done/failed/cancelled) whose terminal timestamp (Run.updated_ts, wall-clock) is
older than GC_AGE_SEC:

  1. tears down worktrees + leases via the EXISTING worktrees.remove_workspace
     seam (never a bare rm/rmtree);
  2. MOVES — never deletes — checkpoint thread rows (thread_id == run_id) into
     checkpoints-archive.sqlite;
  3. prunes events.jsonl lines older than EVENTS_KEEP_DAYS by APPENDING them to
     events-archive.jsonl before removing them from the main file.

Move-never-drop: every row/line that leaves a main store is first durably written
to the corresponding archive (archive commit/fsync BEFORE the main-store delete).
Age reads go through an injectable ``now=`` seam.
Every category logs a count; degenerate inputs (no terminal runs, missing
events.jsonl, empty checkpoint DB) are no-ops that still log zero and never raise.
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from sqlmodel import Session, select

from loom.core.events import EventLedger, event_gc_worktree_cleanup_gave_up
from loom.storage import Run, RunStatus
from loom.workspace.mirrors import sweep_stale_mirror_locks
from loom.workspace.worktrees import load_leases, remove_workspace

_log = logging.getLogger("loom.core.gc")

# Terminal statuses (GRAPH-SPEC §5.1) — GC CONSUMES this set; never defines it.
TERMINAL = frozenset({RunStatus.done, RunStatus.failed, RunStatus.cancelled})
_SECONDS_PER_DAY = 86400


@dataclass
class GCReport:
    worktrees_removed: int = 0
    leases_released: int = 0
    checkpoint_rows_archived: int = 0
    event_lines_pruned: int = 0
    mirror_locks_swept: int = 0
    cleanup_given_up: int = 0


def _terminal_run_ids(engine, cutoff_ts: float) -> set[str]:
    """run_ids whose status is terminal AND updated_ts <= cutoff_ts."""
    with Session(engine) as session:
        rows = session.exec(select(Run).where(Run.status.in_(tuple(TERMINAL)))).all()
    return {r.run_id for r in rows if (r.updated_ts or 0.0) <= cutoff_ts}


def _current_status(engine, run_id: str) -> RunStatus | None:
    with Session(engine) as session:
        run = session.get(Run, run_id)
    return run.status if run is not None else None


_ATTEMPTS_FILE = "gc-cleanup-attempts.json"


def _attempts_path(home: Path) -> Path:
    return home / _ATTEMPTS_FILE


def _load_attempts(home: Path) -> dict[str, int]:
    """Durable per-subject cleanup-attempt counts (run_id -> failed attempts),
    persisted across GC passes/restarts. Tolerant read: a missing or unparseable
    file yields an empty map (doctor fault-boundary idiom)."""
    p = _attempts_path(home)
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {str(k): int(v) for k, v in data.items()} if isinstance(data, dict) else {}


def _save_attempts(home: Path, attempts: dict[str, int]) -> None:
    home.mkdir(parents=True, exist_ok=True)
    _attempts_path(home).write_text(json.dumps(attempts, sort_keys=True), encoding="utf-8")


def _gc_worktrees(engine, home: Path, gc_run_ids: set[str], report: GCReport,
                  remove: Callable[..., None], *,
                  ledger: EventLedger | None = None,
                  max_attempts: int | None = None) -> None:
    """Tear down leased worktrees for GC'd runs via the seam. Status is RE-CHECKED
    at removal time (not selection time) so a run that transitioned back out of
    terminal (B35 requeue) is never torn down. One failure never aborts the sweep
    (doctor fault-boundary idiom).

    When ``max_attempts`` is set, per-subject (lease.run_id) failures are counted in
    a durable map; once a subject reaches the cap it is skipped on every later pass
    and a SINGLE typed give-up event fires (bound-workspace-cleanup-attempts) — a
    permanently-stuck workspace is reported once, not on every pass forever.
    ``max_attempts is None`` preserves the pre-bound behavior exactly."""
    attempts = _load_attempts(home) if max_attempts is not None else {}
    changed = False
    for lease in load_leases(home):
        if lease.state != "leased" or lease.run_id not in gc_run_ids:
            continue
        if _current_status(engine, lease.run_id) not in TERMINAL:
            continue  # raced back to non-terminal (requeue) — leave it
        if max_attempts is not None and attempts.get(lease.run_id, 0) >= max_attempts:
            continue  # already gave up on this subject — no attempt, no re-emit
        try:
            remove(lease, home=home, force=True)
            report.worktrees_removed += 1
            report.leases_released += 1  # remove_workspace closes the lease
            if max_attempts is not None and attempts.pop(lease.run_id, None) is not None:
                changed = True  # cleaned — clear its counter
        except Exception as exc:  # noqa: BLE001 — per-lease fault boundary (doctor idiom)
            if max_attempts is None:
                _log.exception("gc: worktree teardown failed for run %s", lease.run_id)
                continue
            attempts[lease.run_id] = attempts.get(lease.run_id, 0) + 1
            changed = True
            if attempts[lease.run_id] >= max_attempts:
                report.cleanup_given_up += 1
                if ledger is not None:
                    ledger.append(
                        kind=event_gc_worktree_cleanup_gave_up, run_id=lease.run_id,
                        detail={"attempts": attempts[lease.run_id],
                                "reason": f"{type(exc).__name__}: {exc}",
                                "path": lease.path})
                _log.error(
                    "gc: giving up worktree teardown for run %s after %d attempts: %s",
                    lease.run_id, attempts[lease.run_id], exc)
            else:
                _log.exception("gc: worktree teardown failed for run %s", lease.run_id)
    if changed:
        _save_attempts(home, attempts)


def _gc_checkpoints(checkpoint_path: Path, gc_run_ids: set[str], report: GCReport) -> None:
    """MOVE checkpoint/writes rows for GC'd threads (thread_id == run_id) into
    checkpoints-archive.sqlite: copy each table's schema verbatim, INSERT OR
    IGNORE + commit into the archive, THEN delete from the main DB (durability
    ordering). Only terminal runs' rows are touched — their graph process has
    exited, so there is no live writer (WAL covers other live threads)."""
    if not checkpoint_path.exists() or not gc_run_ids:
        return
    archive_path = checkpoint_path.parent / "checkpoints-archive.sqlite"
    src = sqlite3.connect(str(checkpoint_path))
    dst = sqlite3.connect(str(archive_path))
    try:
        tables = [r[0] for r in src.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")]
        for table in ("checkpoints", "writes"):
            if table not in tables:
                continue
            # Idempotency: the verbatim source DDL replays on every pass, so any
            # pass after the first crashed the entire GC tick with "table
            # checkpoints already exists" (caught in loom-server.err during the
            # first live self-deploy verification, 2026-08-05). Create only when
            # the archive doesn't already have the table.
            archived = dst.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (table,)).fetchone()
            if not archived:
                ddl = src.execute(
                    "SELECT sql FROM sqlite_master WHERE type='table' AND name=?",
                    (table,)).fetchone()
                if ddl and ddl[0]:
                    dst.execute(ddl[0])
            cols = [c[1] for c in src.execute(f"PRAGMA table_info({table})")]
            collist = ",".join(cols)
            ph = ",".join("?" for _ in cols)
            for rid in gc_run_ids:
                rows = src.execute(
                    f"SELECT {collist} FROM {table} WHERE thread_id=?", (rid,)
                ).fetchall()
                if not rows:
                    continue
                dst.executemany(
                    f"INSERT OR IGNORE INTO {table} ({collist}) VALUES ({ph})", rows)
                dst.commit()  # archive durable BEFORE the main delete
                src.execute(f"DELETE FROM {table} WHERE thread_id=?", (rid,))
                src.commit()
                report.checkpoint_rows_archived += len(rows)
    finally:
        src.close()
        dst.close()


def _gc_events(events_path: Path, cutoff_ts: float, report: GCReport) -> None:
    """APPEND events.jsonl lines older than the cutoff to events-archive.jsonl
    (fsynced), THEN rewrite events.jsonl with the survivors (atomic tmp+rename).
    Line-level conservation for the pass: a line that is unparseable or lacks a
    numeric ``ts`` is KEPT (never dropped)."""
    if not events_path.exists():
        return
    lines = events_path.read_text(encoding="utf-8").splitlines()
    keep: list[str] = []
    prune: list[str] = []
    for line in lines:
        if not line.strip():
            keep.append(line)
            continue
        try:
            ts = float(json.loads(line)["ts"])
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            keep.append(line)  # never drop an unparseable / ts-less line
            continue
        (prune if ts < cutoff_ts else keep).append(line)
    if not prune:
        return
    archive_path = events_path.parent / "events-archive.jsonl"
    with archive_path.open("a", encoding="utf-8") as fh:
        fh.write("".join(f"{line}\n" for line in prune))
        fh.flush()
        os.fsync(fh.fileno())  # archive durable BEFORE the main rewrite
    tmp = events_path.with_suffix(f".{uuid.uuid4().hex[:6]}.tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        fh.write("".join(f"{line}\n" for line in keep))
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, events_path)
    report.event_lines_pruned += len(prune)


def run_gc(
    engine,
    *,
    home: Path,
    checkpoint_path: Path,
    events_path: Path | None = None,
    age_sec: int | None = None,
    keep_days: int | None = None,
    now: Callable[[], float] = time.time,
    remove_workspace: Callable[..., None] = remove_workspace,
) -> GCReport:
    """One GC pass. Unset knobs default from config(); ``now`` is the injectable
    wall-clock seam (Run.updated_ts is wall-clock). Never raises on degenerate
    input — returns a zero report."""
    from loom.config import config

    cfg = config()
    age_sec = cfg.gc_age_sec if age_sec is None else age_sec
    keep_days = cfg.events_keep_days if keep_days is None else keep_days
    if events_path is None:
        events_path = checkpoint_path.parent / "events.jsonl"

    report = GCReport()
    wall = now()
    gc_run_ids = _terminal_run_ids(engine, wall - age_sec)

    ledger = EventLedger(events_path, now=now)
    for swept in sweep_stale_mirror_locks(home):
        ledger.append(kind="mirror_lock_swept", run_id="gc",
                      detail={"path": str(swept)})
        report.mirror_locks_swept += 1

    _gc_worktrees(engine, home, gc_run_ids, report, remove_workspace,
                  ledger=ledger, max_attempts=cfg.gc_cleanup_max_attempts)
    _gc_checkpoints(checkpoint_path, gc_run_ids, report)
    _gc_events(events_path, wall - keep_days * _SECONDS_PER_DAY, report)

    _log.info(
        "gc: worktrees_removed=%d leases_released=%d checkpoint_rows_archived=%d "
        "event_lines_pruned=%d mirror_locks_swept=%d", report.worktrees_removed,
        report.leases_released, report.checkpoint_rows_archived,
        report.event_lines_pruned, report.mirror_locks_swept)
    return report
