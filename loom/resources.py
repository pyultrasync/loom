"""Substrate-pause detection primitive: a CLI session-limit as a typed resource state.

Ported in semantics from the predecessor's resources.py — both repos run the identical Claude
Code CLI substrate and must recognize the identical marker text (docs/SIMULATION.md E13).
This is the pure detection/parse core ONLY: the typed error, the pinned session-limit
marker classifier, and the injectable-clock reset-time parser. No hold registry, no
wiring — a sibling plan imports these into the run_agent/runner seam.
"""
from __future__ import annotations

import re
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


class ResourceUnavailableError(Exception):
    """A named resource (e.g. the CLI substrate) is temporarily unavailable — a resource
    state, not a work failure. resume_after_ts is epoch seconds the resource is expected
    back, or None when unknown (the orchestrator probes instead of trusting a time)."""

    def __init__(self, resource: str, resume_after_ts: float | None = None) -> None:
        super().__init__(f"resource unavailable: {resource}")
        self.resource = resource
        self.resume_after_ts = resume_after_ts


# Pinned substrate session-limit marker(s), matched case-insensitively as EXACT substrings
# (never regex/fuzzy — the limit DECISION is text-shape-sensitive). Expanding this tuple
# requires a new captured sample per the text-shapes-captured rule.
_SUBSTRATE_LIMIT_MARKERS = (
    "you've hit your session limit",
    "you've hit your weekly limit",
)


def substrate_limit_marker(text: str | None) -> str | None:
    """The pinned substrate-limit marker `text` contains (case-insensitive exact
    substring, first in pin order), or None. None / empty / any non-marker text
    (e.g. "rate limit") -> None. Never raises."""
    if not text:
        return None
    low = text.lower()
    for m in _SUBSTRATE_LIMIT_MARKERS:
        if m in low:
            return m
    return None


def is_substrate_limit(text: str | None) -> bool:
    """True iff `text` contains a pinned substrate-limit marker (case-insensitive).
    None / empty / any non-marker text (e.g. "rate limit") -> False. Never raises."""
    return substrate_limit_marker(text) is not None


# Broad limit/quota/usage SHAPE tokens, matched case-insensitively as EXACT substrings.
# Text matching this shape but NO pinned _SUBSTRATE_LIMIT_MARKER is an UNCLASSIFIED
# substrate limit: a novel/unpinned limit shape that must PAUSE (resource), never be
# blamed on the work (closes the gap that held loom's weekly-limit shape as work
# until #385). Ordered — the first token present is returned.
_UNCLASSIFIED_SUBSTRATE_SHAPE = ("limit", "quota", "usage")


def unclassified_substrate_shape(text: str | None) -> str | None:
    """The limit/quota/usage shape token `text` contains (case-insensitive, first in
    order) WHEN it does not already match a pinned substrate marker, else None.
    A pinned-marker hit returns None (the pinned path owns it). None / empty / any
    non-shape text -> None. Never raises."""
    if not text:
        return None
    if substrate_limit_marker(text) is not None:
        return None
    low = text.lower()
    for s in _UNCLASSIFIED_SUBSTRATE_SHAPE:
        if s in low:
            return s
    return None


# Best-effort: "<h>[:mm]<am|pm> (<IANA/Zone>)", e.g. "resets at 3pm (America/New_York)".
_RESET_RE = re.compile(r"\b(\d{1,2})(?::(\d{2}))?\s*([ap]m)\b.*?\(([^)]+)\)", re.IGNORECASE | re.DOTALL)


def parse_reset_ts(text: str, *, now: float | None = None) -> float | None:
    """Parse a substrate reset time from limit text -> epoch seconds (NEXT occurrence of the
    named wall time in the named zone). If that wall time is <= now it rolls to tomorrow.
    Unparseable text OR an unknown/invalid zone -> None (never raises); the caller then
    falls back to a probe rather than trusting a bad time."""
    now = time.time() if now is None else now
    m = _RESET_RE.search(text or "")
    if not m:
        return None
    hour = int(m.group(1))
    minute = int(m.group(2) or 0)
    ampm = m.group(3).lower()
    zone = m.group(4).strip()
    if hour < 1 or hour > 12 or minute > 59:
        return None
    if ampm == "pm" and hour != 12:
        hour += 12
    elif ampm == "am" and hour == 12:
        hour = 0
    try:
        tz = ZoneInfo(zone)
    except (ZoneInfoNotFoundError, ValueError, KeyError):
        return None
    target = datetime.fromtimestamp(now, tz).replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target.timestamp() <= now:
        target = target + timedelta(days=1)
    return target.timestamp()
