"""node-plan-head-staleness-report (DARK, NODE_PLAN_HEAD_STALENESS=report).

At a program node's launch, compare the node's declared files between the repo head
its approved plan was made against (``issue_plan_head``) and the program checkout's
current HEAD, and ledger exactly ONE typed event: a ``node_plan_head_staleness``
verdict (fresh | stale-suspect | unknown, carrying both heads) or a
``node_plan_head_staleness_miss`` carrying the reason the check could not judge.
Report-only: reads DB rows plus read-only ``git rev-parse``/``git diff`` in the
brief's checkout; no fetch, no write, no return value the launch consumes.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

from pydantic import ValidationError
from sqlmodel import Session

from loom.core.events import (
    event_node_plan_head_staleness,
    event_node_plan_head_staleness_miss,
)
from loom.plan.contracts import ProgramBrief
from loom.plan.edges import (
    get_issue_declared_constraints,
    get_issue_plan_head,
    get_program_source,
)
from loom.workspace.git import GitError, run_git

STALENESS_MODE_OFF = "off"
STALENESS_MODE_REPORT = "report"

VERDICT_FRESH = "fresh"
VERDICT_STALE_SUSPECT = "stale-suspect"
VERDICT_UNKNOWN = "unknown"

UNKNOWN_PLAN_HEAD_ABSENT = "plan_head_absent"
UNKNOWN_PLAN_HEAD_NONE = "plan_head_none"
UNKNOWN_NO_DECLARED_FILES = "no_declared_files"

MISS_UNRECOGNIZED_MODE = "unrecognized_mode"
MISS_SOURCE_UNPARSEABLE = "source_brief_unparseable"
MISS_NO_CHECKOUT = "no_checkout"
MISS_HEAD_READ_FAILED = "current_head_read_failed"
MISS_HEAD_EMPTY = "current_head_empty"
MISS_CHANGED_FILES_UNREADABLE = "changed_files_unreadable"

ReadGit = Callable[[Path, list[str]], str]

_GIT_ERRORS = (GitError, OSError, subprocess.TimeoutExpired)


def _default_read_git(checkout: Path, args: list[str]) -> str:
    return run_git(args, cwd=checkout, timeout=60).stdout.strip()


def report_node_staleness(
    engine: Any,
    ledger: Any,
    *,
    program_id: str,
    issue_id: str,
    mode: str,
    read_git: ReadGit | None = None,
) -> None:
    """Ledger exactly one staleness verdict or typed miss for (program_id, issue_id).
    Never raises for git, OS or brief-parse failures; returns None."""
    read_git = read_git or _default_read_git
    ctx = {"program_id": program_id, "issue_id": issue_id}

    def miss(reason: str, **extra: Any) -> None:
        ledger.append(
            kind=event_node_plan_head_staleness_miss, run_id=issue_id, plan_slug=program_id,
            detail={**ctx, "reason": reason, **extra},
        )

    def verdict(
        v: str, plan_head: str | None, current: str, reason: str = "",
        changed: list[str] | tuple[str, ...] = (),
    ) -> None:
        ledger.append(
            kind=event_node_plan_head_staleness, run_id=issue_id, plan_slug=program_id,
            detail={**ctx, "verdict": v, "plan_head": plan_head, "current_head": current,
                    "reason": reason, "changed_declared_files": list(changed)},
        )

    if mode != STALENESS_MODE_REPORT:
        miss(MISS_UNRECOGNIZED_MODE, mode=mode)
        return

    with Session(engine) as session:
        head_row = get_issue_plan_head(session, program_id, issue_id)
        declared = get_issue_declared_constraints(session, program_id, issue_id)
        source = get_program_source(session, program_id)

    checkout = ""
    if source is not None:
        try:
            raw = ProgramBrief.model_validate_json(source.brief_json).config_answers.get("checkout")
        except ValidationError:
            miss(MISS_SOURCE_UNPARSEABLE)
            return
        checkout = str(raw or "").strip()
    if not checkout:
        miss(MISS_NO_CHECKOUT)
        return

    try:
        current = read_git(Path(checkout), ["rev-parse", "--verify", "HEAD"])
    except _GIT_ERRORS as exc:
        miss(MISS_HEAD_READ_FAILED, error=str(exc)[:400])
        return
    if not current:
        miss(MISS_HEAD_EMPTY)
        return

    if head_row is None:
        verdict(VERDICT_UNKNOWN, None, current, UNKNOWN_PLAN_HEAD_ABSENT)
        return
    if head_row.plan_head is None:
        verdict(VERDICT_UNKNOWN, None, current, UNKNOWN_PLAN_HEAD_NONE)
        return

    plan_head = head_row.plan_head
    paths = sorted({e.path for e in declared.file_census}) if declared else []
    if not paths:
        verdict(VERDICT_UNKNOWN, plan_head, current, UNKNOWN_NO_DECLARED_FILES)
        return
    if plan_head == current:
        verdict(VERDICT_FRESH, plan_head, current)
        return

    try:
        out = read_git(Path(checkout), ["diff", "--name-only", plan_head, current, "--", *paths])
    except _GIT_ERRORS as exc:
        miss(MISS_CHANGED_FILES_UNREADABLE, plan_head=plan_head, current_head=current,
             error=str(exc)[:400])
        return

    changed = sorted(set(out.splitlines()) & set(paths))
    verdict(VERDICT_STALE_SUSPECT if changed else VERDICT_FRESH, plan_head, current,
            changed=changed)
