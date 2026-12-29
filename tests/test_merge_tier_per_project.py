"""merge-policy-tier-per-project: per-project merge TierConfig resolution + typed
event. SIMULATION S1 (...->ship / operator-gate)."""
import pytest

import loom.core.graph as G
from loom.config import reset_config
from loom.core.events import event_merge_policy_tier_resolved
from loom.plan.contracts import RunBrief, risk_tier_of
from loom.ship.merge_policy import (
    TIER_SOURCE_CONFIG_ANSWERS,
    TIER_SOURCE_DEFAULT,
    TIER_SOURCE_LOOM_CONFIG,
    TierConfig,
    resolve_tier_config,
)

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _cfg():
    reset_config()
    yield
    reset_config()


def test_brief_tier_wins_and_aliases_map():
    cfg, source, name = resolve_tier_config("high", "balanced")
    assert (source, name) == (TIER_SOURCE_CONFIG_ANSWERS, "aggressive")
    assert cfg.ceiling_lines == 800 and cfg.require_docs_test_only is False


def test_falls_back_to_loom_config_when_brief_absent():
    cfg, source, name = resolve_tier_config(None, "balanced")
    assert (source, name) == (TIER_SOURCE_LOOM_CONFIG, "balanced")
    assert cfg.ceiling_lines == 200


def test_both_absent_is_conservative_default():
    cfg, source, name = resolve_tier_config(None, None)
    assert (source, name, cfg.ceiling_lines) == (TIER_SOURCE_DEFAULT, None, 0)


def test_unknown_tier_name_is_typed_default_carrying_name():
    cfg, source, name = resolve_tier_config("wild", None)
    assert (source, name) == (TIER_SOURCE_DEFAULT, "wild")
    assert cfg == TierConfig()


def test_low_alias_is_conservative():
    cfg, _s, name = resolve_tier_config("low", None)
    assert name == "conservative" and cfg.ceiling_lines == 0


def test_run_brief_carries_risk_tier():
    assert RunBrief(program="p", risk_tier="high").model_dump()["risk_tier"] == "high"
    assert RunBrief(program="p").model_dump()["risk_tier"] is None


def test_risk_tier_of_reads_config_answers():
    assert risk_tier_of({"risk_tier": " High "}) == "High"
    assert risk_tier_of({}) is None
    assert risk_tier_of({"risk_tier": ""}) is None


def _capture():
    events = []
    return events, (lambda kind, detail: events.append((kind, detail)))


def test_inert_when_knob_off(monkeypatch):
    monkeypatch.setenv("MERGE_POLICY", "enforce")
    monkeypatch.delenv("MERGE_GATE_DETERMINISTIC", raising=False)
    reset_config()
    events, emit = _capture()
    assert G._resolve_merge_tier({"brief": {"risk_tier": "high"}}, emit) == TierConfig()
    assert events == []


def test_inert_when_not_enforce(monkeypatch):
    monkeypatch.setenv("MERGE_GATE_DETERMINISTIC", "true")
    monkeypatch.setenv("MERGE_POLICY", "off")
    reset_config()
    events, emit = _capture()
    assert G._resolve_merge_tier({"brief": {"risk_tier": "high"}}, emit) == TierConfig()
    assert events == []


def test_resolves_and_emits_config_answers_source(monkeypatch):
    monkeypatch.setenv("MERGE_GATE_DETERMINISTIC", "true")
    monkeypatch.setenv("MERGE_POLICY", "enforce")
    reset_config()
    events, emit = _capture()
    cfg = G._resolve_merge_tier({"brief": {"risk_tier": "high"}}, emit)
    assert cfg.ceiling_lines == 800
    assert len(events) == 1
    kind, detail = events[0]
    assert kind == event_merge_policy_tier_resolved
    assert detail["source"] == TIER_SOURCE_CONFIG_ANSWERS
    assert detail["risk_tier"] == "aggressive"


def test_falls_back_to_loom_config_source(monkeypatch):
    monkeypatch.setenv("MERGE_GATE_DETERMINISTIC", "true")
    monkeypatch.setenv("MERGE_POLICY", "enforce")
    reset_config()
    events, emit = _capture()
    # no brief risk_tier -> committed plan-config.yaml risk_tier (repo default 'balanced')
    cfg = G._resolve_merge_tier({"brief": {}}, emit)
    assert events[0][1]["source"] == TIER_SOURCE_LOOM_CONFIG
    assert cfg.ceiling_lines == 200
