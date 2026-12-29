"""Per-run planning-stage checkpoint store (planning-stage-checkpoint-resume).

The `python -m loom.plan run` pipeline runs stages in order: battery_author, then
planning (planner+reviewer -> approved ProgramPlan). This module persists each APPROVED
stage as a durable, (slug, stage)-keyed checkpoint and, on a retry of the SAME run,
RESUMES from the highest completed one so already-approved stages are never re-run (or
re-paid). The planning stage REUSES loom's existing durable approved-plan artifact
(loom.plan.persist.approved_plan_path / read_approved_plan) rather than a parallel store.
All behavior is default-on behind config().planning_checkpoint_resume (unset/blank = on;
false/0/no/off = off); each stage checkpoint carries the brief fingerprint and resumes only
on an exact match. Writes are atomic (tmp + os.replace) so a retry that itself halts never double-writes or
corrupts an existing checkpoint. Each write and each resume/skip decision emits a typed
events.py literal through the injectable ledger= seam -- no silent re-run, no silent skip.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from loom.config import config
from loom.core.events import (
    EventLedger,
    event_planning_stage_checkpointed,
    event_planning_stage_resume_declined,
    event_planning_stage_resumed,
)
from loom.plan.contracts import ProgramBrief, ProgramPlan
from loom.plan.persist import approved_plan_path, read_approved_plan

#: Ordered planning-pipeline stages that produce a resumable artifact.
PLANNING_STAGES = ("battery_author", "planning")

_SLUG_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _events_ledger() -> EventLedger:
    return EventLedger(Path(config().graph_checkpoint_path).parent / "events.jsonl")


def _emit(slug: str, kind: str, stage: str,
          ledger: Callable[[dict[str, Any]], None] | None, *,
          reason: str | None = None) -> None:
    if ledger is not None:
        record: dict[str, Any] = {"kind": kind, "slug": slug, "stage": stage}
        if reason is not None:
            record["reason"] = reason
        ledger(record)
        return
    detail: dict[str, Any] = {"stage": stage}
    if reason is not None:
        detail["reason"] = reason
    _events_ledger().append(kind=kind, run_id=slug, plan_slug=slug, detail=detail)


def stage_checkpoint_path(slug: str, stage: str, *, state_dir: Path | None = None) -> Path:
    """Durable marker path keyed to (slug, stage) under the loom state dir. Filename-
    sanitizes the slug (never a path escape); pure given (slug, stage, state_dir)."""
    base = state_dir if state_dir is not None else Path(config().graph_checkpoint_path).parent
    safe = _SLUG_RE.sub("-", slug).strip("-") or "program"
    return base / f"planning-checkpoint-{safe}-{stage}.json"


def stage_completed(slug: str, stage: str, *, state_dir: Path | None = None) -> bool:
    """True iff the stage's durable checkpoint exists (existence == completion; no heuristic)."""
    return stage_checkpoint_path(slug, stage, state_dir=state_dir).exists()


RESUME_DECLINED_BRIEF_CHANGED = "brief_changed"
RESUME_DECLINED_FINGERPRINT_ABSENT = "fingerprint_absent"
RESUME_DECLINED_UNREADABLE = "checkpoint_unreadable"
RESUME_DECLINED_PLAN_ABSENT = "approved_plan_absent"


def brief_fingerprint(brief: ProgramBrief) -> str:
    """sha256 hex of the NORMALIZED brief's model_dump_json() -- the exact input the planner and battery author consume."""
    return hashlib.sha256(brief.model_dump_json().encode("utf-8")).hexdigest()


