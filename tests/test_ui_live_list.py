"""B12 slice 2a — the ALL-RUNS list as a live region (DASHBOARD-SPEC §4.5).

The shared poller (feed.poll_run_statuses) publishes the whole ``runs-list``
container ONLY when the run SET changes (a run id appears or disappears), so a
page opened before a run started still shows it; status-only ticks keep the
cheaper per-run card morph and never re-patch the list. Real EventBus, real
poller, injectable fake waits — no browser, no network, no real clock.
"""

from __future__ import annotations

import asyncio

import pytest

from loom.ui.bus import EventBus
from loom.ui.feed import poll_run_statuses

pytestmark = pytest.mark.unit


@pytest.fixture
def anyio_backend():
    return "asyncio"


def _immediate_bus() -> EventBus:
    async def _fire(_delay):  # trailing edge fires with no real wait
        return

    return EventBus(debounce_ms=0, sleep=_fire)


async def _settle(bus: EventBus) -> None:
    while bus._pending:
        await asyncio.sleep(0)


def _drain(queue) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    while not queue.empty():
        out.append(queue.get_nowait())
    return out


def _wire(bus: EventBus, live: dict[str, str]) -> None:
    """Register the runs-list live region plus a per-run card view for each id
    the poller may publish, all reading the mutable ``live`` snapshot."""
    bus.register_view(
        "runs-list",
        lambda: "<div id='runs-list'>" + " ".join(sorted(live)) + "</div>",
    )
    for run_id in ("a", "b"):
        bus.register_view(f"run-{run_id}",
                          lambda rid=run_id: f"<div id='run-{rid}'/>")


async def _run(bus: EventBus, states: list[dict[str, str]],
               live: dict[str, str]) -> None:
    it = iter(states)

    def read():
        snap = dict(next(it))
        live.clear()
        live.update(snap)
        return snap

    async def settle_sleep(_poll_sec):
        await _settle(bus)

    await poll_run_statuses(bus, read_statuses=read, sleep=settle_sleep,
                            poll_sec=0.0, max_ticks=len(states))


@pytest.mark.anyio
async def test_new_run_patches_the_whole_list():
    """A run id that appears (set change) publishes ``runs-list`` to an already
    subscribed connection — the page opened before the run started now shows
    it."""
    bus = _immediate_bus()
    live: dict[str, str] = {}
    _wire(bus, live)
    _sub, queue = bus.subscribe()
    await _run(bus, [{}, {"a": "queued"}], live)
    frames = _drain(queue)
    assert any(eid == "runs-list" and "a" in html for eid, html in frames)


@pytest.mark.anyio
async def test_status_only_change_does_not_repatch_the_list():
    """A status-only change (same run SET) patches ONLY the per-run card, never
    the whole ``runs-list`` container."""
    bus = _immediate_bus()
    live: dict[str, str] = {}
    _wire(bus, live)
    _sub, queue = bus.subscribe()
    await _run(bus, [{"a": "queued"}, {"a": "running"}], live)
    frames = _drain(queue)
    assert any(eid == "run-a" for eid, _ in frames)      # per-card morph fired
    assert all(eid != "runs-list" for eid, _ in frames)  # list NOT re-patched


@pytest.mark.anyio
async def test_removed_run_patches_the_whole_list():
    """A run id that disappears (set change) publishes ``runs-list`` and the
    dropped id is gone from the rendered container."""
    bus = _immediate_bus()
    live: dict[str, str] = {}
    _wire(bus, live)
    _sub, queue = bus.subscribe()
    await _run(bus, [{"a": "queued", "b": "queued"}, {"a": "queued"}], live)
    frames = _drain(queue)
    list_frames = [html for eid, html in frames if eid == "runs-list"]
    assert list_frames                                   # the list WAS re-patched
    assert all("b" not in html for html in list_frames)  # dropped run gone
