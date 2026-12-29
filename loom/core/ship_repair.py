"""ship-red-same-branch-repair: bounded
same-branch repair of a red CI check at ship. A pure loop over injected seams:
wait (deps.wait_ci_green), repair (implementer + prepush gate, wired in graph),
push (same branch, already-open PR) and emit (ledger). It never calls a PR API
and never sleeps: the only poll is wait_ci_green's own sleep=/monotonic= seams."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from loom.core import ship
from loom.core.events import (
    event_ship_red_repair_exhausted,
    event_ship_red_repair_pushed,
    event_ship_red_repair_round,
)

# Typed exhaustion reasons (exact-equality tokens).
EXHAUSTED_ROUNDS = "rounds_spent"
REFUSED_NO_CHANGE = "repair_no_change"
REFUSED_PREPUSH = "prepush_gate_red"
REFUSED_NEAR_MISS_DEP = "near_miss_dependency"
REFUSED_TOO_YOUNG_DEP = "too_young_dependency"

Repair = Callable[[ship.CIBlocked], tuple[str | None, str, str]]


def wait_green_with_repair(sha: str, *, wait: Callable[[str], None], repair: Repair,
                           push: Callable[[], None],
                           emit: Callable[[str, dict[str, Any]], None],
                           max_rounds: int) -> str:
    """Wait for ``sha`` to go green; on a red check (ship.CIBlocked ONLY) spend at
    most ``max_rounds`` repair rounds, pushing each accepted repaired head to the
    same branch and waiting again. Returns the sha that went green. A refused
    repair (``repair`` returned a None sha) is never pushed and ends the loop;
    exhaustion or refusal emits one typed exhausted event and re-raises the LAST
    CIBlocked, so the caller's work disposition carries the final round's
    evidence. Every other exception propagates untouched."""
    rounds = 0
    while True:
        try:
            wait(sha)
            return sha
        except ship.CIBlocked as blocked:
            if rounds >= max_rounds:
                emit(event_ship_red_repair_exhausted,
                     {"reason": EXHAUSTED_ROUNDS, "rounds": rounds, "sha": sha,
                      "error": str(blocked), "job_id": blocked.job_id, "output": ""})
                raise
            rounds += 1
            emit(event_ship_red_repair_round,
                 {"round": rounds, "sha": sha, "error": str(blocked),
                  "job_id": blocked.job_id})
            new_sha, reason, output = repair(blocked)
            if new_sha is None:
                emit(event_ship_red_repair_exhausted,
                     {"reason": reason, "rounds": rounds, "sha": sha,
                      "error": str(blocked), "job_id": blocked.job_id,
                      "output": output})
                raise
            push()
            emit(event_ship_red_repair_pushed, {"round": rounds, "sha": new_sha})
            sha = new_sha
