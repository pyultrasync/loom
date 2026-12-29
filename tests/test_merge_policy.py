"""B1 merge-policy tier derivation.

Pure decision over the gate2 evidence bundle: auto-merge only when all four
conditions hold; every single disqualifier and every degenerate bundle shape falls
to the operator gate. Hermetic — no I/O, no fakes."""

import pytest

from loom.ship.merge_policy import (
    TIER_AUTO_MERGE,
    TIER_OPERATOR_GATE,
    MergePolicyError,
    TierConfig,
    decide,
    load_tier_config,
)


def _green_bundle():
    return {
        "gate2": {"passed": True, "checks": [
            {"id": "boundary", "status": "passed"},
            {"id": "promised_tests", "status": "passed"},
            {"id": "runaway", "status": "passed"}]},
        "review": {"findings": []},
        "battery": {"regressed": False},
        "diff": {"delta_lines": 0, "docs_test_only": True},
    }


@pytest.mark.unit
def test_all_green_is_auto_merge_eligible():
    d = decide(_green_bundle(), TierConfig())
    assert d.tier == TIER_AUTO_MERGE
    assert d.eligible is True
    assert all(c.passed for c in d.rationale)


@pytest.mark.unit
def test_failed_check_flips_to_operator_gate():
    b = _green_bundle()
    b["gate2"]["passed"] = False
    b["gate2"]["checks"][0]["status"] = "failed"
    d = decide(b, TierConfig())
    assert d.tier == TIER_OPERATOR_GATE
    assert d.eligible is False
    assert any(c.name == "checks" and not c.passed for c in d.rationale)


@pytest.mark.unit
def test_high_reviewer_finding_flips_to_operator_gate():
    b = _green_bundle()
    b["review"]["findings"] = [{"severity": "HIGH", "file": "x.py",
                                "claim": "c", "scenario": "s"}]
    d = decide(b, TierConfig())
    assert d.tier == TIER_OPERATOR_GATE
    assert any(c.name == "reviewer" and not c.passed for c in d.rationale)


@pytest.mark.unit
def test_medium_reviewer_finding_stays_eligible():
    b = _green_bundle()
    b["review"]["findings"] = [{"severity": "MEDIUM"}]
    assert decide(b, TierConfig()).eligible is True


@pytest.mark.unit
def test_battery_regression_flips_to_operator_gate():
    b = _green_bundle()
    b["battery"]["regressed"] = True
    d = decide(b, TierConfig())
    assert d.tier == TIER_OPERATOR_GATE
    assert any(c.name == "battery" and not c.passed for c in d.rationale)


@pytest.mark.unit
def test_delta_over_ceiling_flips_to_operator_gate():
    b = _green_bundle()
    b["diff"]["delta_lines"] = 10
    d = decide(b, TierConfig(ceiling_lines=5, require_docs_test_only=False))
    assert d.tier == TIER_OPERATOR_GATE
    assert any(c.name == "delta" and not c.passed for c in d.rationale)


@pytest.mark.unit
def test_non_docs_test_diff_blocked_by_conservative_default():
    b = _green_bundle()
    b["diff"] = {"delta_lines": 0, "docs_test_only": False}
    assert decide(b, TierConfig()).tier == TIER_OPERATOR_GATE


@pytest.mark.unit
def test_larger_delta_eligible_under_permissive_tier():
    b = _green_bundle()
    b["diff"] = {"delta_lines": 120, "docs_test_only": False}
    d = decide(b, TierConfig(ceiling_lines=200, require_docs_test_only=False))
    assert d.tier == TIER_AUTO_MERGE
    assert d.eligible is True


@pytest.mark.unit
@pytest.mark.parametrize("mutate", [
    lambda b: b.pop("gate2"),
    lambda b: b.pop("review"),
    lambda b: b.pop("battery"),
    lambda b: b.pop("diff"),
    lambda b: b.__setitem__("gate2", {}),
    lambda b: b.__setitem__("review", {"findings": "nope"}),
    lambda b: b.__setitem__("diff", {"delta_lines": "big"}),
    lambda b: b.__setitem__("battery", {"regressed": None}),
    lambda b: b["gate2"].__setitem__("passed", "true"),
])
def test_degenerate_bundle_never_auto_merges(mutate):
    b = _green_bundle()
    mutate(b)
    d = decide(b, TierConfig(ceiling_lines=500, require_docs_test_only=False))
    assert d.tier == TIER_OPERATOR_GATE
    assert d.eligible is False


@pytest.mark.unit
def test_empty_bundle_is_operator_gate():
    d = decide({}, TierConfig())
    assert d.tier == TIER_OPERATOR_GATE
    assert d.eligible is False


@pytest.mark.unit
def test_load_tier_config_none_is_conservative_default():
    cfg = load_tier_config(None)
    assert cfg.ceiling_lines == 0
    assert cfg.require_docs_test_only is True


@pytest.mark.unit
def test_load_tier_config_reads_declared_mapping():
    cfg = load_tier_config({"ceiling_lines": 200, "require_docs_test_only": False})
    assert cfg.ceiling_lines == 200
    assert cfg.require_docs_test_only is False


@pytest.mark.unit
def test_load_tier_config_rejects_unknown_key():
    with pytest.raises(MergePolicyError):
        load_tier_config({"bogus": 1})


@pytest.mark.unit
def test_load_tier_config_rejects_non_mapping():
    with pytest.raises(MergePolicyError):
        load_tier_config([1, 2])
