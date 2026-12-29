"""SIMULATION E14: env-registry.yaml declares every setting loom/config.py reads.

The read set is derived by the config doctor's own AST census (never a hand list), so a
new unregistered read fails here loudly instead of silently widening the gap.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from loom.config import Config
from loom.core.config_doctor import (
    B55_UNDECLARED_READER,
    config_env_reads,
    registry_knobs,
    undeclared_reader_report,
)

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[1]

ADDED = (
    "MERGE_POLICY",
    "RUN_BUDGET_TOKENS",
    "CTX_BUDGET_VP",
    "CTX_BUDGET_IMPLEMENTER",
    "CTX_BUDGET_REVIEWER",
    "RESOURCE_RETRY_COOLDOWN_SEC",
    "RESOURCE_MAX_HOLD_SEC",
    "PARK_VERIFY_MAX_ATTEMPTS",
    "PARK_VERIFY_RETRY_COOLDOWN_SEC",
    "GC_AGE_SEC",
    "EVENTS_KEEP_DAYS",
    "GC_CLEANUP_MAX_ATTEMPTS",
    "PLANNING_CHECKPOINT_RESUME",
    "PLANNING_DETERMINISTIC_FINAL_REPAIR",
    "PLANNING_CHECKOUT_VIEW",
    "PLANNING_CHECKOUT_FF_GUARD",
    "PLANNING_CHECKOUT_LOCK_RESYNC",
    "REQUEUE_SIGNATURE_DECLINE",
    "GATE_COMPLETION_ON_MARKED_SCENARIOS",
    "BATTERY_EMIT_SCENARIO_TESTS",
    "NAMED_DELIVERABLE_GUARD",
    "TERMINAL_STATUS_FROM_OUTCOME",
    "RECONCILER_SUBSTRATE_REPAUSE",
    "PROGRAM_SCENARIO_REGRESSION_HALT",
    "RECONCILER_PAUSED_REFS_REPORT",
    "BOOT_SWITCH_REPORT",
    "RECONCILER_QUIET_RUN_EVENT",
    "LOCAL_BOARD_PROGRAM_NODES_HOLD",
)


def test_undeclared_reader_report_empty_on_repo():
    """E14: the repo's doctor report names no read-but-undeclared setting."""
    assert undeclared_reader_report(_ROOT) == []


def test_every_config_read_declared_with_type_default_purpose():
    """E14: every setting config.py reads is declared with purpose, type and default."""
    reads = config_env_reads(_ROOT / "loom" / "config.py")
    knobs = registry_knobs(_ROOT / "env-registry.yaml")
    assert reads
    for name in sorted(reads):
        assert name in knobs
        assert {"purpose", "type", "default"} <= set(knobs[name] or {})


def test_new_unregistered_read_fails(tmp_path):
    """E14: a new config.py read absent from the registry surfaces by name."""
    (tmp_path / "loom").mkdir()
    config_text = (_ROOT / "loom" / "config.py").read_text()
    (tmp_path / "loom" / "config.py").write_text(
        config_text + '\n_GAP = _env("REGISTRY_GAP_PROBE", "x")\n'
    )
    (tmp_path / "env-registry.yaml").write_text((_ROOT / "env-registry.yaml").read_text())
    assert undeclared_reader_report(tmp_path) == [f"{B55_UNDECLARED_READER}: REGISTRY_GAP_PROBE"]


@pytest.mark.parametrize("name", ADDED)
def test_added_default_matches_config_fallback(name):
    """E14: each newly declared registry default equals Config()'s code fallback."""
    knobs = registry_knobs(_ROOT / "env-registry.yaml")
    assert knobs[name]["default"] == getattr(Config(), name.lower())
