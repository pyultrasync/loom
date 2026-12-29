"""In-process EventBus broker (DASHBOARD-SPEC §2.1).

One asyncio-native fan-out broker. The payload unit is a rendered partial —
``(element_id, html)``; the feed layer owns wrapping it into Datastar SSE
framing, the bus never speaks SSE and never reads the DB (§2.1). The
routes/render layer registers each live region's renderer once
(``register_view``); each open feed connection gets its own bounded queue
(``subscribe``); ``publish`` marks a region dirty and RETURNS IMMEDIATELY —
delivery happens on an internal per-element debounce task the bus itself
stores, so the caller's loop (the DB-poll tick) never stalls and sequential
awaited publishes inside one window coalesce to ONE render (red-review
F-BUS-1: an inline-await debounce gave the documented caller zero coalescing
and an N×100ms serial stall, and the create_task workaround drops updates via
unstored, GC-able tasks). ``snapshot`` renders every registered view now — the
state-carrying reconnect payload (§4.1) the feed pushes before any delta.

Slow-consumer policy (red-review F-BUS-2): subscriber queues are bounded
(``max_queue``); on overflow the OLDEST payload is dropped for the newest —
every payload is a full render addressed by element id, so the newest state
always supersedes and a stalled SSE client can never grow memory unbounded.

A raising ``render()`` is contained: the failing region is skipped (in both
publish delivery and snapshot) so one bad renderer can neither kill the poll
loop nor blank the other N-1 regions on reconnect.

The debounce wait rides a keyword-only ``sleep=`` seam defaulting to the real
``asyncio.sleep`` (injectable-waits doctrine), so hermetic tests satisfy the
wait instantly with a fake.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable

_log = logging.getLogger("loom.ui.bus")


class EventBus:
    """In-process (element_id, html) fan-out broker — DASHBOARD-SPEC §2.1."""

    def __init__(self, *, debounce_ms: int = 100, max_queue: int = 256,
                 sleep=None, monotonic=None) -> None:
        self._debounce_s = debounce_ms / 1000
        self._max_queue = max_queue
        self._sleep = sleep or asyncio.sleep
        self._monotonic = monotonic or time.monotonic
        self._views: dict[str, Callable[[], str]] = {}
        self._subs: dict[str, asyncio.Queue[tuple[str, str]]] = {}
        self._pending: dict[str, asyncio.Task] = {}  # element_id → stored debounce task
        self._next_sub = 0

    def register_view(self, element_id: str, render: Callable[[], str]) -> None:
        """Register a live region's renderer once at composition time. The
        registry drives snapshot() and publish()."""
        self._views[element_id] = render

    def subscribe(self) -> tuple[str, asyncio.Queue[tuple[str, str]]]:
        """One BOUNDED queue per open feed connection → (sub_id, queue of
        (element_id, html)); overflow drops oldest (module docstring)."""
        self._next_sub += 1
        sub_id = str(self._next_sub)
        queue: asyncio.Queue[tuple[str, str]] = asyncio.Queue(maxsize=self._max_queue)
        self._subs[sub_id] = queue
        return sub_id, queue

    def unsubscribe(self, sub_id: str) -> None:
        """Drop a connection's queue on feed teardown; idempotent."""
        self._subs.pop(sub_id, None)

    async def publish(self, element_id: str) -> None:
        """Mark the region dirty and return immediately. The first publish in a
        quiet window starts (and STORES) one debounce task for the element;
        further publishes inside the window are no-ops — the task renders ONCE
        after the window, reading the latest state (trailing edge), and fans
        out. Unregistered element_id → no-op (never raises)."""
        if element_id not in self._views:
            return
        if element_id in self._pending:
            return  # window already open; the trailing render reads latest state
        self._pending[element_id] = asyncio.create_task(self._flush(element_id))

    async def _flush(self, element_id: str) -> None:
        try:
            await self._sleep(self._debounce_s)
            render = self._views.get(element_id)
            if render is None:
                return
            try:
                payload = (element_id, render())
            except Exception:  # noqa: BLE001 — containment barrier: renderers are arbitrary
                _log.exception("render failed for %s — region skipped", element_id)
                return
            for queue in self._subs.values():
                self._offer(queue, payload)
        finally:
            self._pending.pop(element_id, None)

    def _offer(self, queue: asyncio.Queue[tuple[str, str]],
               payload: tuple[str, str]) -> None:
        """Non-blocking enqueue with drop-oldest on overflow: the newest full
        render always supersedes (payloads are idempotent by element id)."""
        try:
            queue.put_nowait(payload)
        except asyncio.QueueFull:
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:  # pragma: no cover - racing consumer
                pass
            queue.put_nowait(payload)

    def snapshot(self) -> list[tuple[str, str]]:
        """Render EVERY registered view now — the state-carrying reconnect
        payload (§4.1): the feed pushes all of these before any delta. A
        raising renderer is skipped so one bad region cannot blank the rest."""
        out: list[tuple[str, str]] = []
        for element_id, render in self._views.items():
            try:
                out.append((element_id, render()))
            except Exception:  # noqa: BLE001 — containment barrier: renderers are arbitrary
                _log.exception("snapshot render failed for %s — region skipped",
                               element_id)
        return out
