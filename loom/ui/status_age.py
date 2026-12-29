"""loom.ui.status_age -- the ONE status-age formatter for task-map (DAG) and programs-page
nodes. Pure: the caller passes ``now`` (epoch seconds from its injectable clock seam); no
wall-clock read here. ``saved_ts`` is the epoch-float ``program_nodes.updated_ts`` written by
``upsert_program_node(now=time.time)`` -- timezone-free, so no UTC offset can skew the age.
"""

from __future__ import annotations

STATUS_AGE_UNKNOWN = "age unknown"
STATUS_AGE_JUST_NOW = "just now"


def format_status_age(saved_ts: float | None, now: float) -> str:
    """Falsy ts (None / legacy 0.0 / edge-only node) -> STATUS_AGE_UNKNOWN; under 60s (or a
    future ts) -> STATUS_AGE_JUST_NOW; else the largest whole unit: 'Nm ago' / 'Nh ago' /
    'Nd ago' (integer floor division, no rounding)."""
    if not saved_ts:
        return STATUS_AGE_UNKNOWN
    seconds = max(0, int(now - saved_ts))
    if seconds < 60:
        return STATUS_AGE_JUST_NOW
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes}m ago"
    hours = minutes // 60
    if hours < 24:
        return f"{hours}h ago"
    return f"{hours // 24}d ago"
