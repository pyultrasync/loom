"""B49b slice 2 — §6.3 config-first planning config loader (PROGRAM-PLANNER-SPEC.md §6.3).

SIMULATION nearest matrix row: scenario 5 (program/wave composition) — the
config-first standing answers the interviewer reads before elicitation. Hermetic:
in-tmpdir yaml files plus the committed plan-config.yaml, no network, no Plane.
"""

from __future__ import annotations

import pytest

from loom.plan.config import PlanConfigError, PlanningConfig, load_plan_config

pytestmark = pytest.mark.unit


def test_committed_defaults_load():
	"""The committed plan-config.yaml parses into the five typed defaults."""
	cfg = load_plan_config()
	assert isinstance(cfg, PlanningConfig)
	assert cfg.paid_models is False
	assert cfg.budget_envelope == "standard"
	assert cfg.risk_tier == "balanced"
	assert cfg.deadline_class == "normal"
	assert cfg.open_model_policy == "prefer-open"


def test_missing_file_returns_defaults(tmp_path):
	"""An absent file falls back to documented defaults, never a traceback."""
	cfg = load_plan_config(tmp_path / "nope.yaml")
	assert cfg == PlanningConfig()


def test_empty_file_returns_defaults(tmp_path):
	"""An empty file (safe_load -> None) yields defaults."""
	p = tmp_path / "plan-config.yaml"
	p.write_text("")
	assert load_plan_config(p) == PlanningConfig()


def test_valid_overrides_parse(tmp_path):
	"""Explicit values override defaults; unset fields keep their default."""
	p = tmp_path / "plan-config.yaml"
	p.write_text("paid_models: true\nrisk_tier: high\n")
	cfg = load_plan_config(p)
	assert cfg.paid_models is True
	assert cfg.risk_tier == "high"
	assert cfg.budget_envelope == "standard"


def test_unknown_key_raises_plan_config_error(tmp_path):
	"""extra='forbid' turns an unknown key into a typed PlanConfigError."""
	p = tmp_path / "plan-config.yaml"
	p.write_text("paid_models: false\nmystery_key: 1\n")
	with pytest.raises(PlanConfigError):
		load_plan_config(p)


def test_non_mapping_raises_plan_config_error(tmp_path):
	"""A non-mapping document is a deliberate typed failure, not a raw traceback."""
	p = tmp_path / "plan-config.yaml"
	p.write_text("- just\n- a\n- list\n")
	with pytest.raises(PlanConfigError):
		load_plan_config(p)
