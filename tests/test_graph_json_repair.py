"""Hermetic unit tests for the b41 JSON-repair wiring inside _parse_roadmap.

Verifies prose-prefix repair, EOF-truncation repair, must-NOT-repair (no JSON),
repaired-but-invalid-contract, and clean-first-parse regression.
SIMULATION: E7 (malformed contract JSON — fail-loud).
"""
import pytest

from loom.core.contracts import ContractError, RoadmapContract
from loom.core.graph import _parse_roadmap
from loom.core.transports import AgentResult, TokenUsage

pytestmark = pytest.mark.unit


def _r(text: str) -> AgentResult:
    return AgentResult(text=text, usage=TokenUsage(input_tokens=1, output_tokens=1))


def test_prose_prefixed_roadmap_repaired():
    """SIMULATION E7: prose prefix before the JSON object is stripped by repair."""
    text = 'Sure, here is the roadmap:\n{"need": "n", "plans": []}'
    result = _parse_roadmap(_r(text))
    assert result.need == "n"


def test_eof_truncated_roadmap_repaired():
    """SIMULATION E7: EOF-truncated input is closed by the balanced extractor."""
    text = '{"need": "n", "plans": ['
    result = _parse_roadmap(_r(text))
    assert result.need == "n"
    assert result.plans == []


def test_no_json_still_fails_loud():
    """SIMULATION E7 must-NOT-repair: no JSON object → ContractError unchanged."""
    text = "the model refused: no JSON object here"
    with pytest.raises(ContractError):
        _parse_roadmap(_r(text))


def test_repaired_but_invalid_still_fails_loud():
    """Repair yields balanced JSON that fails RoadmapContract validation → ContractError."""
    text = 'here: {"wrong": 1}'
    with pytest.raises(ContractError):
        _parse_roadmap(_r(text))


def test_clean_first_parse_unchanged():
    """Clean JSON goes through the first parse; repair path is never entered."""
    text = RoadmapContract(need="n", plans=[]).model_dump_json()
    result = _parse_roadmap(_r(text))
    assert result.need == "n"
