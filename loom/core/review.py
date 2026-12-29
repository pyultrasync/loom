"""B45 red-review data layer — typed findings, severity dispositions, and the
ported red-review lens catalog.

The ship-boundary independent review (a fresh, strong-model reviewer OUTSIDE the
run) emits ReviewFinding records. Each finding MUST carry concrete evidence
{file, claim, scenario}: a finding without evidence is INVALID, not merely weak
(the evidence gate). Severity drives a typed disposition — HIGH blocks ship and
opens the bounded repair round, MEDIUM lands as a PR-body note, LOW is logged.

Lenses are PORTED (not imported) from the /red-review skill refute mandate
(Phase 2): CLAIMS / STATE READERS / CONTRACT / FREE HUNT, each carried under the
refute-the-diff-against-the-contract stance. Cross-repo import of the predecessor is
forbidden (DESIGN §10); the text lives here as loom source. Pure schemas +
constants — no model/CLI/git/network (the round-trip node is a sibling plan).
"""

from __future__ import annotations

from typing import Literal, NamedTuple

from pydantic import BaseModel, ConfigDict, model_validator

Severity = Literal["HIGH", "MEDIUM", "LOW"]
Disposition = Literal["block_ship", "pr_body_note", "log"]

#: Severity -> disposition, a typed lookup (never a substring/heuristic).
#: HIGH blocks ship + triggers the bounded repair round; MEDIUM is a PR-body
#: note; LOW is logged only.
_DISPOSITION: dict[str, Disposition] = {
    "HIGH": "block_ship",
    "MEDIUM": "pr_body_note",
    "LOW": "log",
}


class ReviewError(ValueError):
    """A finding or severity could not be validated. Always fatal."""


def disposition_for(severity: str) -> Disposition:
    """Map a severity to its disposition. Unknown severity fails LOUD
    (ReviewError) — never a silent default to 'log' (an unclassifiable finding
    is a defect, not a low-priority note)."""
    try:
        return _DISPOSITION[severity]
    except KeyError:
        raise ReviewError(f"unrecognized severity: {severity!r}") from None


class ReviewFinding(BaseModel):
    """One evidence-bearing finding from the independent ship-boundary review.

    ``extra='forbid'``: an unexpected key is a malformed finding, not silently
    dropped. The evidence gate is enforced in validation — file, claim, and
    scenario must each be non-empty after stripping; an evidence-free finding
    raises rather than validating as a weak-but-legal record (a finding without concrete evidence
    is invalid)."""

    model_config = ConfigDict(extra="forbid")

    severity: Severity
    file: str      # where — the evidence location
    claim: str     # what property the diff violates
    scenario: str  # concrete inputs/state -> wrong outcome

    @model_validator(mode="after")
    def _evidence_gate(self) -> ReviewFinding:
        missing = [f for f in ("file", "claim", "scenario") if not getattr(self, f).strip()]
        if missing:
            raise ValueError(f"evidence-free finding: empty {missing}")
        return self

    @property
    def disposition(self) -> Disposition:
        return disposition_for(self.severity)


class Lens(NamedTuple):
    """One ported red-review lens: a stable name and its refute-framed text."""

    name: str
    text: str


#: The shared refute stance every lens carries (ported from /red-review Phase 2).
REFUTE_FRAMING = "REFUTE the diff against the contract"

#: Ported red-review lens catalog (/red-review Phase 2; ported per DESIGN §10,
#: NOT imported from the predecessor). Each text is prefixed with REFUTE_FRAMING so
#: every lens carries the refute-the-diff-against-the-contract stance.
REVIEW_LENSES: tuple[Lens, ...] = (
    Lens("CLAIMS",
         f"{REFUTE_FRAMING}: for every stated claim find the enforcing code path "
         "or test; construct the input/state that violates it. A claim with no "
         "enforcement is a finding."),
    Lens("STATE_READERS",
         f"{REFUTE_FRAMING}: for every piece of state the change writes, gates, or "
         "reinterprets, grep ALL readers (not just callers of changed functions); "
         "a reader whose semantics the change silently altered is a finding."),
    Lens("CONTRACT",
         f"{REFUTE_FRAMING}: diff the artifact against the contract acceptance "
         "criteria line by line; every deviation is a finding unless the contract "
         "text itself was amended. 'all'/'every'/'never' get existence checks."),
    Lens("FREE_HUNT",
         f"{REFUTE_FRAMING}: concurrency, ordering, persistence shape, error paths, "
         "telemetry truthfulness, test-vs-behavior gaps — you are not limited to "
         "the named lenses."),
)


def compose_reviewer_prompt(slug: str, branch: str) -> str:
    """Compose the fresh-context reviewer prompt from the ported lens catalog.
    Pure string assembly — no model/CLI invocation (that is the sibling node)."""
    lenses = "\n".join(
        f"Lens {i} — {lens.name}: {lens.text}"
        for i, lens in enumerate(REVIEW_LENSES, start=1)
    )
    return (
        f"You are an adversarial reviewer. {REFUTE_FRAMING} on branch {branch} for "
        f"plan {slug}. Assume it contains defects and find them; for each finding "
        f"give file:line evidence and a concrete failure scenario. Do not report "
        f"style nits.\n{lenses}"
    )
