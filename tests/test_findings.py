"""FindingRecord ledger + judgment-free capture at the loom failure-evidence seams.

SIMULATION E13/E14 (failure disposition capture) / B60 failure-evidence: the three
seams that record failure evidence — run terminal failure and gate refusal via
EventLedger.record_failure, park refusal via EventLedger.append — each append exactly
one typed FindingRecord row, with a taxonomy-derived class_slug and run_id in pr_or_run.
"""
from __future__ import annotations

import pytest

from loom.core.events import EventLedger
from loom.findings import (
    FindingRecord,
    FindingsLedger,
    RecurrenceResult,
    class_slug_for,
    recurrence_tick,
)


def _ledger(tmp_path):
    return FindingsLedger(tmp_path / "findings.jsonl", now=lambda: 123.0)


@pytest.mark.unit
def test_class_slug_for_is_mechanical():
    assert class_slug_for("work") == "work"
    assert class_slug_for("environment", "git-error:credential-or-leftover") == \
        "environment:git-error:credential-or-leftover"


@pytest.mark.unit
def test_terminal_failure_appends_one_row(tmp_path):
    findings = _ledger(tmp_path)
    ev = EventLedger(tmp_path / "events.jsonl", findings=findings)
    ev.record_failure(failure_class="work", run_id="loom-r1",
                      detail={"error": "boom"},
                      classifying_rule="isinstance:import-smoke")
    rows = findings.read()
    assert len(rows) == 1
    r = rows[0]
    assert r.pr_or_run == "loom-r1"
    assert r.class_slug == "work:isinstance:import-smoke"
    assert r.severity == "work"
    assert r.source == "loom" and r.repo == "loom"
    assert r.claim == "boom"


@pytest.mark.unit
def test_gate_refusal_appends_one_row(tmp_path):
    findings = _ledger(tmp_path)
    ev = EventLedger(tmp_path / "events.jsonl", findings=findings)
    ev.record_failure(failure_class="work", run_id="loom-r2", plan_slug="slug-x",
                      detail={"error": "gate2 boundary"})
    rows = findings.read()
    assert len(rows) == 1
    assert rows[0].class_slug == "work"
    assert rows[0].file == "slug-x"
    assert rows[0].claim == "gate2 boundary"


@pytest.mark.unit
def test_non_work_terminal_still_captured(tmp_path):
    findings = _ledger(tmp_path)
    ev = EventLedger(tmp_path / "events.jsonl", findings=findings)
    out = ev.record_failure(failure_class="environment", run_id="loom-r3",
                            classifying_rule="git-error:credential-or-leftover")
    assert out is None
    rows = findings.read()
    assert len(rows) == 1
    assert rows[0].class_slug == "environment:git-error:credential-or-leftover"
    assert rows[0].severity == "environment"


@pytest.mark.unit
def test_park_refusal_appends_one_row(tmp_path):
    findings = _ledger(tmp_path)
    ev = EventLedger(tmp_path / "events.jsonl", findings=findings)
    ev.append(kind="park_refused", run_id="loom-r4", plan_slug="slug-y",
              detail={"verdict": "contradicted", "blocked_reason": "claim contradicted"})
    rows = findings.read()
    assert len(rows) == 1
    assert rows[0].pr_or_run == "loom-r4"
    assert rows[0].class_slug == "park:contradicted"
    assert rows[0].claim == "claim contradicted"
    assert rows[0].severity == "park"


@pytest.mark.unit
def test_non_failure_append_captures_nothing(tmp_path):
    findings = _ledger(tmp_path)
    ev = EventLedger(tmp_path / "events.jsonl", findings=findings)
    ev.append(kind="status_change", run_id="loom-r5", detail={})
    assert findings.read() == []


@pytest.mark.unit
def test_default_findings_is_sibling_of_events(tmp_path):
    ev = EventLedger(tmp_path / "events.jsonl")
    ev.record_failure(failure_class="work", run_id="loom-r6", detail={"error": "x"})
    assert (tmp_path / "findings.jsonl").exists()


