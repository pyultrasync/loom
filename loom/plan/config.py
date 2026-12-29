"""§6.3 planning config loader (PROGRAM-PLANNER-SPEC.md §6.3).

Config-first elicitation: the interviewer reads plan-config.yaml FIRST and asks
the operator ONLY questions not answered there. This module is the typed source
of truth for those standing answers — a committed plan-config.yaml at repo root
parsed into a validated ``PlanningConfig``. Like every loom config surface it is
tolerant of a missing/empty file (documented defaults, mirroring
``loom.ui.settings.load_registry``) and loud on malformed input (a typed
``PlanConfigError``, never a raw traceback).

Not an env-var surface: plan-config.yaml is a committed config RESOURCE
(cataloged in catalog.yaml, cross-noted in env-registry.yaml), never read via
os.environ — no override framework here (§6.3 is config-first, sibling slices own
the pipeline).
"""

from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, ValidationError

#: plan-config.yaml lives at repo root (loom/plan/config.py -> parents[2] == root).
_CONFIG_PATH = Path(__file__).parents[2] / "plan-config.yaml"


class PlanConfigError(ValueError):
	"""plan-config.yaml exists but is malformed — a non-mapping document or an
	unknown/invalid key. Raised deliberately so callers see a typed failure, never
	a bare yaml/pydantic traceback (§6.3 degenerate-case doctrine)."""


class PlanningConfig(BaseModel):
	"""The five §6.3 standing answers. ``extra='forbid'`` (the loom.plan.contracts
	convention) turns an unknown key into a loud, typed failure rather than a
	silently dropped field. Only ``paid_models`` is typed by the spec (bool); the
	other four are categorical standing answers (str)."""

	model_config = ConfigDict(extra="forbid")

	paid_models: bool = False
	budget_envelope: str = "standard"
	risk_tier: str = "balanced"
	deadline_class: str = "normal"
	open_model_policy: str = "prefer-open"


def load_plan_config(path=None) -> PlanningConfig:
	"""Load plan-config.yaml into a validated ``PlanningConfig``.

	Degenerate cases each produce a deliberate, typed outcome (never a raw
	traceback):

	- missing file  -> ``PlanningConfig()`` (documented defaults; config-first)
	- empty file    -> ``PlanningConfig()`` (yaml.safe_load -> None)
	- non-mapping   -> ``PlanConfigError``
	- unknown key   -> ``PlanConfigError`` (wrapped pydantic ValidationError)
	"""
	p = Path(path or _CONFIG_PATH)
	if not p.exists():
		return PlanningConfig()
	raw = yaml.safe_load(p.read_text())
	if raw is None:
		return PlanningConfig()
	if not isinstance(raw, dict):
		raise PlanConfigError(
			f"plan-config.yaml must be a mapping, got {type(raw).__name__}"
		)
	try:
		return PlanningConfig(**raw)
	except ValidationError as e:
		raise PlanConfigError(f"plan-config.yaml is invalid: {e}") from e
