"""loom.ship.merge_policy — pure, deterministic merge-tier derivation (B1).

Consumes the gate2 evidence bundle (loom.gate2.evidence.build_bundle) plus a
per-project TierConfig and derives a merge tier. Auto-merge is eligible ONLY when
ALL four conditions hold; ANY other combination — including a missing or malformed
bundle field — resolves to the operator gate (fail-safe, never auto-merge).

Pure: no I/O, no subprocess, no clock. Reviewer severity is the loom.core.review
taxonomy (\"HIGH\"/\"MEDIUM\"/\"LOW\"). The eligible-path field names
(review.findings[].severity, battery.regressed, diff.delta_lines,
diff.docs_test_only) are the consumer contract the sibling ship-path plan
(b1p2-ship-path-automerge) populates on evidence.json; absent today, so real
bundles fall to the operator gate until that plan ships.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, ValidationError

#: The two merge tiers. Exact string values (never a heuristic).
TIER_AUTO_MERGE = "auto_merge"
TIER_OPERATOR_GATE = "operator_gate"

#: Reviewer severity that blocks auto-merge (loom.core.review.Severity).
_BLOCKING_SEVERITY = "HIGH"


class MergePolicyError(ValueError):
    """A TierConfig mapping was malformed (non-mapping or unknown key). Raised
    deliberately so callers see a typed failure, never a bare pydantic traceback
    (mirrors loom.plan.config.PlanConfigError)."""


class TierConfig(BaseModel):
    """Per-project merge-tier configuration. ``extra='forbid'`` (the loom config
    convention) turns an unknown key into a loud, typed failure. Defaults are the
    conservative posture: auto-merge only a docs/test-only diff of zero net lines."""

    model_config = ConfigDict(extra="forbid")

    ceiling_lines: int = 0
    require_docs_test_only: bool = True


class Condition(BaseModel):
    """One evaluated eligibility condition and its verdict (machine-readable)."""

    model_config = ConfigDict(extra="forbid")

    name: str
    passed: bool
    detail: str


class MergeDecision(BaseModel):
    """Typed merge-policy decision: the derived tier, the eligibility boolean, and
    the per-condition rationale (which inputs were evaluated and which passed)."""

    model_config = ConfigDict(extra="forbid")

    tier: str
    eligible: bool
    rationale: list[Condition]


def load_tier_config(mapping=None) -> TierConfig:
    """Build a TierConfig from a per-project mapping. ``None`` (the project declared
    nothing) -> conservative default; a non-mapping or unknown key ->
    MergePolicyError. Mirrors loom.plan.config.load_plan_config semantics."""
    if mapping is None:
        return TierConfig()
    if not isinstance(mapping, dict):
        raise MergePolicyError(
            f"tier config must be a mapping, got {type(mapping).__name__}")
    try:
        return TierConfig(**mapping)
    except ValidationError as e:
        raise MergePolicyError(f"tier config is invalid: {e}") from e


def _checks_passed(bundle: dict) -> Condition:
    gate2 = bundle.get("gate2")
    if not isinstance(gate2, dict) or gate2.get("passed") is not True:
        return Condition(name="checks", passed=False, detail="gate2.passed is not True")
    checks = gate2.get("checks")
    if not isinstance(checks, list) or not checks:
        return Condition(name="checks", passed=False, detail="gate2.checks absent or empty")
    failed = [c for c in checks
              if not isinstance(c, dict) or c.get("status") != "passed"]
    if failed:
        return Condition(name="checks", passed=False, detail="a gate2 check did not pass")
    return Condition(name="checks", passed=True, detail="every gate2 check passed")


def _no_high_findings(bundle: dict) -> Condition:
    review = bundle.get("review")
    if not isinstance(review, dict):
        return Condition(name="reviewer", passed=False, detail="review field absent")
    findings = review.get("findings")
    if not isinstance(findings, list):
        return Condition(name="reviewer", passed=False, detail="review.findings absent")
    highs = [f for f in findings
             if isinstance(f, dict) and f.get("severity") == _BLOCKING_SEVERITY]
    if highs:
        return Condition(name="reviewer", passed=False,
                         detail=f"{len(highs)} HIGH reviewer finding(s)")
    return Condition(name="reviewer", passed=True, detail="zero HIGH reviewer findings")


def _battery_non_regression(bundle: dict) -> Condition:
    battery = bundle.get("battery")
    if not isinstance(battery, dict) or battery.get("regressed") is not False:
        return Condition(name="battery", passed=False,
                         detail="battery.regressed is not False")
    return Condition(name="battery", passed=True, detail="battery did not regress")


def _delta_under_ceiling(bundle: dict, config: TierConfig) -> Condition:
    diff = bundle.get("diff")
    if not isinstance(diff, dict):
        return Condition(name="delta", passed=False, detail="diff field absent")
    delta = diff.get("delta_lines")
    if not isinstance(delta, int) or isinstance(delta, bool):
        return Condition(name="delta", passed=False, detail="diff.delta_lines absent or non-int")
    if delta > config.ceiling_lines:
        return Condition(name="delta", passed=False,
                         detail=f"delta {delta} exceeds ceiling {config.ceiling_lines}")
    if config.require_docs_test_only and diff.get("docs_test_only") is not True:
        return Condition(name="delta", passed=False, detail="diff is not docs/test-only")
    return Condition(name="delta", passed=True,
                     detail=f"delta {delta} within ceiling {config.ceiling_lines}")


def decide(bundle: dict, config: TierConfig) -> MergeDecision:
    """Derive the merge tier from an evidence ``bundle`` and per-project ``config``.

    Auto-merge is eligible ONLY when all four conditions pass: every gate2 check
    passed, zero HIGH reviewer findings, no battery regression, and the diff delta
    is within the tier ceiling (and docs/test-only when the config requires it).
    Any absent or malformed field fails its condition, so the tier falls to the
    operator gate — never auto-merge. Pure: no I/O, no clock."""
    bundle = bundle if isinstance(bundle, dict) else {}
    rationale = [
        _checks_passed(bundle),
        _no_high_findings(bundle),
        _battery_non_regression(bundle),
        _delta_under_ceiling(bundle, config),
    ]
    eligible = all(c.passed for c in rationale)
    tier = TIER_AUTO_MERGE if eligible else TIER_OPERATOR_GATE
    return MergeDecision(tier=tier, eligible=eligible, rationale=rationale)


#: Named risk tiers -> TierConfig. `conservative` is the pre-existing default posture.
RISK_TIERS: dict[str, TierConfig] = {
    "conservative": TierConfig(ceiling_lines=0, require_docs_test_only=True),
    "balanced": TierConfig(ceiling_lines=200, require_docs_test_only=False),
    "aggressive": TierConfig(ceiling_lines=800, require_docs_test_only=False),
}
#: Brief risk-appetite vocabulary (config_answers.risk_tier == low/medium/high in
#: every real brief) mapped onto the tier names.
RISK_TIER_ALIASES: dict[str, str] = {
    "low": "conservative", "medium": "balanced", "high": "aggressive",
}

TIER_SOURCE_CONFIG_ANSWERS = "config_answers"
TIER_SOURCE_LOOM_CONFIG = "loom_config"
TIER_SOURCE_DEFAULT = "default"


def resolve_tier_config(brief_risk_tier: str | None,
                        loom_config_risk_tier: str | None,
                        ) -> tuple[TierConfig, str, str | None]:
    """Per-project TierConfig from the brief's config_answers ``risk_tier`` when
    set, else loom's plan-config.yaml ``risk_tier``, else the conservative default.
    Returns (config, source, risk_tier_name|None). An unknown tier name resolves to
    the default with source ``default`` carrying the offending name (never a silent
    fallback -- the caller ledgers the triple). Pure: no I/O."""
    for source, name in ((TIER_SOURCE_CONFIG_ANSWERS, brief_risk_tier),
                         (TIER_SOURCE_LOOM_CONFIG, loom_config_risk_tier)):
        name = (name or "").strip().lower()
        if not name:
            continue
        name = RISK_TIER_ALIASES.get(name, name)
        if name in RISK_TIERS:
            return RISK_TIERS[name], source, name
        return TierConfig(), TIER_SOURCE_DEFAULT, name
    return TierConfig(), TIER_SOURCE_DEFAULT, None
