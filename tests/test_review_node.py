"""B45 reviewer node: fresh-context refutation through an injectable transport
seam. Fake transport only — no model, CLI, subprocess, or network. Covers clean
pass, each severity, malformed/non-schema output (raises loud), the evidence-free
reject, is_error, fenced recovery, and the no-side-effect contract. SIMULATION:
Red-review round-trip reviewer node.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from loom.core.contracts import PlanContract
from loom.core.review import ReviewError, ReviewFinding
from loom.core.review_node import parse_findings, review_wave
from loom.core.transports import AgentResult, TokenUsage
from loom.workspace.isolation import Workspace


def _contract() -> PlanContract:
    return PlanContract(slug="b45", title="t", objective="o", allowed_files=["loom/x.py"])


def _workspace() -> Workspace:
    return Workspace(path=Path("/tmp/ws"), branch="loom/b45", mode="worktree", lease_id="L1")


def _fake_transport(text: str, *, is_error: bool = False):
    calls: list[dict] = []

    def _t(workspace, prompt, *, model, **kw):
        calls.append({"workspace": workspace, "prompt": prompt, "model": model})
        return AgentResult(text=text, usage=TokenUsage(), is_error=is_error)

    _t.calls = calls
    return _t


def _finding(**over) -> dict:
    base = {"severity": "HIGH", "file": "loom/x.py", "claim": "c", "scenario": "s"}
    base.update(over)
    return base


@pytest.mark.unit
def test_clean_pass_returns_zero_findings():
    t = _fake_transport(json.dumps({"findings": []}))
    assert review_wave("diff", _contract(), _workspace(), transport=t) == []


@pytest.mark.unit
@pytest.mark.parametrize("severity", ["HIGH", "MEDIUM", "LOW"])
def test_finding_at_each_severity_parses(severity):
    t = _fake_transport(json.dumps({"findings": [_finding(severity=severity)]}))
    findings = review_wave("diff", _contract(), _workspace(), transport=t)
    assert [f.severity for f in findings] == [severity]
    assert isinstance(findings[0], ReviewFinding)


@pytest.mark.unit
@pytest.mark.parametrize("bad", [
    "",                                              # empty reply
    "no findings, this diff looks great to me",      # prose-only
    json.dumps({"findings": [{"severity": "HIGH", "file": "a"}]}),  # missing keys
    json.dumps({"findings": [{"severity": "CRITICAL", "file": "a",
                              "claim": "c", "scenario": "s"}]}),     # bad severity
    json.dumps({"findings": [_finding(note="x")]}),  # extra key
])
def test_malformed_output_raises_loud(bad):
    t = _fake_transport(bad)
    with pytest.raises(ReviewError):
        review_wave("diff", _contract(), _workspace(), transport=t)


@pytest.mark.unit
@pytest.mark.parametrize("field", ["file", "claim", "scenario"])
def test_evidence_free_finding_rejected(field):
    t = _fake_transport(json.dumps({"findings": [_finding(**{field: "   "})]}))
    with pytest.raises(ReviewError):
        review_wave("diff", _contract(), _workspace(), transport=t)


@pytest.mark.unit
def test_is_error_result_raises():
    t = _fake_transport(json.dumps({"findings": []}), is_error=True)
    with pytest.raises(ReviewError):
        review_wave("diff", _contract(), _workspace(), transport=t)


@pytest.mark.unit
def test_fenced_output_recovered_via_repair():
    t = _fake_transport('```json\n{"findings": []}\n```')
    assert review_wave("diff", _contract(), _workspace(), transport=t) == []


@pytest.mark.unit
def test_node_is_pure_single_transport_call_prompt_carries_diff_contract_lenses():
    t = _fake_transport(json.dumps({"findings": []}))
    out = review_wave("MY_DIFF_MARKER", _contract(), _workspace(), transport=t)
    assert out == []
    assert len(t.calls) == 1                       # exactly one seam call, nothing else
    prompt = t.calls[0]["prompt"]
    assert "MY_DIFF_MARKER" in prompt              # diff embedded
    assert "REFUTE the diff against the contract" in prompt  # lens framing
    assert "b45" in prompt                         # contract of record


@pytest.mark.unit
def test_parse_findings_direct_helper():
    r = AgentResult(text=json.dumps({"findings": [_finding()]}), usage=TokenUsage())
    assert parse_findings(r)[0].claim == "c"
