"""B59 probe ledger — durable typed rerun-attempt evidence.

SIMULATION R1 (server restart mid-run / durable resume): the ledger lets the loop
and operator reconstruct every rerun attempt across restarts from the state file.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from loom.probe_ledger import ProbeAttempt, ProbeLedger

pytestmark = pytest.mark.unit


def _ledger(tmp_path, ts=1000.0):
    return ProbeLedger(tmp_path / "state" / "probe-ledger.jsonl", now=lambda: ts)


def test_append_read_roundtrips_through_state_file(tmp_path):
    led = _ledger(tmp_path, ts=1234.0)
    led.append(attempt=1, sha="abc", outcome="success", evidence_ref="ev/1")
    led.append(attempt=2, sha="def", outcome="failure", evidence_ref="ev/2",
               stage="execute", failure_class="work")
    rows = _ledger(tmp_path).read()
    assert [r.attempt for r in rows] == [1, 2]
    assert rows[0].sha == "abc" and rows[0].ts == 1234.0
    assert rows[1].outcome == "failure" and rows[1].failure_class == "work"


def test_empty_ledger_reads_nothing(tmp_path):
    assert _ledger(tmp_path).read() == []
    assert _ledger(tmp_path).last_failed_sha() is None


def test_malformed_row_rejected_loudly(tmp_path):
    led = _ledger(tmp_path)
    led.append(attempt=1, sha="abc", outcome="success", evidence_ref="ev/1")
    led._path.open("a", encoding="utf-8").write('{"attempt": "NOT-AN-INT"}\n')
    with pytest.raises(ValidationError):
        led.read()


def test_failure_row_requires_stage_and_class(tmp_path):
    with pytest.raises(ValidationError):
        ProbeAttempt(attempt=1, sha="a", outcome="failure", evidence_ref="e", ts=0.0)


def test_unknown_failure_class_rejected(tmp_path):
    with pytest.raises(ValidationError):
        ProbeAttempt(attempt=1, sha="a", outcome="failure", evidence_ref="e", ts=0.0,
                     stage="execute", failure_class="bogus")


def test_success_row_must_not_carry_failure_fields(tmp_path):
    with pytest.raises(ValidationError):
        ProbeAttempt(attempt=1, sha="a", outcome="success", evidence_ref="e", ts=0.0,
                     stage="execute")


def test_last_failed_sha_returns_most_recent_failure(tmp_path):
    led = _ledger(tmp_path)
    led.append(attempt=1, sha="s1", outcome="failure", evidence_ref="e1",
               stage="execute", failure_class="work")
    led.append(attempt=2, sha="s2", outcome="failure", evidence_ref="e2",
               stage="ship", failure_class="environment")
    led.append(attempt=3, sha="s3", outcome="success", evidence_ref="e3")
    assert led.last_failed_sha() == "s2"
