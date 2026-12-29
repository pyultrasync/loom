"""Config doctrine: every default .env-overridable; cache reset seam for tests."""

import pytest

from loom import config as config_mod

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _fresh_config():
    config_mod.reset_config()
    yield
    config_mod.reset_config()


def test_defaults(monkeypatch):
    for var in ("ISOLATION", "SHIP_APPROVAL", "PLANE_BASE_URL", "MAX_PARALLEL_AGENTS"):
        monkeypatch.delenv(var, raising=False)
    cfg = config_mod.config()
    assert cfg.isolation == "worktree"
    assert cfg.ship_approval == "plane"
    assert cfg.plane_base_url == "http://localhost:8091"
    assert cfg.max_parallel_agents == 2
    assert cfg.per_user_max_parallel == 1


def test_env_overrides(monkeypatch):
    monkeypatch.setenv("ISOLATION", "clone")
    monkeypatch.setenv("MAX_PARALLEL_AGENTS", "7")
    monkeypatch.setenv("PLANE_BASE_URL", "http://plane.example:9999")
    config_mod.reset_config()
    cfg = config_mod.config()
    assert cfg.isolation == "clone"
    assert cfg.max_parallel_agents == 7
    assert cfg.plane_base_url == "http://plane.example:9999"


def test_config_is_cached_until_reset(monkeypatch):
    cfg1 = config_mod.config()
    monkeypatch.setenv("MAX_PARALLEL_AGENTS", "9")
    assert config_mod.config() is cfg1  # cached — env change invisible
    config_mod.reset_config()
    assert config_mod.config().max_parallel_agents == 9


def test_battery_verify_timeout_default_and_override(monkeypatch):
    """battery-verify-timeout-typed-knob: default is 900.0; BATTERY_VERIFY_TIMEOUT_SEC
    overrides it (float knob, .env-overridable). SIMULATION: battery-verify-timeout-typed-knob."""
    assert config_mod.config().battery_verify_timeout_sec == 900.0
    monkeypatch.setenv("BATTERY_VERIFY_TIMEOUT_SEC", "42.5")
    config_mod.reset_config()
    assert config_mod.config().battery_verify_timeout_sec == 42.5


_ROLE_MODEL_DEFAULTS = {
    "vp_model": ("VP_MODEL", "claude-fable-5-2"),
    "pm_model": ("PM_MODEL", "claude-opus-5-5"),
    "planner_model": ("PLANNER_MODEL", "claude-sonnet-5-5"),
    "implementer_model": ("IMPLEMENTER_MODEL", "claude-sonnet-5-5"),
    "reviewer_model": ("REVIEWER_MODEL", "claude-haiku-5-5"),
    "reviewer_escalation_model": ("REVIEWER_ESCALATION_MODEL", "claude-opus-5-5"),
}
_CURRENT_GEN = frozenset({"claude-fable-5-2", "claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"})
_PREVIOUS_GEN = frozenset({"claude-fable-5", "claude-opus-4-8", "claude-sonnet-4-6", "claude-haiku-4-5"})


def test_role_model_defaults_are_current_generation(monkeypatch):
    """Every role-model default is the current-generation id of its tier.
    SIMULATION: role-model-defaults-current-generation."""
    for env, _ in _ROLE_MODEL_DEFAULTS.values():
        monkeypatch.delenv(env, raising=False)
    config_mod.reset_config()
    cfg = config_mod.config()
    for attr, (_env, want) in _ROLE_MODEL_DEFAULTS.items():
        got = getattr(cfg, attr)
        assert got == want
        assert got in _CURRENT_GEN
        assert got not in _PREVIOUS_GEN


def test_role_model_env_override_wins(monkeypatch):
    """An operator-set env value wins over every role-model default.
    SIMULATION: role-model-defaults-current-generation."""
    for attr, (env, _) in _ROLE_MODEL_DEFAULTS.items():
        monkeypatch.setenv(env, f"operator-{attr}")
    config_mod.reset_config()
    cfg = config_mod.config()
    for attr in _ROLE_MODEL_DEFAULTS:
        assert getattr(cfg, attr) == f"operator-{attr}"


def test_role_model_registry_defaults_match_config(monkeypatch):
    """env-registry.yaml defaults equal the config.py role-model defaults.
    SIMULATION: role-model-defaults-current-generation."""
    from pathlib import Path

    import yaml

    knobs = yaml.safe_load((Path(__file__).resolve().parents[1] / "env-registry.yaml").read_text())["knobs"]
    for env, _ in _ROLE_MODEL_DEFAULTS.values():
        monkeypatch.delenv(env, raising=False)
    config_mod.reset_config()
    for attr, (env, want) in _ROLE_MODEL_DEFAULTS.items():
        assert knobs[env]["default"] == want == getattr(config_mod.config(), attr)