def _stage_matches(slug: str, stage: str, brief_fp: str, *, state_dir: Path | None,
                   ledger: Callable[[dict[str, Any]], None] | None) -> bool:
    path = stage_checkpoint_path(slug, stage, state_dir=state_dir)
    if not path.exists():
        return False   # first attempt: nothing saved, nothing to report
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        reason = RESUME_DECLINED_UNREADABLE
    else:
        saved = data.get("brief_fingerprint") if isinstance(data, dict) else None
        if isinstance(saved, str) and saved and saved == brief_fp:
            return True
        reason = (RESUME_DECLINED_BRIEF_CHANGED if isinstance(saved, str) and saved
                  else RESUME_DECLINED_FINGERPRINT_ABSENT)
    _emit(slug, event_planning_stage_resume_declined, stage, ledger, reason=reason)
    return False


def write_stage_checkpoint(slug: str, stage: str, *, brief_fp: str, state_dir: Path | None = None,
                           ledger: Callable[[dict[str, Any]], None] | None = None) -> Path:
    """Persist a stage-completion checkpoint atomically (tmp + os.replace): a retry that
    re-writes the SAME checkpoint never corrupts or partially-writes it. Emits
    event_planning_stage_checkpointed. Returns the written path."""
    path = stage_checkpoint_path(slug, stage, state_dir=state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps({"slug": slug, "stage": stage, "ts": time.time(), "brief_fingerprint": brief_fp}, sort_keys=True))
    os.replace(tmp, path)
    _emit(slug, event_planning_stage_checkpointed, stage, ledger)
    return path


def resume_skip_battery(slug: str, *, brief_fp: str, state_dir: Path | None = None,
                        ledger: Callable[[dict[str, Any]], None] | None = None) -> bool:
    """When resume is enabled AND the battery_author stage is checkpointed with a saved
    brief fingerprint equal to brief_fp, return True (emitting event_planning_stage_resumed)
    so the driver SKIPS re-authoring. False otherwise (knob off, no checkpoint, or the saved
    fingerprint differs/is absent) -> caller runs the stage. Never re-authors silently,
    never skips silently."""
    if not config().planning_checkpoint_resume:
        return False
    if not _stage_matches(slug, "battery_author", brief_fp, state_dir=state_dir, ledger=ledger):
        return False
    _emit(slug, event_planning_stage_resumed, "battery_author", ledger)
    return True


def record_battery_checkpoint(slug: str, *, brief_fp: str, state_dir: Path | None = None,
                              ledger: Callable[[dict[str, Any]], None] | None = None) -> None:
    """After battery-authoring is APPROVED (no BatteryStageError), persist its stage
    checkpoint. No-op when resume is disabled."""
    if not config().planning_checkpoint_resume:
        return
    write_stage_checkpoint(slug, "battery_author", brief_fp=brief_fp, state_dir=state_dir, ledger=ledger)


def resume_load_planning(slug: str, *, brief_fp: str, state_dir: Path | None = None,
                         ledger: Callable[[dict[str, Any]], None] | None = None) -> ProgramPlan | None:
    """When resume is enabled AND the durable approved-plan artifact exists, load and return
    it (emitting event_planning_stage_resumed) so the driver SKIPS run_planning, reusing the
    persisted plan byte-for-byte via the existing read_approved_plan seam. None otherwise ->
    caller runs run_planning."""
    if not config().planning_checkpoint_resume:
        return None
    if not _stage_matches(slug, "planning", brief_fp, state_dir=state_dir, ledger=ledger):
        return None
    path = approved_plan_path(slug, state_dir=state_dir)
    if not path.exists():
        _emit(slug, event_planning_stage_resume_declined, "planning", ledger,
              reason=RESUME_DECLINED_PLAN_ABSENT)
        return None
    plan = read_approved_plan(path)
    _emit(slug, event_planning_stage_resumed, "planning", ledger)
    return plan


def record_planning_checkpoint(slug: str, *, brief_fp: str, state_dir: Path | None = None,
                               ledger: Callable[[dict[str, Any]], None] | None = None) -> None:
    """After the approved plan's durable artifact is written, persist the planning stage checkpoint carrying brief_fp. No-op when resume is off."""
    if not config().planning_checkpoint_resume:
        return
    write_stage_checkpoint(slug, "planning", brief_fp=brief_fp, state_dir=state_dir, ledger=ledger)
