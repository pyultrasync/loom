"""Run admission + per-user/global caps + windowed token-quota ledger.

Runs spawn as POSIX session/group leaders so cancel kills the whole tree with
one killpg. Admission checks the per-user cap FIRST, then the global cap, in
FIFO queue order. Quota budget and window boundaries are injected per call —
no subscription model or percentage constant lives here. All process control
is keyed on signals and returncodes, never on child output; all clock reads
go through the injected sleep/monotonic seams.
"""
from __future__ import annotations

import os
import signal
import subprocess
import time
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from pydantic import BaseModel

from loom.config import Config
from loom.config import config as _config
from loom.core.transports import TokenUsage


class RunStatus(str, Enum):
    RUNNING = "running"
    QUEUED = "queued"
    QUOTA_PAUSED = "quota_paused"
    DONE = "done"
    CANCELLED = "cancelled"
    FAILED = "failed"


_LIVE_STATUSES = frozenset({RunStatus.RUNNING, RunStatus.QUEUED, RunStatus.QUOTA_PAUSED})


class RunAlreadyLiveError(Exception):
    """submit() targeted a run_id that already has a LIVE entry — GRAPH-SPEC
    §5.3: never a silent overwrite, so caps count honestly."""

    def __init__(self, run_id: str, status: RunStatus) -> None:
        super().__init__(f"run {run_id!r} already live with status {status.value}")
        self.run_id = run_id
        self.status = status


class LedgerEntry(BaseModel):
    user_id: str
    run_id: str
    usage: TokenUsage
    timestamp: float


class QuotaLedger:
    """In-memory (user, run, TokenUsage, timestamp) ledger with window sums."""

    def __init__(self) -> None:
        self._entries: list[LedgerEntry] = []

    def record(self, user_id: str, run_id: str, usage: TokenUsage, *, timestamp: float) -> None:
        self._entries.append(
            LedgerEntry(user_id=user_id, run_id=run_id, usage=usage, timestamp=timestamp)
        )

    def tokens_in_window(self, user_id: str, *, window_start: float, window_end: float) -> int:
        return sum(
            e.usage.input_tokens + e.usage.output_tokens
            for e in self._entries
            if e.user_id == user_id and window_start <= e.timestamp < window_end
        )

    def soft_limited(
        self, user_id: str, *, budget: int, window_start: float, window_end: float
    ) -> bool:
        return (
            self.tokens_in_window(user_id, window_start=window_start, window_end=window_end)
            >= budget
        )


@dataclass
class RunState:
    user_id: str
    run_id: str
    status: RunStatus
    proc: object | None = None
    pgid: int | None = None
    failure_class: str | None = None

    @property
    def tag(self) -> str:
        return f"{self.user_id}:{self.run_id}"


RUN_LOGS_DIR = Path("work/state/run_logs")


def _spawn_group_leader(body: list[str], run_id: str = "unidentified") -> subprocess.Popen[bytes]:
    # start_new_session makes the child a session/group leader: getpgid(pid) == pid.
    # stdout+stderr go to a durable per-run log (resolved absolute at spawn time,
    # from the SPAWNER's cwd — the orchestrator checkout): a run process must not
    # be able to die silently (2026-08-15: a week of 45-second ghost runs whose
    # crash output and self-identification line went to a discarded pipe).
    log_dir = RUN_LOGS_DIR.resolve()
    log_dir.mkdir(parents=True, exist_ok=True)
    log = open(log_dir / f"{run_id}.log", "ab", buffering=0)  # noqa: SIM115 — the fd must OUTLIVE this frame; Popen owns it for the child's lifetime
    return subprocess.Popen(body, start_new_session=True, stdout=log, stderr=log)


