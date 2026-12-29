"""Hermetic unit tests for loom.resources (b48 substrate-pause detection port).

SIMULATION E13: CLI substrate session/usage limit — detection + resume-at parse core.
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from loom.resources import ResourceUnavailableError, is_substrate_limit, parse_reset_ts

pytestmark = pytest.mark.unit

_ET = ZoneInfo("America/New_York")
_NOW_MORNING = datetime(2026, 1, 15, 9, 0, 0, tzinfo=_ET).timestamp()
_NOW_AFTERNOON = datetime(2026, 1, 15, 16, 0, 0, tzinfo=_ET).timestamp()
_SAMPLES = json.loads((Path(__file__).parent / "fixtures" / "resource_limit_samples.json").read_text())


def test_error_carries_resource_and_resume_after():
    err = ResourceUnavailableError("substrate", resume_after_ts=123.0)
    assert err.resource == "substrate"
    assert err.resume_after_ts == 123.0
    assert str(err) == "resource unavailable: substrate"


def test_error_resume_after_defaults_none():
    assert ResourceUnavailableError("substrate").resume_after_ts is None


def test_is_substrate_limit_true_exact_case():
    assert is_substrate_limit("You've hit your session limit") is True


def test_is_substrate_limit_true_upper_case():
    assert is_substrate_limit("YOU'VE HIT YOUR SESSION LIMIT — please wait") is True


def test_is_substrate_limit_none():
    assert is_substrate_limit(None) is False


def test_is_substrate_limit_empty():
    assert is_substrate_limit("") is False


def test_is_substrate_limit_rate_limit():
    assert is_substrate_limit("rate limit") is False


def test_every_captured_sample_detected():
    for sample in _SAMPLES["captured"]:
        assert is_substrate_limit(sample) is True


def test_every_captured_sample_parses_to_future_ts():
    for sample in _SAMPLES["captured"]:
        ts = parse_reset_ts(sample, now=_NOW_MORNING)
        assert ts is not None and ts > _NOW_MORNING


def test_no_non_matching_sample_detected():
    for sample in _SAMPLES["non_matching"]:
        assert is_substrate_limit(sample) is False


def test_parse_reset_ts_same_day():
    expected = datetime(2026, 1, 15, 15, 0, 0, tzinfo=_ET).timestamp()
    result = parse_reset_ts("resets at 3pm (America/New_York)", now=_NOW_MORNING)
    assert result is not None and abs(result - expected) < 1


def test_parse_reset_ts_rollover():
    expected = datetime(2026, 1, 16, 15, 0, 0, tzinfo=_ET).timestamp()
    result = parse_reset_ts("resets at 3pm (America/New_York)", now=_NOW_AFTERNOON)
    assert result is not None and result > _NOW_AFTERNOON and abs(result - expected) < 1


def test_parse_reset_ts_unparseable_text():
    assert parse_reset_ts("sorry", now=_NOW_MORNING) is None


def test_parse_reset_ts_unknown_zone():
    assert parse_reset_ts("3pm (Mars/Phobos)", now=_NOW_MORNING) is None


def test_parse_reset_ts_empty_text():
    assert parse_reset_ts("", now=_NOW_MORNING) is None


_TORONTO = ZoneInfo("America/Toronto")
_WEEKLY_SAMPLE = "You've hit your weekly limit · resets 3pm (America/Toronto)"
_NOW_TORONTO_MORNING = datetime(2026, 1, 15, 9, 0, 0, tzinfo=_TORONTO).timestamp()


def test_weekly_limit_marker_detected_case_insensitive():
    assert is_substrate_limit(_WEEKLY_SAMPLE) is True
    assert is_substrate_limit(_WEEKLY_SAMPLE.upper()) is True


def test_weekly_limit_sample_parses_expected_reset():
    expected = datetime(2026, 1, 15, 15, 0, 0, tzinfo=_TORONTO).timestamp()
    result = parse_reset_ts(_WEEKLY_SAMPLE, now=_NOW_TORONTO_MORNING)
    assert result is not None and abs(result - expected) < 1


def test_weekly_limit_marker_without_reset_clause_returns_none():
    assert is_substrate_limit("You've hit your weekly limit") is True
    assert parse_reset_ts("You've hit your weekly limit", now=_NOW_MORNING) is None
