"""§6.1 honest failure classification — the ONE exception→class mapping (B40).

Every failure record carries a deterministic ``failure_class`` in
{transient|resource|environment|work} so the operator and downstream tooling see
honest disposition semantics instead of a dull terminal 'failed'. This module is
the SINGLE classifier: graph_main's catch-all and graph._classify_ship_failure
both route here, so the mapping cannot drift between two independent copies.

Mapping is BY EXCEPTION TYPE (determinism doctrine — isinstance, most-specific
first), with ONE sanctioned text-match: GitError, whose stderr is split on the
pinned captured shapes from soak run 30f9504 (2026-08-02). An unrecognized
exception is ``work`` — the documented default: a failure loom cannot place is
the change's problem until proven otherwise, which routes it to
quarantine+diagnose rather than an unbounded environment retry loop.
"""

from __future__ import annotations

import sqlite3
from typing import Any

import httpx
from pydantic import BaseModel
from sqlalchemy.exc import OperationalError as SAOperationalError

from loom.core.import_smoke import ImportSmokeError
from loom.core.network_gate import NetworkUnavailable
from loom.plane.schemas import PlaneAPIError
from loom.resources import substrate_limit_marker, unclassified_substrate_shape
from loom.workspace.git import GitError

#: Per-class remedy hint surfaced in the failure event detail so the operator
#: reads the next action, not just a label. Covers every §6.1 class so a
#: REMEDY_HINTS[cls] lookup never KeyErrors regardless of classifier output.
REMEDY_HINTS: dict[str, str] = {
    "transient": "auto-retried; if it recurs, inspect the flaky dependency",
    "resource": "paused until the resource returns — resume is automatic on probe/resume-at",
    "environment": "repair the environment (missing tool / credential / leftover workspace), then resume",
    "work": "the change itself failed — inspect the conflict/diff and re-plan; a bare retry reproduces it",
}

#: §6.1 provisioning stage vocabulary — a run that dies before any implementation
#: work (mirror clone, worktree add, provision) is an ENVIRONMENT failure by STAGE,
#: never the change's fault (regression run f7ff6f26, classified 'work'). These are
#: the record-facing stage names; graph.ProvisioningStageError raises 'provision'.
PROVISIONING_STAGES: frozenset[str] = frozenset({"mirror-clone", "worktree-add", "provision"})

#: cli-error-reply-text-classification: the named WORK rule for the captured CLI
#: 'Prompt is too long' refusal. Never RESOURCE, so it never re-enters the pause path.
CLI_PROMPT_TOO_LONG_RULE = "cli-error-reply:prompt_too_long"


def _classify_git_error(exc: GitError) -> tuple[str, str]:
    """The one sanctioned text-match (B40). Returns (class, rule_name); an
    unrecognized git failure keeps the pre-B40 default of ``environment``."""
    text = exc.stderr
    if "could not apply" in text or "! [rejected]" in text:
        return "work", "git-error:conflict-or-nonff"
    if (
        "could not read Username" in text
        or "terminal prompts disabled" in text
        or "already exists" in text
    ):
        return "environment", "git-error:credential-or-leftover"
    return "environment", "git-error:default"


def _classify_plane_api_error(exc: PlaneAPIError) -> tuple[str, str]:
    """§6.1: a PlaneAPIError's disposition keys on the HTTP STATUS, never the body
    text (run f2283cea 2026-08-13: a 429 RATE_LIMIT_EXCEEDED retries clean after
    backoff — it is TRANSIENT, not the change's fault). 429 + 5xx -> transient
    (bounded-backoff retry, honoring exc.retry_after when the response carried
    Retry-After); 401/403 -> environment (pause + operator escalation, never a model
    agent); every other status (400/404/409 payload rejections and unlisted codes)
    stays work — the conservative default."""
    status = exc.status
    if status == 429 or 500 <= status < 600:
        return "transient", "isinstance:plane-api:429-5xx-transient"
    if status in (401, 403):
        return "environment", "isinstance:plane-api:401-403-environment"
    return "work", "isinstance:plane-api:4xx-work"


def classify_failure_with_rule(exc: BaseException) -> tuple[str, str]:
    """Map ``exc`` to a (failure_class, rule_name) pair. Class is one of
    {transient|resource|environment|work}; rule_name is the NAME of the matched
    rule (B60), so an evidence record carries the applied rule, not a re-derived
    guess. BY EXCEPTION TYPE, most-specific-first; GitError is the sole text-split;
    the default for an unrecognized exception is ``work``."""
    # Deferred import: graph imports THIS module at load, so importing
    # ResourceUnavailableError at module top would cycle.
    from loom.budget import RunBudgetExceeded
    from loom.core.graph import ResourceUnavailableError

    if isinstance(
        exc, (httpx.TransportError, ResourceUnavailableError, NetworkUnavailable, RunBudgetExceeded)
    ):
        return "resource", "isinstance:transport-resource-network-budget"
    if isinstance(exc, GitError):
        return _classify_git_error(exc)
    if isinstance(exc, ImportSmokeError):
        return "work", "isinstance:import-smoke"
    if isinstance(exc, PlaneAPIError):
        return _classify_plane_api_error(exc)
    if isinstance(exc, (FileNotFoundError, PermissionError)):
        return "environment", "isinstance:fs-error"
    if isinstance(exc, (sqlite3.OperationalError, SAOperationalError)):
        # §6.1 SCHEMA-DRIFT: a quota-write/read against a table missing a model
        # column (input_chars drift, runs 488d6e8e/13348fdd/c9b82934) is the
        # ENVIRONMENT's fault — pause/escalate-to-operator, NEVER work-class. The
        # sole sanctioned text-split here, pinned to the two captured shapes.
        text = str(exc)
        if "no such column" in text or "has no column named" in text:
            return "environment", "sqlite-error:schema-drift"
    from loom.core.agent_sandbox import AgentSandboxConfigError, AgentSandboxUnavailableError

    if isinstance(exc, AgentSandboxConfigError):
        return "environment", "isinstance:agent-sandbox-config"
    if isinstance(exc, AgentSandboxUnavailableError):
        return "environment", "isinstance:agent-sandbox-unavailable"
    from loom.core.transports import PROMPT_TOO_LONG_REASON, CliErrorReplyError

    if isinstance(exc, CliErrorReplyError) and exc.reason == PROMPT_TOO_LONG_REASON:
        return "work", CLI_PROMPT_TOO_LONG_RULE
    return "work", "default:unrecognized"


