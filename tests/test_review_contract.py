"""B45 data layer: the ReviewFinding evidence gate (rejects evidence-free and
extra-key findings), the severity->disposition map (all three severities + loud
unknown), and the ported red-review lens catalog (non-empty, refute-framed, and
composed into the reviewer prompt). Pure schema/constant unit tests — no model,
CLI, git, or network. SIMULATION: red-review round-trip data layer.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from loom.core.review import (
    REFUTE_FRAMING,
    REVIEW_LENSES,
    ReviewError,
    ReviewFinding,
    compose_reviewer_prompt,
    disposition_for,
)


def _finding(**over):
    base = {"severity": "HIGH", "file": "loom/x.py", "claim": "c", "scenario": "s"}
    base.update(over)
    return base


@pytest.mark.unit
def test_valid_finding_carries_evidence_and_disposition():
    f = ReviewFinding(**_finding())
    assert f.severity == "HIGH"
    assert f.disposition == "block_ship"


@pytest.mark.unit
@pytest.mark.parametrize("field", ["file", "claim", "scenario"])
def test_evidence_free_finding_rejected(field):
    with pytest.raises(ValidationError):
        ReviewFinding(**_finding(**{field: "   "}))


@pytest.mark.unit
def test_missing_evidence_key_rejected():
    with pytest.raises(ValidationError):
        ReviewFinding(severity="LOW", file="a", claim="b")  # scenario missing


@pytest.mark.unit
def test_extra_key_rejected():
    with pytest.raises(ValidationError):
        ReviewFinding(**_finding(note="x"))


@pytest.mark.unit
@pytest.mark.parametrize("severity,expected", [
    ("HIGH", "block_ship"),
    ("MEDIUM", "pr_body_note"),
    ("LOW", "log"),
])
def test_disposition_for_all_severities(severity, expected):
    assert disposition_for(severity) == expected


@pytest.mark.unit
def test_unrecognized_severity_fails_loud():
    with pytest.raises(ReviewError):
        disposition_for("CRITICAL")


@pytest.mark.unit
def test_lens_catalog_nonempty_and_refute_framed():
    assert REVIEW_LENSES
    for lens in REVIEW_LENSES:
        assert lens.name
        assert REFUTE_FRAMING in lens.text


@pytest.mark.unit
def test_reviewer_prompt_composes_all_lenses():
    prompt = compose_reviewer_prompt("b45", "loom/b45")
    assert REFUTE_FRAMING in prompt
    for lens in REVIEW_LENSES:
        assert lens.name in prompt