class Runner:
    def __init__(
        self,
        *,
        per_user_max_parallel: int | None = None,
        max_parallel_agents: int | None = None,
        cfg: Config | None = None,
        spawn=None,
        killpg=None,
        sleep=None,
        monotonic=None,
        ledger=None,
        emit=None,
    ) -> None:
        cfg = cfg or _config()
        self.per_user_max_parallel = (
            per_user_max_parallel if per_user_max_parallel is not None else cfg.per_user_max_parallel
        )
        self.max_parallel_agents = (
            max_parallel_agents if max_parallel_agents is not None else cfg.max_parallel_agents
        )
        self.spawn = spawn or _spawn_group_leader
        self.killpg = killpg or os.killpg
        self.sleep = sleep or time.sleep
        self.monotonic = monotonic or time.monotonic
        self.ledger = ledger if ledger is not None else QuotaLedger()
        self.emit = emit or (lambda **_: None)
        self._held_classes: set[str] = set()
        self._runs: dict[str, RunState] = {}
        self._queue: list[str] = []
        self._bodies: dict[str, object] = {}
        self._quota_paused_users: set[str] = set()

    # ── counters ───────────────────────────────────────────────────────
    def _running_for(self, user_id: str) -> int:
        return sum(
            1
            for s in self._runs.values()
            if s.user_id == user_id and s.status == RunStatus.RUNNING
        )

    def _running_total(self) -> int:
        return sum(1 for s in self._runs.values() if s.status == RunStatus.RUNNING)

    # ── admission ──────────────────────────────────────────────────────
    def _admit(self) -> None:
        if self._held_classes:
            return
        for run_id in list(self._queue):
            state = self._runs[run_id]
            if state.status != RunStatus.QUEUED:
                continue
            if state.user_id in self._quota_paused_users:
                continue
            if self._running_for(state.user_id) >= self.per_user_max_parallel:
                continue
            if self._running_total() >= self.max_parallel_agents:
                continue
            self._spawn(state, self._bodies[run_id])

    def _spawn(self, state: RunState, body: object) -> None:
        try:
            proc = self.spawn(body, state.run_id)
        except TypeError:  # injected test spawns keep the one-arg signature
            proc = self.spawn(body)
        state.proc = proc
        state.pgid = proc.pid
        state.status = RunStatus.RUNNING
        self._queue.remove(state.run_id)

    # ── public surface ─────────────────────────────────────────────────
    def submit(self, user_id: str, run_id: str, body: object) -> RunState:
        existing = self._runs.get(run_id)
        if existing is not None and existing.status in _LIVE_STATUSES:
            raise RunAlreadyLiveError(run_id, existing.status)
        state = RunState(user_id=user_id, run_id=run_id, status=RunStatus.QUEUED)
        self._runs[run_id] = state
        self._bodies[run_id] = body
        self._queue.append(run_id)
        self._admit()
        return state

    def cancel(self, run_id: str) -> None:
        state = self._runs[run_id]
        if state.status == RunStatus.RUNNING and state.pgid is not None:
            self.killpg(state.pgid, signal.SIGTERM)
            state.status = RunStatus.CANCELLED
            self.emit(run_id=run_id, reason="operator_cancel")
        elif state.status == RunStatus.QUEUED:
            if run_id in self._queue:
                self._queue.remove(run_id)
            state.status = RunStatus.CANCELLED
        self._admit()

    def hold(self, resource_class: str) -> None:
        """Freeze admission on a resource class — a per-class fleet hold
        (GRAPH-SPEC §6.1). In-memory only: §5.4 rebuilds runner state empty on
        boot, so a hold never outlives the process (the reconciler re-pauses)."""
        self._held_classes.add(resource_class)

    def release(self, resource_class: str) -> None:
        """Lift a resource-class hold and re-run admission (GRAPH-SPEC §6.1)."""
        self._held_classes.discard(resource_class)
        self._admit()

    def held_classes(self) -> frozenset[str]:
        return frozenset(self._held_classes)

    def reap(self) -> None:
        for run_id, state in list(self._runs.items()):
            if state.status != RunStatus.RUNNING:
                continue
            rc = state.proc.poll()
            if rc is None:
                continue
            if rc == 0:
                # Clean exit: free the admission slot, assert no disposition.
                # Durable done/failed is owned by graph_main + the reconciler;
                # reap is not a durable-status writer.
                del self._runs[run_id]
                self._bodies.pop(run_id, None)
            else:
                # Nonzero exit: in-memory FAILED tagged with the taxonomy's
                # documented default class 'work' as a plain field (no
                # failures.py call — reap holds no exception to classify).
                state.status = RunStatus.FAILED
                state.failure_class = "work"
        self._admit()

    def apply_quota(
        self, user_id: str, *, budget: int, window_start: float, window_end: float
    ) -> None:
        if self.ledger.soft_limited(
            user_id, budget=budget, window_start=window_start, window_end=window_end
        ):
            self._quota_paused_users.add(user_id)
            for state in self._runs.values():
                if state.user_id == user_id and state.status == RunStatus.QUEUED:
                    state.status = RunStatus.QUOTA_PAUSED
        else:
            self._quota_paused_users.discard(user_id)
            for state in self._runs.values():
                if state.user_id == user_id and state.status == RunStatus.QUOTA_PAUSED:
                    state.status = RunStatus.QUEUED
            self._admit()

    def record_usage(self, user_id: str, run_id: str, usage: TokenUsage) -> None:
        self.ledger.record(user_id, run_id, usage, timestamp=self.monotonic())
