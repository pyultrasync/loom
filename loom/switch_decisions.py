"""Dormant-switch decision surfacing (DORMANT_SWITCH_DECISIONS, dark, default-off).

Consumes ``switch_registry.classify_switch_fires`` output as-is (no re-derivation of the
soak math) and surfaces every dormant switch, plus every switch that is on but has never
fired, ONCE each as a typed ``switch_decision_surfaced`` event offering keep /
fold_into_mode / remove. The surfaced set persists in a small JSON record so a switch is
surfaced at most once ever. This module never acts on a decision; every degenerate path
(inapplicable report, unhealthy ledger, corrupt record, failed write) emits a typed event
carrying its reason (B48 no-silent-seams).
"""

from __future__ import annotations

import contextlib
import json
import os
from collections.abc import Mapping
from pathlib import Path

from loom.bool_settings import BOOL_SETTINGS_REPORT_RUN_ID
from loom.core.events import (
    EventLedger,
    event_switch_decision_state_write_failed,
    event_switch_decision_surfaced,
    event_switch_decisions_inapplicable,
    event_switch_decisions_not_surfaced,
    event_switch_decisions_skipped,
)
from loom.switch_registry import (
    CLASS_DORMANT,
    CLASS_NO_RECORDING_POINT,
    CLASS_WITHIN_SOAK,
    LEDGER_READ,
    OUTCOME_INAPPLICABLE,
    SwitchFireReport,
    SwitchFireRow,
)

STATE_FILE = "surfaced_switch_decisions.json"
DECISION_OPTIONS = ("keep", "fold_into_mode", "remove")

REASON_DORMANT = "dormant"
REASON_ON_NEVER_FIRED = "on_never_fired"

NOT_SURFACED_NO_RECORDING_POINT = "no_recording_point"
NOT_SURFACED_ALREADY = "already_surfaced"

SKIP_STATE_UNREADABLE = "state_unreadable"
SKIP_STATE_MALFORMED = "state_malformed"


def _decision_reason(row: SwitchFireRow, switch_on: Mapping[str, bool]) -> str | None:
    """Why ``row`` is a decision candidate, or None when it is a normal non-candidate."""
    if row.fire_class == CLASS_DORMANT:
        return REASON_DORMANT
    if (
        row.fire_class == CLASS_WITHIN_SOAK
        and row.fire_count == 0
        and switch_on.get(row.knob) is True
    ):
        return REASON_ON_NEVER_FIRED
    return None


def _read_state(path: Path) -> tuple[dict[str, str] | None, str | None]:
    """The surfaced record (knob -> reason); ``(None, skip_reason)`` when unusable."""
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}, None
    except (OSError, ValueError, RecursionError):
        # UnicodeDecodeError and JSONDecodeError are both ValueError.
        return None, SKIP_STATE_UNREADABLE
    if not (
        isinstance(obj, dict)
        and all(isinstance(k, str) for k in obj)
        and all(v in (REASON_DORMANT, REASON_ON_NEVER_FIRED) for v in obj.values())
    ):
        return None, SKIP_STATE_MALFORMED
    return obj, None


def _write_state(path: Path, state: dict[str, str]) -> OSError | None:
    """Atomically replace the surfaced record; return the OSError on failure."""
    tmp = path.with_name(path.name + ".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(state, sort_keys=True), encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        return exc
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink()
    return None


def surface_switch_decisions(
    ledger: EventLedger,
    state_path: Path,
    *,
    report: SwitchFireReport,
    switch_on: Mapping[str, bool],
) -> list[str]:
    """Surface each new dormant / on-never-fired switch once; return the surfaced knobs."""

    def emit(kind: str, detail: dict) -> None:
        ledger.append(kind=kind, run_id=BOOL_SETTINGS_REPORT_RUN_ID, detail=detail)

    if report.outcome == OUTCOME_INAPPLICABLE:
        emit(event_switch_decisions_inapplicable,
             {"outcome": report.outcome, "reason": report.reason})
        return []
    if report.ledger_status != LEDGER_READ:
        emit(event_switch_decisions_skipped, {
            "reason": f"ledger_{report.ledger_status}",
            "detail": report.reason,
            "path": str(state_path),
        })
        return []
    surfaced, bad = _read_state(state_path)
    if surfaced is None:
        emit(event_switch_decisions_skipped,
             {"reason": bad, "detail": "", "path": str(state_path)})
        return []

    not_surfaced: dict[str, list[str]] = {}
    pending: list[tuple[SwitchFireRow, str]] = []
    for row in report.rows:
        if row.fire_class == CLASS_NO_RECORDING_POINT:
            not_surfaced.setdefault(NOT_SURFACED_NO_RECORDING_POINT, []).append(row.knob)
            continue
        reason = _decision_reason(row, switch_on)
        if reason is None:
            continue
        if row.knob in surfaced:
            not_surfaced.setdefault(NOT_SURFACED_ALREADY, []).append(row.knob)
            continue
        pending.append((row, reason))

    if not_surfaced:
        emit(event_switch_decisions_not_surfaced,
             {"not_surfaced": {k: sorted(v) for k, v in sorted(not_surfaced.items())}})
    if not pending:
        return []

    err = _write_state(
        state_path, {**surfaced, **{row.knob: reason for row, reason in pending}})
    if err is not None:
        emit(event_switch_decision_state_write_failed, {
            "reason": f"{type(err).__name__}: {err}",
            "path": str(state_path),
            "pending": sorted(row.knob for row, _ in pending),
        })
        return []

    knobs: list[str] = []
    for row, reason in sorted(pending, key=lambda p: p[0].knob):
        emit(event_switch_decision_surfaced, {
            "switch": row.knob,
            "reason": reason,
            "fire_class": row.fire_class,
            "fire_count": row.fire_count,
            "landed_at": row.landed_at,
            "soak_days": row.soak_days,
            "options": list(DECISION_OPTIONS),
        })
        knobs.append(row.knob)
    return knobs