@pytest.mark.unit
def test_missing_ledger_path_is_created(tmp_path):
    ledger = FindingsLedger(tmp_path / "deep" / "state" / "findings.jsonl",
                            now=lambda: 1.0)
    row = ledger.append(source="loom", repo="loom", pr_or_run="r", class_slug="work",
                        file="", claim="c", severity="work")
    assert isinstance(row, FindingRecord)
    assert (tmp_path / "deep" / "state" / "findings.jsonl").exists()
    assert ledger.read()[0].pr_or_run == "r"


def _seed(fl, pr_or_run, class_slug="work:x"):
    fl.append(source="loom", repo="loom", pr_or_run=pr_or_run, class_slug=class_slug,
              file="", claim="c", severity="work")


def _persisting_emit(fl, collected):
    def emit(rec):
        collected.append(rec)
        fl.append(source=rec.source, repo=rec.repo, pr_or_run=rec.pr_or_run,
                  class_slug=rec.class_slug, file=rec.file, claim=rec.claim,
                  severity=rec.severity)
    return emit


@pytest.mark.unit
def test_recurrence_single_pr_no_proposal(tmp_path):
    """B60: N=1 distinct pr_or_run -> no proposal."""
    fl = _ledger(tmp_path)
    _seed(fl, "loom-r1"); _seed(fl, "loom-r1")
    collected = []
    res = recurrence_tick(tmp_path / "findings.jsonl", now=lambda: 9.0,
                          emit=_persisting_emit(fl, collected))
    assert isinstance(res, RecurrenceResult)
    assert res.proposals == [] and collected == []


@pytest.mark.unit
def test_recurrence_two_prs_one_proposal(tmp_path):
    """B60: N>=2 distinct pr_or_run -> exactly one proposal for the class."""
    fl = _ledger(tmp_path)
    _seed(fl, "loom-r1"); _seed(fl, "loom-r2")
    collected = []
    res = recurrence_tick(tmp_path / "findings.jsonl", now=lambda: 9.0,
                          emit=_persisting_emit(fl, collected))
    assert len(res.proposals) == 1
    assert res.proposals[0].class_slug == "triage-proposal:work:x"
    assert len(collected) == 1


@pytest.mark.unit
def test_recurrence_dedup_second_tick(tmp_path):
    """B60: second tick after a proposal -> no duplicate (dedup)."""
    fl = _ledger(tmp_path)
    _seed(fl, "loom-r1"); _seed(fl, "loom-r2")
    collected = []
    emit = _persisting_emit(fl, collected)
    first = recurrence_tick(tmp_path / "findings.jsonl", now=lambda: 9.0, emit=emit)
    second = recurrence_tick(tmp_path / "findings.jsonl", now=lambda: 9.0, emit=emit)
    assert len(first.proposals) == 1
    assert second.proposals == []


@pytest.mark.unit
def test_recurrence_skips_malformed_rows(tmp_path):
    """B60: malformed row skipped+counted, valid rows still processed."""
    fl = _ledger(tmp_path)
    _seed(fl, "loom-r1"); _seed(fl, "loom-r2")
    (tmp_path / "findings.jsonl").open("a", encoding="utf-8").write(
        "{ not valid json\n")
    collected = []
    res = recurrence_tick(tmp_path / "findings.jsonl", now=lambda: 9.0,
                          emit=_persisting_emit(fl, collected))
    assert res.skipped_malformed == 1
    assert len(res.proposals) == 1


@pytest.mark.unit
def test_recurrence_empty_ledger_no_crash(tmp_path):
    """B60: empty/absent ledger -> no proposals, no crash."""
    res = recurrence_tick(tmp_path / "nope.jsonl", now=lambda: 9.0,
                          emit=lambda rec: None)
    assert res.proposals == [] and res.skipped_malformed == 0
