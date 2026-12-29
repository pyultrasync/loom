"""loom.probe_ledger — B59 durable typed probe-attempt ledger.

Append-only JSONL ledger of autonomous probe rerun attempts (the self-integration
flywheel evidence substrate). Each row is a pydantic-validated ProbeAttempt; a
malformed row fails loud on read, never silently skipped. The failure taxonomy
reuses FAILURE_CLASSES from loom.core.events (the ONE §6.1 class set). Mirrors the
EventLedger append/read shape and the work/state file convention.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, model_validator

from loom.core.events import FAILURE_CLASSES


class ProbeAttempt(BaseModel):
    """One autonomous rerun attempt of the probe program. Typed carriage.
    stage/failure_class are set iff outcome is a failure; both None on success
    (loud validation either way)."""

    model_config = ConfigDict(extra="forbid")

    attempt: int
    sha: str
    outcome: Literal["success", "failure"]
    evidence_ref: str
    ts: float
    stage: str | None = None
    failure_class: str | None = None

    @model_validator(mode="after")
    def _check_outcome(self) -> ProbeAttempt:
        if self.outcome == "failure":
            if self.failure_class is None or self.stage is None:
                raise ValueError("failure attempt requires stage and failure_class")
            if self.failure_class not in FAILURE_CLASSES:
                raise ValueError(f"unknown failure_class: {self.failure_class!r}")
        elif self.stage is not None or self.failure_class is not None:
            raise ValueError("success attempt must not carry stage/failure_class")
        return self


class ProbeLedger:
    """Append-only JSONL ledger of ProbeAttempt rows under a state-file path."""

    def __init__(self, path: str | Path, *, now: Callable[[], float] = time.time) -> None:
        self._path = Path(path)
        self._now = now

    def append(self, *, attempt: int, sha: str,
               outcome: Literal["success", "failure"], evidence_ref: str,
               stage: str | None = None, failure_class: str | None = None) -> ProbeAttempt:
        row = ProbeAttempt(attempt=attempt, sha=sha, outcome=outcome,
                           evidence_ref=evidence_ref, ts=self._now(),
                           stage=stage, failure_class=failure_class)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._path.open("a", encoding="utf-8") as fh:
            fh.write(row.model_dump_json() + "\n")
        return row

    def read(self) -> list[ProbeAttempt]:
        if not self._path.exists():
            return []
        return [
            ProbeAttempt.model_validate_json(line)
            for line in self._path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def last_failed_sha(self) -> str | None:
        """Sha of the most-recent failure attempt — the exact query the refire
        heuristic keys on. None when no failure recorded."""
        for row in reversed(self.read()):
            if row.outcome == "failure":
                return row.sha
        return None
