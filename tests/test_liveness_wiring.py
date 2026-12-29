"""Wiring tests: loom.liveness beats into the server lifespan + reconciler loop.

SIMULATION R1 (server restart mid-run): the watchdog needs live beat signals to
judge. This slice makes the two long-running services emit them — the server's
lifespan runs a 30s beat loop and the reconciler loop stamps once per tick.
Hermetic — real files in a tmp cwd, injected async/sync sleep seams, no real waits.
"""
import asyncio
import contextlib
import threading

import pytest

from loom import liveness
from loom.server.app import _server_beat_loop, reconciler_loop

pytestmark = pytest.mark.unit


def test_server_beat_loop_writes_each_iteration_via_injected_sleep(monkeypatch, tmp_path):
	"""R1: the server beat stamps work/state/liveness/server once per iteration,
	driven by an injectable fake async sleep — no real 30s wait."""
	monkeypatch.chdir(tmp_path)

	async def _fake_sleep(_):  # instant: satisfies the wait with zero delay
		return None

	count = asyncio.run(_server_beat_loop(iterations=3, sleep=_fake_sleep))
	assert count == 3
	beat = liveness.beat_path("server")
	assert beat.exists()
	float(beat.read_text().strip())  # a real monotonic stamp, parseable


def test_server_beat_loop_stops_on_cancel_no_write_after(monkeypatch, tmp_path):
	"""R1: cancelling the lifespan beat task stops it cleanly — exactly one beat is
	written and none after cancellation (no orphaned task, no write after shutdown)."""
	monkeypatch.chdir(tmp_path)
	beats = []
	monkeypatch.setattr(liveness, "write_beat", lambda name, **kw: beats.append(name))

	async def scenario():
		started = asyncio.Event()

		async def _sleep(_):
			started.set()
			await asyncio.sleep(3600)  # park until cancelled; never actually elapses

		task = asyncio.create_task(_server_beat_loop(sleep=_sleep))
		await started.wait()
		task.cancel()
		with contextlib.suppress(asyncio.CancelledError):
			await task

	asyncio.run(scenario())
	assert beats == ["server"]  # one beat before the park, none after cancel


def test_reconciler_loop_beats_once_per_tick(monkeypatch, tmp_path):
	"""R1: the reconciler loop stamps work/state/liveness/reconciler exactly once
	after each tick, via the same beat writer (bounded, instant sleep)."""
	monkeypatch.chdir(tmp_path)
	from loom.core import reconciler as _reconciler

	events = []

	def fake_tick(engine, runner, plane, **kw):
		events.append("tick")

	monkeypatch.setattr(_reconciler, "tick", fake_tick)
	monkeypatch.setattr(liveness, "write_beat",
	                    lambda name, **kw: events.append(("beat", name)))

	start = reconciler_loop("eng", "run", "plane", interval_sec=0.0,
	                        sleep=lambda s: None, max_ticks=2)
	start()
	for t in threading.enumerate():
		if t.name == "loom-reconciler":
			t.join(timeout=5.0)

	assert events == ["tick", ("beat", "reconciler"), "tick", ("beat", "reconciler")]
