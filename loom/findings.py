"""loom.findings — typed FindingRecord JSONL ledger + judgment-free capture.

Ladder-promotes the predecessor P10 capture half: loom-side failures that today
die in runs.failure_evidence/history are additively captured as one typed row per
event into work/state/findings.jsonl. class_slug is derived mechanically from the
§6.1 failure taxonomy (failure_class + the SINGLE-classifier rule name,
loom.core.failures.classifying_rule) — never free prose. Mirrors the EventLedger /
ProbeLedger append/read shape and the work/state file convention.
"""
from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path

from pydantic import BaseModel, ConfigDict


class FindingRecord(BaseModel):
    """One captured loom-side finding. Typed carriage — never prose a model hop
    could drop. Field shape ported from the predecessor P10 ledger."""

    model_config = ConfigDict(extra="forbid")

    ts: float
    source: str
    repo: str
    pr_or_run: str
    class_slug: str
    file: str
    claim: str
    severity: str


def class_slug_for(failure_class: str, rule: str | None = None) -> str:
    """Mechanical class_slug from the §6.1 taxonomy: the failure_class token,
    optionally joined to the SINGLE-classifier rule name. A deterministic string
    join — no prose, no re-scoring."""
    return f"{failure_class}:{rule}" if rule else failure_class


class FindingsLedger:
    """Append-only JSONL ledger of FindingRecord rows under an injected path.
    The target path and clock are seams (no module-scope reads/opens); a missing
    path/parent is created, never crashed on."""

    def __init__(self, path: str | Path, *, now: Callable[[], float] = time.time) -> None:
        self._path = Path(path)
        self._now = now

    def append(self, *, source: str, repo: str, pr_or_run: str, class_slug: str,
               file: str, claim: str, severity: str) -> FindingRecord:
        row = FindingRecord(ts=self._now(), source=source, repo=repo,
                            pr_or_run=pr_or_run, class_slug=class_slug,
                            file=file, claim=claim, severity=severity)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._path.open("a", encoding="utf-8") as fh:
            fh.write(row.model_dump_json() + "\n")
        return row

    def read(self) -> list[FindingRecord]:
        if not self._path.exists():
            return []
        return [
            FindingRecord.model_validate_json(line)
            for line in self._path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]


PROPOSAL_PREFIX = "triage-proposal:"
DISPOSED_PREFIX = "triage-disposed:"
RECURRENCE_MIN_PRS = 2


class RecurrenceResult(BaseModel):
    """Typed return of one recurrence tick: the proposal rows emitted this tick
    plus the count of malformed ledger rows the tolerant reader skipped."""
    model_config = ConfigDict(extra="forbid")
    proposals: list[FindingRecord]
    skipped_malformed: int


def read_findings_tolerant(path: str | Path) -> tuple[list[FindingRecord], int]:
    """Read-tolerant ledger reader: skip+count undecodable/invalid rows, never
    raise on bad rows, a missing file, or an empty file."""
    p = Path(path)
    if not p.exists():
        return [], 0
    rows: list[FindingRecord] = []
    skipped = 0
    for line in p.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            rows.append(FindingRecord.model_validate_json(line))
        except Exception:  # noqa: BLE001 - any malformed row is skipped+counted
            skipped += 1
    return rows, skipped


def _default_ledger() -> Path:
    """Lazily resolve the production findings ledger path at call time (sibling of
    events.jsonl). No path resolution or filesystem access at import (import-smoke)."""
    from loom.config import config
    return Path(config().graph_checkpoint_path).parent / "findings.jsonl"


def recurrence_tick(ledger_path: str | Path, *, now: Callable[[], float] = time.time,
                    emit: Callable[[FindingRecord], None]) -> RecurrenceResult:
    """Pure recurrence tick over the findings ledger. Groups non-proposal rows by
    class_slug, and for each class spanning >=RECURRENCE_MIN_PRS DISTINCT pr_or_run
    values that is NOT currently proposed, emits exactly ONE triage-proposal row via
    the injected emit seam. Dedup: a triage-proposal:<class> row already in the
    ledger suppresses re-proposal until a later triage-disposed:<class> row re-arms
    it (disposition consumed as ledger state only). No IO here beyond the tolerant
    read; emission and clock are injected seams."""
    rows, skipped = read_findings_tolerant(ledger_path)
    active: dict[str, bool] = {}
    groups: dict[str, set[str]] = {}
    for r in rows:
        if r.class_slug.startswith(PROPOSAL_PREFIX):
            active[r.class_slug[len(PROPOSAL_PREFIX):]] = True
        elif r.class_slug.startswith(DISPOSED_PREFIX):
            active[r.class_slug[len(DISPOSED_PREFIX):]] = False
        else:
            groups.setdefault(r.class_slug, set()).add(r.pr_or_run)
    proposals: list[FindingRecord] = []
    for base in sorted(groups):
        if len(groups[base]) >= RECURRENCE_MIN_PRS and not active.get(base, False):
            rec = FindingRecord(
                ts=now(), source="loom", repo="loom", pr_or_run="",
                class_slug=PROPOSAL_PREFIX + base, file="",
                claim=f"class {base} recurred across {len(groups[base])} distinct PRs/runs",
                severity="triage")
            emit(rec)
            proposals.append(rec)
    return RecurrenceResult(proposals=proposals, skipped_malformed=skipped)


def _append_proposal(path: str | Path, record: FindingRecord) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as fh:
        fh.write(record.model_dump_json() + "\n")


def main(argv: list[str] | None = None, *, ledger_path: str | Path | None = None,
         now: Callable[[], float] = time.time,
         emit: Callable[[FindingRecord], None] | None = None) -> int:
    """`python -m loom.findings` - one recurrence tick. Uses _default_ledger when no
    path given; the default emit appends proposals back to the same ledger (dedup
    persistence). Exits 0 on an empty or absent ledger."""
    from loom.config import load_env

    load_env()  # entrypoint-only .env load, before _default_ledger reads config()
    path = Path(ledger_path) if ledger_path is not None else _default_ledger()
    if emit is None:
        def emit(rec: FindingRecord) -> None:
            _append_proposal(path, rec)
    result = recurrence_tick(path, now=now, emit=emit)
    print(f"findings-recurrence: {len(result.proposals)} proposal(s), "
          f"{result.skipped_malformed} malformed row(s) skipped")
    return 0


if __name__ == "__main__":  # pragma: no cover - module execution wrapper
    raise SystemExit(main())
