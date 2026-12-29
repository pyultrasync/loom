"""DB-backed QuotaLedger adapter — GRAPH-SPEC §6.2 / §8 quota_ledger table.

The in-memory QuotaLedger's monotonic domain is per-process and meaningless
across the graph/server boundary [F8]; this adapter persists to the wall-clock
``quota_ledger`` table so usage aggregates across separate processes and the
E10 soft-limit fires cross-process. Same read interface as the in-memory
ledger (tokens_in_window / soft_limited) so Runner.apply_quota feeds ONE code
path. Timestamps and window boundaries are WALL-CLOCK; ``now=`` is the
injectable seam (real clock default) — no bare time reachable from tests.
"""
from __future__ import annotations

import time
from collections.abc import Callable

from sqlmodel import Session, select

from loom.core.transports import TokenUsage
from loom.storage import QuotaLedger as QuotaLedgerRow
from loom.storage import record_quota


class DBQuotaLedger:
    def __init__(self, engine, *, now: Callable[[], float] = time.time) -> None:
        self._engine = engine
        self._now = now

    def record(
        self, user_id: str, run_id: str, usage: TokenUsage, *, timestamp: float | None = None
    ) -> None:
        ts = self._now() if timestamp is None else timestamp
        with Session(self._engine) as session:
            record_quota(
                session,
                user_id=user_id,
                run_id=run_id,
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                cache_read_input_tokens=usage.cache_read_input_tokens,
                cache_creation_input_tokens=usage.cache_creation_input_tokens,
                now=lambda: ts,
            )

    def tokens_in_window(self, user_id: str, *, window_start: float, window_end: float) -> int:
        with Session(self._engine) as session:
            rows = session.exec(
                select(QuotaLedgerRow).where(
                    QuotaLedgerRow.user_id == user_id,
                    QuotaLedgerRow.ts >= window_start,
                    QuotaLedgerRow.ts < window_end,
                )
            ).all()
        return sum(r.input_tokens + r.output_tokens for r in rows)

    def soft_limited(
        self, user_id: str, *, budget: int, window_start: float, window_end: float
    ) -> bool:
        return (
            self.tokens_in_window(user_id, window_start=window_start, window_end=window_end)
            >= budget
        )
