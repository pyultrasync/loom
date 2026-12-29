"""EventBus in-process broker — DASHBOARD-SPEC §2.1 + §4.3 (append+coalesce).

Hermetic: the per-element-id trailing-edge debounce runs behind an injected
GatedSleep that records the requested delay and parks until the test releases
it — the test, not the wall clock, decides when the trailing edge fires. The
only asyncio primitive used for scheduling is asyncio.sleep(0), a yield, never
a real-clock wait.

Semantics under test (post red-review F-BUS-1/2): publish() marks dirty and
RETURNS IMMEDIATELY — one stored internal task per element owns the debounce
window, so sequential awaited publishes coalesce and the caller never stalls;
subscriber queues are bounded with drop-oldest; a raising render() is contained
in both publish delivery and snapshot.
"""

from __future__ import annotations

import asyncio

import pytest

from loom.ui.bus import EventBus

pytestmark = pytest.mark.unit


@pytest.fixture
def anyio_backend():
    return "asyncio"


class GatedSleep:
    """Injected debounce seam: records each requested delay and parks until
    released, so the test controls the trailing edge — no real-clock wait."""

    def __init__(self) -> None:
        self.calls: list[float] = []
        self.release = asyncio.Event()

    async def __call__(self, delay: float) -> None:
        self.calls.append(delay)
        await self.release.wait()


async def _settled(bus: EventBus) -> None:
    """Yield until every in-flight debounce task has flushed (hermetic drain)."""
    while bus._pending:
        await asyncio.sleep(0)


@pytest.mark.anyio
async def test_sequential_awaited_publishes_coalesce_to_single_delivery():
    """T-BUS-1 (§2.1 publish + §4.3, red-review F-BUS-1): the DOCUMENTED caller
    shape — sequential `await bus.publish(...)` from a poll tick — coalesces to
    exactly ONE render/delivery, and publish never blocks on the debounce (the
    gate is still closed when all five calls have returned)."""
    sleep = GatedSleep()
    bus = EventBus(debounce_ms=100, sleep=sleep)
    renders = {"n": 0}

    def render() -> str:
        renders["n"] += 1
        return "<div>latest</div>"

    bus.register_view("run-1", render)
    _sub, queue = bus.subscribe()

    for _ in range(5):
        await bus.publish("run-1")  # returns immediately — gate never released yet
    await asyncio.sleep(0)  # let the stored task enter its debounce window
    assert sleep.calls == [0.1]  # ONE window opened for five publishes
    sleep.release.set()
    await _settled(bus)

    assert renders["n"] == 1
    assert queue.qsize() == 1
    assert queue.get_nowait() == ("run-1", "<div>latest</div>")


@pytest.mark.anyio
async def test_trailing_edge_delivers_the_latest_render():
    """T-BUS-2 (§2.1 trailing-edge): the coalesced delivery reflects the state
    at the trailing edge of the window, not the first publish's."""
    state = {"html": "<div>v1</div>"}
    sleep = GatedSleep()
    bus = EventBus(debounce_ms=100, sleep=sleep)
    bus.register_view("run-1", lambda: state["html"])
    _sub, queue = bus.subscribe()

    for _ in range(3):
        await bus.publish("run-1")
    state["html"] = "<div>v2</div>"  # state advances within the open window
    sleep.release.set()
    await _settled(bus)

    assert queue.qsize() == 1
    assert queue.get_nowait() == ("run-1", "<div>v2</div>")


@pytest.mark.anyio
async def test_each_connection_gets_its_own_queue():
    """T-BUS-3 (§2.1 subscribe): every subscribed connection receives the event
    on its OWN queue — draining one does not consume or block the other."""
    sleep = GatedSleep()
    sleep.release.set()  # single publish: let the debounce fire immediately
    bus = EventBus(sleep=sleep)
    bus.register_view("needs-me", lambda: "<ul>needs-me</ul>")
    _a, qa = bus.subscribe()
    _b, qb = bus.subscribe()

    await bus.publish("needs-me")
    await _settled(bus)

    assert qa.qsize() == 1
    assert qb.qsize() == 1
    assert qa.get_nowait() == ("needs-me", "<ul>needs-me</ul>")
    assert qa.qsize() == 0  # draining A left B intact
    assert qb.get_nowait() == ("needs-me", "<ul>needs-me</ul>")


