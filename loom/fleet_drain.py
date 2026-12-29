"""loom.fleet_drain — dark, default-off fleet drain→restart→resume executor.

Ported from the predecessor's DRAIN_RESTART_EXECUTOR: a substrate restart-to-latest must
never run under live lanes. ONE episode quiesces admissions across EVERY
project/lane/user (a single fleet-wide runner hold freezes ALL admission —
loom/runner/runner.py `_admit` short-circuits on any held class), waits for run slots
to reach quiescence, triggers loom's real restart-to-latest, verifies the new HEAD,
then re-opens admissions fleet-wide — emitting one typed event per phase and exactly
ONE operator notice per episode.

Ships DARK behind the default-off DRAIN_RESTART_EXECUTOR knob and is NOT wired into
any live scheduler tick (plan out_of_scope); the future operator-triggered wiring
plan supplies the live admission/restart/verify/notify seams. Every wait goes through
the canonical injectable sleep=/monotonic= seam.

A classified phase failure HOLDS the episode OPEN — admissions stay drained, never
re-opened — and routes a single escalation to the operator channel, never to a model
agent (resume and escalation control belong to the operator).
"""
from __future__ import annotations

import os
import time
from collections.abc import Callable
from typing import TYPE_CHECKING

from loom.core.events import (
    event_fleet_drain_armed,
    event_fleet_phase_failure_held,
    event_fleet_quiesced,
    event_fleet_restart_triggered,
    event_fleet_resumed,
    event_fleet_verified,
)

if TYPE_CHECKING:
    from loom.core.events import EventLedger

# Injectable-wait defaults (seconds); every caller may override per episode.
QUIESCE_TIMEOUT_SEC = 300.0   # bound the wait for live run slots to drain to zero
QUIESCE_INTERVAL_SEC = 2.0    # poll cadence while waiting for quiescence
VERIFY_TIMEOUT_SEC = 60.0     # bound the wait for the restarted substrate to verify
VERIFY_INTERVAL_SEC = 1.0     # poll cadence during the verify wait

# Synthetic run_id for the fleet-level (non-run) ledger events.
FLEET_DRAIN_RUN_ID = "loom-fleet-drain"

# Verdict tokens — exact string equality (determinism doctrine).
DISABLED = "disabled"
RESUMED = "resumed"                 # success: verified + admissions re-opened
QUIESCE_TIMEOUT = "quiesce-timeout"
RESTART_FAILED = "restart-failed"
VERIFY_TIMEOUT = "verify-timeout"

# Per-phase failure classification (DESIGN §15 failure classes).
_PHASE_FAILURE_CLASS = {
    "quiesce": "resource",       # runs would not drain — a resource pause
    "restart": "environment",    # substrate restart mechanism failed
    "verify": "environment",     # restarted substrate never came back healthy
}


def _drain_restart_enabled() -> bool:
    """DRAIN_RESTART_EXECUTOR env gate — default OFF. Read directly off os.environ
    exactly like liveness._self_deploy_enabled (config-light infra tooling); enabled
    ONLY for an explicit truthy token so the executor ships dark."""
    return os.environ.get("DRAIN_RESTART_EXECUTOR", "").strip().lower() in {
        "1", "true", "yes", "on"}


def drain_restart_episode(
    *,
    hold: Callable[[], None],
    release: Callable[[], None],
    running_count: Callable[[], int],
    restart: Callable[[], bool],
    verify: Callable[[], bool],
    notify: Callable[[str], None],
    ledger: EventLedger,
    enabled: bool | None = None,
    sleep: Callable[[float], None] | None = None,
    monotonic: Callable[[], float] | None = None,
    quiesce_timeout_sec: float = QUIESCE_TIMEOUT_SEC,
    quiesce_interval_sec: float = QUIESCE_INTERVAL_SEC,
    verify_timeout_sec: float = VERIFY_TIMEOUT_SEC,
    verify_interval_sec: float = VERIFY_INTERVAL_SEC,
) -> str:
    """Run ONE fleet drain→restart→resume episode. Returns a verdict token.

    Inert when the knob is off: no `hold`, no `restart`, no `notify`, no event —
    returns DISABLED (regression-lock). When armed the phase sequence is:
      arm (hold + fleet_drain_armed) -> quiesce (poll running_count->0) ->
      restart (fleet_restart_triggered) -> verify (poll) -> resume (release +
      fleet_resumed). Each phase emits its typed event; the terminal step calls
      `notify` EXACTLY ONCE (success OR held-failure, never per-lane).

    A classified phase failure emits fleet_phase_failure_held, calls `notify` once,
    and does NOT call `release` — admissions stay drained (episode OPEN).
    """
    if enabled is None:
        enabled = _drain_restart_enabled()
    if not enabled:
        return DISABLED
    sleep = sleep or time.sleep
    monotonic = monotonic or time.monotonic

    def _held(phase: str, reason: str) -> None:
        ledger.append(
            kind=event_fleet_phase_failure_held, run_id=FLEET_DRAIN_RUN_ID,
            detail={"phase": phase, "failure_class": _PHASE_FAILURE_CLASS[phase],
                    "reason": reason})
        notify(f"fleet-drain HELD at {phase} ({_PHASE_FAILURE_CLASS[phase]}): {reason}")

    # Phase 1 — arm: freeze admissions fleet-wide.
    ledger.append(kind=event_fleet_drain_armed, run_id=FLEET_DRAIN_RUN_ID, detail={})
    hold()

    # Phase 2 — quiesce: wait for live run slots to drain to zero.
    deadline = monotonic() + quiesce_timeout_sec
    while True:
        if running_count() <= 0:
            break
        if monotonic() >= deadline:
            _held("quiesce", f"run slots still busy after {int(quiesce_timeout_sec)}s")
            return QUIESCE_TIMEOUT
        sleep(quiesce_interval_sec)
    ledger.append(kind=event_fleet_quiesced, run_id=FLEET_DRAIN_RUN_ID, detail={})

    # Phase 3 — restart to latest (loom's real restart mechanism, injected).
    if not restart():
        _held("restart", "restart-to-latest returned failure")
        return RESTART_FAILED
    ledger.append(kind=event_fleet_restart_triggered, run_id=FLEET_DRAIN_RUN_ID, detail={})

    # Phase 4 — verify the new HEAD is healthy.
    deadline = monotonic() + verify_timeout_sec
    while True:
        if verify():
            break
        if monotonic() >= deadline:
            _held("verify", f"substrate did not verify within {int(verify_timeout_sec)}s")
            return VERIFY_TIMEOUT
        sleep(verify_interval_sec)
    ledger.append(kind=event_fleet_verified, run_id=FLEET_DRAIN_RUN_ID, detail={})

    # Phase 5 — resume: re-open admissions fleet-wide (ONLY after verification).
    release()
    ledger.append(kind=event_fleet_resumed, run_id=FLEET_DRAIN_RUN_ID, detail={})
    notify("fleet-drain episode complete: restarted, verified, admissions re-opened")
    return RESUMED
