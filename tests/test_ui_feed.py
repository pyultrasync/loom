"""GET /ui/feed SSE generator — hermetic feed-loop tests (DASHBOARD-SPEC §4.1).

Drives feed_events directly with a fake runs source and fake waits: the bus
trailing edge fires at once (debounce_ms=0 + immediate sleep) and the feed's
poll wait SETTLES the bus (drains bus._pending) before the next tick, so the
whole stream is deterministic and no real clock is reachable; max_ticks bounds
the generator so the suite cannot deadlock (SIMULATION: dashboard feed
reconnect + delta shape, DASHBOARD-SPEC §4.1).
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from datastar_py.fastapi import DatastarResponse

from loom.ui.bus import EventBus
from loom.ui.feed import feed, feed_events

pytestmark = pytest.mark.unit


@pytest.fixture
def anyio_backend():
    return "asyncio"


async def _settle(bus: EventBus) -> None:
    while bus._pending:
        await asyncio.sleep(0)


def _immediate_bus() -> EventBus:
    async def _fire(_delay):  # trailing edge fires with no real wait
        return
    return EventBus(debounce_ms=0, sleep=_fire)


@pytest.mark.anyio
async def test_snapshot_frames_precede_deltas():
    """T-FEED-1 (§4.1): full renders of every registered region first, then
    only the changed element's delta."""
    bus = _immediate_bus()
    current = {"1": "queued"}
    bus.register_view("run-1", lambda: f"<div id='run-1'>{current['1']}</div>")
    bus.register_view("needs-me", lambda: "<ul id='needs-me'/>")

    updates = iter([{}, {"1": "running"}, {}])

    def read():
        current.update(next(updates))
        return dict(current)

    async def settle_sleep(_poll_sec):
        await _settle(bus)

    frames = [
        f async for f in feed_events(
            bus, read_statuses=read, sleep=settle_sleep, max_ticks=2, poll=True
        )
    ]

    assert len(frames) == 4
    assert "queued" in frames[0] and "run-1" in frames[0]   # snapshot: run card
    assert "needs-me" in frames[1]                          # snapshot: needs-me
    assert "running" in frames[2] and "run-1" in frames[2]  # delta: changed card
    assert "needs-me" in frames[3]  # §2.1: any change also refreshes needs-me (F3)


@pytest.mark.anyio
async def test_status_change_emits_only_the_changed_element_delta():
    """T-FEED-2 (§4.1): a status change in the fake runs source produces exactly
    ONE partial delta — the changed element only — through the bus."""
    bus = _immediate_bus()
    current = {"1": "queued", "2": "queued"}
    bus.register_view("run-1", lambda: f"<div id='run-1'>{current['1']}</div>")
    bus.register_view("run-2", lambda: f"<div id='run-2'>{current['2']}</div>")

    updates = iter([{}, {"1": "running"}, {}])

    def read():
        current.update(next(updates))
        return dict(current)

    async def settle_sleep(_poll_sec):
        await _settle(bus)

    frames = [
        f async for f in feed_events(
            bus, read_statuses=read, sleep=settle_sleep, max_ticks=2, poll=True
        )
    ]

    deltas = frames[2:]  # frames 0,1 are the two snapshot renders
    assert len(deltas) == 1
    assert "run-1" in deltas[0] and "running" in deltas[0]
    assert all("run-2" not in d for d in deltas)  # unchanged element never re-sent


@pytest.mark.anyio
async def test_poll_wait_uses_injected_sleep_seam_and_is_bounded():
    """T-FEED-3 (injectable-waits): every poll wait goes through the injected
    sleep — no real-clock wait — and the generator is max_ticks-bounded."""
    bus = _immediate_bus()
    bus.register_view("run-1", lambda: "<div id='run-1'>queued</div>")
    calls: list[float] = []

    async def rec_sleep(poll_sec):
        calls.append(poll_sec)
        await _settle(bus)

    frames = [
        f async for f in feed_events(
            bus, read_statuses=lambda: {"1": "queued"},
            sleep=rec_sleep, poll_sec=0.25, max_ticks=3, poll=True,
        )
    ]

    assert calls == [0.25, 0.25, 0.25]   # one injected wait per tick, bounded
    assert len(frames) == 1              # snapshot only; no status change → no deltas
    assert "run-1" in frames[0]


@pytest.mark.anyio
async def test_route_returns_datastar_response_without_consuming_stream():
    """T-FEED-4 (§4.2): GET /ui/feed returns a datastar-py DatastarResponse
    built over feed_events; constructing it never iterates the generator, so no
    DB read or infinite poll runs (the stream is consumed by a live client)."""
    bus = _immediate_bus()
    bus.register_view("run-1", lambda: "<div id='run-1'>queued</div>")
    app_state = SimpleNamespace(
        ui_bus=bus, ui_engine=object(), ui_feed_sleep=None, ui_feed_poll_sec=1.0
    )
    request = SimpleNamespace(app=SimpleNamespace(state=app_state),
                              cookies={"loom_session": "t"})

    import loom.server.sessions as S
    orig = S.resolve_session
    S.resolve_session = lambda *a, **k: object()  # authed (F1)
    try:
        resp = await feed(request)  # does not start the generator
    finally:
        S.resolve_session = orig

    assert isinstance(resp, DatastarResponse)


@pytest.mark.anyio
async def test_baseline_is_read_before_snapshot_no_transition_lost():
    """T-FEED-5 (red-review F1): a status change that lands WHILE the snapshot
    frames are being sent must still be delivered as a delta. Baseline-first
    ordering makes the race produce a delta (or at worst a duplicate morph),
    never a permanent loss."""
    bus = _immediate_bus()
    current = {"1": "queued"}
    bus.register_view("run-1", lambda: f"<div id='run-1'>{current['1']}</div>")

    reads = {"n": 0}

    def read():
        reads["n"] += 1
        return dict(current)

    async def settle_sleep(_poll_sec):
        await _settle(bus)

    gen = feed_events(bus, read_statuses=read, sleep=settle_sleep, max_ticks=2,
                      poll=True)
    first = await gen.__anext__()  # snapshot frame in flight; baseline already read
    assert "queued" in first
    current["1"] = "failed"  # terminal transition DURING the snapshot send
    rest = [f async for f in gen]
    assert any("failed" in f and "run-1" in f for f in rest), (
        "transition during snapshot send was lost — baseline must be read "
        "before the snapshot is yielded")


@pytest.mark.anyio
async def test_generator_close_unsubscribes_from_bus():
    """T-FEED-6 (red-review F6): tearing down the generator mid-stream (client
    disconnect → aclose) MUST drop the connection's bus subscription — dead
    queues never accumulate."""
    bus = _immediate_bus()
    bus.register_view("run-1", lambda: "<div id='run-1'/>")

    async def settle_sleep(_poll_sec):
        await _settle(bus)

    gen = feed_events(bus, read_statuses=dict, sleep=settle_sleep,
                      max_ticks=None)
    await gen.__anext__()  # snapshot frame — subscription now live
    assert len(bus._subs) == 1
    await gen.aclose()  # mid-stream disconnect
    assert bus._subs == {}