@pytest.mark.anyio
async def test_snapshot_returns_latest_html_per_element_as_reconnect_payload():
    """T-BUS-4 (§2.1 snapshot / §4.1 reconnect): snapshot() renders every
    registered view now — the full current state pushed before any delta."""
    sleep = GatedSleep()
    sleep.release.set()
    bus = EventBus(sleep=sleep)
    state = {"run": "<div>a</div>"}
    bus.register_view("run-1", lambda: state["run"])
    bus.register_view("needs-me", lambda: "<ul/>")

    state["run"] = "<div>b</div>"  # latest render wins
    await bus.publish("run-1")
    await _settled(bus)

    assert bus.snapshot() == [("run-1", "<div>b</div>"), ("needs-me", "<ul/>")]


@pytest.mark.anyio
async def test_publish_unregistered_element_is_noop():
    """T-BUS-5 (§2.1 publish): an unregistered element id is a no-op — never
    raises, nothing delivered, the debounce is never entered."""
    sleep = GatedSleep()
    bus = EventBus(sleep=sleep)
    _sub, queue = bus.subscribe()

    await bus.publish("ghost")  # not registered

    assert queue.qsize() == 0
    assert sleep.calls == []  # short-circuits before the debounce
    assert bus._pending == {}


@pytest.mark.anyio
async def test_unsubscribe_removes_queue_and_is_idempotent():
    """T-BUS-6 (§2.1 unsubscribe): after unsubscribe the queue no longer
    receives fan-out; a second unsubscribe is a no-op."""
    sleep = GatedSleep()
    sleep.release.set()
    bus = EventBus(sleep=sleep)
    bus.register_view("run-1", lambda: "<div/>")
    sub_id, queue = bus.subscribe()

    bus.unsubscribe(sub_id)
    bus.unsubscribe(sub_id)  # idempotent — no KeyError
    await bus.publish("run-1")
    await _settled(bus)

    assert queue.qsize() == 0


@pytest.mark.anyio
async def test_bounded_queue_drops_oldest_for_newest():
    """T-BUS-7 (red-review F-BUS-2): a stalled consumer's queue is bounded —
    overflow drops the OLDEST payload so the newest full render survives and
    memory cannot grow unbounded."""
    sleep = GatedSleep()
    sleep.release.set()
    bus = EventBus(max_queue=2, sleep=sleep)
    state = {"html": "<div>1</div>"}
    bus.register_view("run-1", lambda: state["html"])
    _sub, queue = bus.subscribe()

    for i in (1, 2, 3):
        state["html"] = f"<div>{i}</div>"
        await bus.publish("run-1")
        await _settled(bus)  # three separate windows → three deliveries offered

    assert queue.qsize() == 2  # bounded
    assert queue.get_nowait() == ("run-1", "<div>2</div>")  # oldest (1) dropped
    assert queue.get_nowait() == ("run-1", "<div>3</div>")


@pytest.mark.anyio
async def test_raising_render_is_contained_and_element_recovers():
    """T-BUS-8 (red-review F-BUS-4): a raising render() neither propagates to
    the publisher nor wedges the element — the region is skipped and the NEXT
    publish delivers once the renderer heals."""
    sleep = GatedSleep()
    sleep.release.set()
    bus = EventBus(sleep=sleep)
    state = {"boom": True}

    def render() -> str:
        if state["boom"]:
            raise RuntimeError("bad renderer")
        return "<div>healed</div>"

    bus.register_view("run-1", render)
    bus.register_view("ok", lambda: "<p>ok</p>")
    _sub, queue = bus.subscribe()

    await bus.publish("run-1")  # must not raise
    await _settled(bus)
    assert queue.qsize() == 0  # failing region skipped, loop alive

    assert bus.snapshot() == [("ok", "<p>ok</p>")]  # bad region skipped, rest kept

    state["boom"] = False
    await bus.publish("run-1")
    await _settled(bus)
    assert queue.get_nowait() == ("run-1", "<div>healed</div>")  # not wedged
