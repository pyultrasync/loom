"""Cross-run drift-review lessons injected into the planning-stage prompt
(drift-lesson-injected-into-planning-prompt).

Read side ONLY: a tolerant JSONL reader over work/state/drift_lessons.jsonl plus a
deterministic renderer producing a planner-prompt block. An EMPTY or absent ledger
renders to "" so the planning prompt is byte-identical to no injection -- the
structural no-op guarantee. run_planning is the live consumer (default seam). The
PRODUCER side is record_drift_lesson, called by graph._wave_review (always on; same
row shape, same path).
"""
from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path

from pydantic import BaseModel, ConfigDict


class DriftLesson(BaseModel):
    """One cross-run drift-review lesson. Typed carriage -- the lesson text rides a
    typed field rendered by orchestrator code, never prose a model restates."""

    model_config = ConfigDict(extra="forbid")

    ts: float
    slug: str
    lesson: str
    run_id: str = ""  # producing run; "" on rows written before the producer landed


class DriftLessonsLedger:
    """Append-only JSONL ledger of DriftLesson rows under an injected path. Path and
    clock are seams; a missing path/parent is created, never crashed on."""

    def __init__(self, path: str | Path, *, now: Callable[[], float] = time.time) -> None:
        self._path = Path(path)
        self._now = now

    def append(self, *, slug: str, lesson: str, run_id: str = "") -> DriftLesson:
        row = DriftLesson(ts=self._now(), slug=slug, lesson=lesson, run_id=run_id)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._path.open("a", encoding="utf-8") as fh:
            fh.write(row.model_dump_json() + "\n")
        return row


def read_drift_lessons_tolerant(path: str | Path) -> list[DriftLesson]:
    """Read-tolerant reader: skip undecodable/invalid rows, never raise on bad rows,
    a missing file, or an empty file. Returns [] when absent/empty."""
    p = Path(path)
    if not p.exists():
        return []
    rows: list[DriftLesson] = []
    for line in p.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            rows.append(DriftLesson.model_validate_json(line))
        except Exception:  # noqa: BLE001, S112 - any malformed row is skipped
            continue
    return rows


#: drift-lesson-prompt-cap: the most lessons rendered into the planning prompt (the newest
#: N in ledger append order). Declared once; the reader stays uncapped.
DRIFT_LESSONS_PROMPT_CAP = 10


def render_drift_lessons(lessons: list[DriftLesson]) -> str:
    """Deterministic planner-prompt block. Returns "" for an empty list -- the
    structural no-op (empty record changes nothing). Mirrors render_checkout_view.
    Only the newest DRIFT_LESSONS_PROMPT_CAP lessons (tail of ledger append order,
    relative order kept) are rendered."""
    if not lessons:
        return ""
    lines = ["DRIFT-REVIEW LESSONS FROM PAST RUNS (avoid repeating these):"]
    for les in lessons[-DRIFT_LESSONS_PROMPT_CAP:]:
        lines.append(f"- [{les.slug}] {les.lesson}")
    return "\n".join(lines) + "\n\n"


def _default_ledger_path() -> Path:
    """Production ledger path (sibling of events.jsonl). No filesystem access at
    import -- resolved lazily at call time (import-smoke)."""
    from loom.config import config

    return Path(config().graph_checkpoint_path).parent / "drift_lessons.jsonl"


def default_drift_lessons() -> str:
    """Default seam for run_planning: read the production ledger and render it.
    Empty/absent ledger -> "" (no-op). The live, non-test caller is run_planning."""
    return render_drift_lessons(read_drift_lessons_tolerant(_default_ledger_path()))


#: drift-lesson-writer-behind-switch: declared character cap of one written lesson.
DRIFT_LESSON_MAX_CHARS = 400

#: drift_lesson_skipped reason tokens (exact strings, compared by equality).
SKIP_REVIEW_UNAVAILABLE = "review_unavailable"
SKIP_REVIEW_UNREADABLE = "review_unreadable"
SKIP_REVIEW_INPUT_MISSING = "review_input_missing"
SKIP_VERDICT_CLEAN = "verdict_clean"
SKIP_NO_VIOLATIONS = "no_violations"


def lesson_text(violations: list[str]) -> str:
    """Deterministic lesson text from a review's cited violations: stripped, blanks
    dropped, '; '-joined, capped at DRIFT_LESSON_MAX_CHARS (an over-cap text is cut and
    ends in '...' so its length equals the cap)."""
    text = "; ".join(v.strip() for v in violations if v.strip())
    if len(text) <= DRIFT_LESSON_MAX_CHARS:
        return text
    return text[: DRIFT_LESSON_MAX_CHARS - 3] + "..."


def record_drift_lesson(path: str | Path | None, *, run_id: str, slug: str,
                        violations: list[str], now: Callable[[], float]) -> DriftLesson:
    """Producer side: append ONE DriftLesson built from `violations` to the ledger the
    reader uses (path None -> _default_ledger_path()). Raises OSError on an unwritable
    path; the caller (graph._record_drift_lesson) turns it into a typed event."""
    target = _default_ledger_path() if path is None else Path(path)
    return DriftLessonsLedger(target, now=now).append(
        run_id=run_id, slug=slug, lesson=lesson_text(violations))
