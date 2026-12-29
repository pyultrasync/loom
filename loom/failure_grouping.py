"""loom.failure_grouping — B7 recurring-failure grouper over recorded run failures.

loom records each work/terminal failure as a run_failure event whose detail is a
FailureRecord dump (loom.core.failures.FailureRecord: stage + failure_class +
classifying_rule + error_tail). This PURE core consumes those records already read
from the event ledger (EventLedger.read() dicts — the same input shape
loom.ledger_summary aggregates) and groups them by a STABLE signature so a defect
seen many times is visibly distinct from a one-off. No I/O, no DB, no config reads:
the caller injects the records.

The signature is the classifier's OWN structured verdict — (failure_class, stage,
classifying_rule) — never a regex over the volatile error_tail free text
(determinism doctrine). classifying_rule is the NAME of the rule the single
classifier applied (loom.core.failures.classify_failure_with_rule), so it is
already the canonical, normalized failure-reason token: records sharing it share a
root cause without any per-record message normalization. Only RECURRING groups
(count >= min_count, default 2) are returned; genuine one-offs are left ungrouped.
"""
from __future__ import annotations

from collections import Counter

from pydantic import BaseModel, ConfigDict

from loom.ledger_summary import RUN_FAILURE_KIND


class FailureSignature(BaseModel):
    """The stable grouping key: the single classifier's structured verdict over a
    recorded failure. All three fields are present on every real FailureRecord dump
    (loom.core.failures.FailureRecord). Frozen so it is hashable as a group key."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    failure_class: str
    stage: str
    classifying_rule: str


class FailureGroup(BaseModel):
    """One recurring signature and how many recorded failures carry it (>= min_count)."""

    model_config = ConfigDict(extra="forbid")

    signature: FailureSignature
    count: int


def group_recurring_failures(
    events: list[dict], *, min_count: int = 2
) -> list[FailureGroup]:
    """Group run_failure records by (failure_class, stage, classifying_rule) and
    return only the RECURRING signatures (count >= min_count).

    `events` is EventLedger.read() output; ONLY RUN_FAILURE_KIND records contribute
    (each carries detail.failure_class + detail.stage + detail.classifying_rule from
    its FailureRecord dump — read directly, fail-loud on a malformed record, mirroring
    loom.ledger_summary). Pure: no I/O. Deterministic: the returned list is ordered by
    descending count, then by the signature fields, so identical input yields an
    identical ordering across runs."""
    counts: Counter[FailureSignature] = Counter()
    for rec in events:
        if rec.get("kind") != RUN_FAILURE_KIND:
            continue
        detail = rec.get("detail") or {}
        sig = FailureSignature(
            failure_class=str(detail["failure_class"]),
            stage=str(detail["stage"]),
            classifying_rule=str(detail["classifying_rule"]),
        )
        counts[sig] += 1
    groups = [
        FailureGroup(signature=sig, count=n)
        for sig, n in counts.items()
        if n >= min_count
    ]
    groups.sort(
        key=lambda g: (
            -g.count,
            g.signature.failure_class,
            g.signature.stage,
            g.signature.classifying_rule,
        )
    )
    return groups
