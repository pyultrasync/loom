"""B45 red-review round-trip — the reviewer stage.

A pure node function: take a wave's diff plus its contract of record, compose the
lens-armed refutation prompt from the B45 data layer (loom.core.review), invoke an
independent fresh-context reviewer through an INJECTABLE transport seam (production
default = loom's single run_agent CLI wrapper; tests inject a fake), and parse the
reply into a validated list[ReviewFinding]. Malformed / non-schema reviewer output
raises loud (ReviewError); an evidence-free finding is rejected by ReviewFinding's
own evidence gate during validation. Emits typed findings ONLY — severity routing,
repair rounds, and ship decisions are a sibling B45 slice.
"""
from __future__ import annotations

from collections.abc import Callable

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from loom.config import config as _config
from loom.core.contracts import PlanContract
from loom.core.review import ReviewError, ReviewFinding, compose_reviewer_prompt
from loom.core.transports import AgentResult, run_agent
from loom.jsonrepair import extract_balanced_json
from loom.workspace.isolation import Workspace

#: The reviewer emits a single JSON OBJECT wrapping the findings array so the shared
#: balanced-JSON repair seam (which scans from the first '{', jsonrepair.py) can
#: recover fenced / prose-prefixed / EOF-truncated output. Clean pass == findings [].
_OUTPUT_INSTRUCTION = (
    'Emit ONLY a JSON object {"findings": [ ... ]}. Each finding is '
    '{"severity": "HIGH"|"MEDIUM"|"LOW", "file": <path>, "claim": <what the diff '
    'violates>, "scenario": <concrete inputs/state -> wrong outcome>}. Every finding '
    'MUST carry non-empty file, claim, and scenario. Emit {"findings": []} if the '
    'diff is clean. No prose outside the JSON object.'
)


class ReviewReport(BaseModel):
    """Typed reviewer reply: the validated findings list. ``extra='forbid'`` so an
    unexpected key is a malformed report, never silently dropped."""

    model_config = ConfigDict(extra="forbid")

    findings: list[ReviewFinding] = Field(default_factory=list)


def parse_findings(result: AgentResult) -> list[ReviewFinding]:
    """Parse a reviewer AgentResult into validated findings. Malformed / non-schema
    output raises ReviewError (never returns silently); each ReviewFinding's evidence
    gate rejects an evidence-free finding during validation. Mirrors the graph roadmap
    parse: try direct, then ONE balanced-JSON repair, else raise."""
    if result.is_error:
        raise ReviewError(f"reviewer returned is_error: {result.text[:200]}")
    text = result.text
    try:
        return ReviewReport.model_validate_json(text).findings
    except ValidationError as e:
        repaired = extract_balanced_json(text)
        if repaired is not None and repaired != text:
            try:
                return ReviewReport.model_validate_json(repaired).findings
            except ValidationError:
                pass
        raise ReviewError(f"reviewer output failed ReviewReport validation: {e}") from e


def _compose_review_prompt(diff: str, contract: PlanContract, branch: str) -> str:
    base = compose_reviewer_prompt(contract.slug, branch)
    return (
        f"{base}\n\nCONTRACT OF RECORD:\n{contract.model_dump_json(indent=2)}\n\n"
        f"DIFF UNDER REVIEW:\n{diff}\n\n{_OUTPUT_INSTRUCTION}"
    )


def review_wave(
    diff: str,
    contract: PlanContract,
    workspace: Workspace,
    *,
    model: str | None = None,
    transport: Callable[..., AgentResult] = run_agent,
) -> list[ReviewFinding]:
    """Reviewer node: compose the lens-armed refutation prompt, invoke the fresh-
    context reviewer through the injectable ``transport`` seam (default = the ONE
    run_agent CLI wrapper), and return validated findings. Emits typed findings
    ONLY — no ship/repair routing, no status/DB writes (a sibling B45 slice)."""
    prompt = _compose_review_prompt(diff, contract, workspace.branch)
    result = transport(workspace, prompt, model=model or _config().reviewer_escalation_model)
    return parse_findings(result)