def classify_failure(exc: BaseException) -> str:
    """The §6.1 class alone — backward-compatible wrapper over
    :func:`classify_failure_with_rule` used by every pre-B60 caller."""
    return classify_failure_with_rule(exc)[0]


ERROR_TAIL_CHARS = 4000


def error_tail(text: str, *, limit: int = ERROR_TAIL_CHARS) -> tuple[str, bool]:
    """B60: keep the last ``limit`` chars of ``text`` VERBATIM; when the original
    was longer, prepend an explicit truncation marker and flag it. The floor
    (>= limit verbatim chars) is what lets an operator read the real failure tail."""
    if len(text) <= limit:
        return text, False
    marker = f"[truncated: kept last {limit} of {len(text)} chars]\n"
    return marker + text[-limit:], True


class FailureRecord(BaseModel):
    """B60 durable failure-evidence record, written on the run-terminal failure
    path. Typed (never prose a model hop could drop); ``classifying_rule`` is the
    NAME of the rule the SINGLE classifier applied, so the disposition is auditable."""

    run_id: str
    stage: str
    error_tail: str
    error_truncated: bool
    provisioning: dict[str, Any]
    failure_class: str
    classifying_rule: str
    # Substrate-limit evidence, decided on the UNTRUNCATED text (the marker may sit
    # thousands of chars above the kept tail): the pinned marker that matched, or
    # None. A hit classifies RESOURCE (rule 'substrate-limit-marker'), never work.
    substrate_marker_hit: bool = False
    substrate_marker: str | None = None
    # Unclassified-substrate evidence: the limit/quota/usage shape token the failure
    # text matched with NO pinned marker (unclassified-substrate-limit-pause). A hit
    # classifies RESOURCE (rule 'unclassified-substrate') and PAUSES — never work.
    unclassified_substrate_hit: bool = False
    unclassified_shape: str | None = None


SUBSTRATE_LIMIT_RULE = "substrate-limit-marker"
UNCLASSIFIED_SUBSTRATE_RULE = "unclassified-substrate"


def build_failure_record(*, run_id: str, stage: str, traceback_text: str,
                         provisioning: dict[str, Any], exc: BaseException) -> FailureRecord:
    """Assemble a FailureRecord. class + rule come from the ONE classifier
    (classify_failure_with_rule), never re-stated here — compression-safe. The
    substrate-limit marker (loom.resources, pinned captured text) is checked on the
    FULL traceback + exception text BEFORE truncation and, when hit, overrides
    every other rule to RESOURCE: a run that hit "You've hit your weekly limit" is
    a pause, never a work failure (even when the marker fell outside the tail)."""
    failure_class, classifying_rule = classify_failure_with_rule(exc)
    if stage in PROVISIONING_STAGES:
        # §6.1: a death in provisioning is the ENVIRONMENT's fault by STAGE — the
        # provisioning-stage rule overrides the by-exception class (run f7ff6f26).
        failure_class, classifying_rule = "environment", "provisioning-stage:environment"
    marker = substrate_limit_marker(f"{traceback_text}\n{exc}")
    if marker is not None:
        failure_class, classifying_rule = "resource", SUBSTRATE_LIMIT_RULE
    # unclassified-substrate-limit-pause: text matching the limit/quota/usage shape but
    # NO pinned marker, on a failure the classifier could only DEFAULT to 'work', is a
    # novel/unpinned substrate limit — override to RESOURCE (a pause), never blame work.
    # Only fires for the default:unrecognized verdict, so typed classifications (git,
    # plane-429, budget, provisioning) keep their disposition unchanged.
    unclassified = None
    if marker is None and classifying_rule == "default:unrecognized":
        # Check exc message first, then fall back to the last exception-type line in
        # the traceback (format: "ExcType: message", no spaces before ":").  Avoids
        # false positives from file-path lines (e.g. repo paths containing "limit")
        # and from generic text like "rate limit hit" that has no exception framing.
        unclassified = unclassified_substrate_shape(str(exc))
        if unclassified is None and traceback_text:
            for line in reversed(traceback_text.splitlines()):
                stripped = line.strip()
                if stripped:
                    parts = stripped.split(": ", 1)
                    if len(parts) == 2 and " " not in parts[0]:
                        unclassified = unclassified_substrate_shape(stripped)
                    break
        if unclassified is not None:
            failure_class, classifying_rule = "resource", UNCLASSIFIED_SUBSTRATE_RULE
    tail, truncated = error_tail(traceback_text)
    return FailureRecord(run_id=run_id, stage=stage, error_tail=tail,
                         error_truncated=truncated, provisioning=provisioning,
                         failure_class=failure_class, classifying_rule=classifying_rule,
                         substrate_marker_hit=marker is not None, substrate_marker=marker,
                         unclassified_substrate_hit=unclassified is not None,
                         unclassified_shape=unclassified)
