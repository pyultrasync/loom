"""Deterministic brief-shape normalizer — runs at brief LOAD, before any model spends
tokens, so a recurring shape defect is auto-corrected up front instead of halting a
program minutes into planning. PURE: no I/O, no ledger, no in-place mutation; the caller
emits one brief_shape_normalized event per returned ShapeNormalization.

Scope: the ONE groundable, model-free, brief-LOAD normalization — the scenario-id prefix
on UseCase.id. battery_author binds scenario_id == use_case.id (loom/plan/battery_author.py
:548), so a WRONG scenario-style prefix silently mis-keys the satisfied-probe and the
scenario filename. A wrong prefix is REPLACED; an id already canonical OR carrying no
known-wrong prefix is left UNCHANGED (never prepended — a bare id like 'uc1' is a valid
namespace id and prepending 'uc-' would break the identity binding). The library-answer
carry copies the standing answer config_answers.library_deliverable onto the top-level
ProgramBrief.library_deliverable, refusing typed (BriefShapeRefusal) on
library_answer_disagrees or library_answer_unrecognized.
"""
from __future__ import annotations

import json
from enum import StrEnum
from typing import Any, NamedTuple

from loom.plan.contracts import ProgramBrief, UseCase

#: Canonical scenario-id namespace prefix.
UC_PREFIX = "uc-"

#: Closed set of observed WRONG scenario-style prefixes REPLACED by UC_PREFIX (exact
#: startswith, never a regex over free id text). Grounded: battery/loom-program-
#: observability/scenario_02_sc-cli-twin-status-parity.py — an 'sc-' id for 'uc-cli-twin'.
_WRONG_PREFIXES = ("sc-",)


#: Standing-answer key (ProgramBrief.config_answers) carried onto the top-level
#: ProgramBrief.library_deliverable declaration at brief load.
LIBRARY_ANSWER_KEY = "library_deliverable"

#: Closed set of accepted standing-answer string spellings (exact match after
#: strip().lower(); never a regex). A bool answer is taken as-is.
_LIBRARY_ANSWER_STRINGS: dict[str, bool] = {"true": True, "yes": True, "false": False, "no": False}


class BriefShapeRefusalReason(StrEnum):
    """Typed reason a brief is REFUSED at load (no deterministic normalization exists)."""

    LIBRARY_ANSWER_DISAGREES = "library_answer_disagrees"
    LIBRARY_ANSWER_UNRECOGNIZED = "library_answer_unrecognized"
    USER_ID_MISSING = "user_id_missing"
    USER_ID_UNKNOWN = "user_id_unknown"


class BriefShapeRefusal(ValueError):
    """Brief load refused with a typed reason; the brief must not reach planning."""

    def __init__(self, *, reason: BriefShapeRefusalReason, field: str, detail: str) -> None:
        self.reason = reason
        self.field = field
        self.detail = detail
        super().__init__(f"{reason.value}: {field}: {detail}")


class ShapeNormalization(NamedTuple):
    """One APPLIED normalization: the dotted field path, its before value, and its after
    value — the typed payload of a brief_shape_normalized event."""

    field: str
    before: str
    after: str


def normalize_scenario_id(use_case_id: str) -> str:
    """Return the canonical scenario id. A known WRONG scenario-style prefix ('sc-') is
    REPLACED by 'uc-'. An id already 'uc-' prefixed, or one carrying no known-wrong
    prefix, is returned UNCHANGED — deterministic exact-startswith only, and NEVER a
    prepend (a bare id like 'uc1' is a valid namespace id; prepending would break the
    battery scenario_id == use_case.id identity binding)."""
    for wrong in _WRONG_PREFIXES:
        if use_case_id.startswith(wrong):
            return UC_PREFIX + use_case_id[len(wrong):]
    return use_case_id


def normalize_frozen_path(path: str) -> str:
    """Canonical repo-relative frozen-file path: surrounding whitespace stripped,
    backslashes -> '/', every leading './' removed. Exact string ops only (no glob, no
    resolve); '' means the entry carried no path."""
    p = path.strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p


def normalize_frozen_files(paths: list[str]) -> list[str]:
    """Each entry via normalize_frozen_path; empties dropped; duplicates dropped
    keeping first-seen order."""
    seen: dict[str, None] = {}
    for raw in paths:
        p = normalize_frozen_path(str(raw))
        if p:
            seen.setdefault(p, None)
    return list(seen)


def library_answer_of(raw: object) -> bool:
    """The standing library answer as a bool: a bool as-is, or an exact member of
    _LIBRARY_ANSWER_STRINGS (after strip().lower()). Anything else -> BriefShapeRefusal
    LIBRARY_ANSWER_UNRECOGNIZED (never silently ignored)."""
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str) and raw.strip().lower() in _LIBRARY_ANSWER_STRINGS:
        return _LIBRARY_ANSWER_STRINGS[raw.strip().lower()]
    raise BriefShapeRefusal(
        reason=BriefShapeRefusalReason.LIBRARY_ANSWER_UNRECOGNIZED,
        field=f"config_answers.{LIBRARY_ANSWER_KEY}", detail=json.dumps(raw, default=str))


def normalize_brief(brief: ProgramBrief) -> tuple[ProgramBrief, list[ShapeNormalization]]:
    """Return a normalized COPY of `brief` plus the list of APPLIED normalizations (empty
    on the idempotent no-op, in which case the ORIGINAL object is returned unchanged).
    Pure: mutates nothing (model_copy), emits nothing; the caller records one
    brief_shape_normalized event per returned ShapeNormalization."""
    applied: list[ShapeNormalization] = []
    new_use_cases: list[UseCase] = []
    for i, uc in enumerate(brief.use_cases):
        canon = normalize_scenario_id(uc.id)
        if canon != uc.id:
            applied.append(
                ShapeNormalization(field=f"use_cases[{i}].id", before=uc.id, after=canon)
            )
            uc = uc.model_copy(update={"id": canon})
        new_use_cases.append(uc)
    update: dict[str, Any] = {}
    if applied:
        update["use_cases"] = new_use_cases
    frozen = normalize_frozen_files(brief.frozen_files)
    if frozen != brief.frozen_files:
        applied.append(ShapeNormalization(
            field="frozen_files", before=json.dumps(brief.frozen_files),
            after=json.dumps(frozen)))
        update["frozen_files"] = frozen
    if LIBRARY_ANSWER_KEY in brief.config_answers:
        answer = library_answer_of(brief.config_answers[LIBRARY_ANSWER_KEY])
        if "library_deliverable" in brief.model_fields_set:
            if brief.library_deliverable != answer:
                raise BriefShapeRefusal(
                    reason=BriefShapeRefusalReason.LIBRARY_ANSWER_DISAGREES,
                    field="library_deliverable",
                    detail=f"top-level {json.dumps(brief.library_deliverable)} != "
                           f"config_answers.{LIBRARY_ANSWER_KEY} {json.dumps(answer)}")
        elif answer != brief.library_deliverable:
            applied.append(ShapeNormalization(
                field="library_deliverable", before=json.dumps(brief.library_deliverable),
                after=json.dumps(answer)))
            update["library_deliverable"] = answer
    if not applied:
        return brief, applied
    return brief.model_copy(update=update), applied
