"""test-run-state-dir-isolation: the suite's default state dir resolves outside the checkout.

SIMULATION matrix E14: every in-process entrypoint resolving its state dir / event
ledger by default lands in the per-session tmp state dir, never the checkout's
work/state, while a test's own state setting still wins.
"""
import json
from pathlib import Path

import pytest

from loom import liveness
from loom.config import config, reset_config
from loom.core.events import EventLedger, event_deploy_restart_refused_completion_attempt
from tests.conftest import TEST_STATE_SETTING

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[1]
_CHECKOUT_DEFAULT = _ROOT / "work" / "state"


def _inside_checkout(p):
    return p.resolve().is_relative_to(_ROOT.resolve())


def test_resolved_state_dir_is_outside_checkout(loom_test_state_dir):
    """SIMULATION matrix E14: the default-resolved state dir is the session tmp dir."""
    state_dir = Path(config().graph_checkpoint_path).parent
    assert state_dir == loom_test_state_dir
    assert state_dir.resolve() != _CHECKOUT_DEFAULT.resolve()
    assert not _inside_checkout(state_dir)
    assert not _inside_checkout(state_dir / "events.jsonl")
    assert liveness._state_dir() == loom_test_state_dir


def test_in_process_entrypoint_ledger_write_lands_in_test_state_dir(monkeypatch, loom_test_state_dir):
    """SIMULATION matrix E14: a default-routed ledger append lands in the session tmp dir."""
    monkeypatch.setenv("COMPLETION_ATTEMPT_BLOCKS_RESTART", "true")
    reset_config()
    marker = loom_test_state_dir / liveness.COMPLETION_ATTEMPTS_DIR / "state-dir-isolation.json"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({
        "program_id": "state-dir-isolation",
        "ts": 1000.0,
        "outcome": liveness.COMPLETION_ATTEMPT_DISPATCHED,
    }))
    try:
        reason = liveness.completion_guard_check(now=lambda: 1001.0)
    finally:
        marker.unlink(missing_ok=True)
    assert reason != liveness.COMPLETION_GUARD_IDLE
    rows = [
        r for r in EventLedger(loom_test_state_dir / "events.jsonl").read()
        if r["kind"] == event_deploy_restart_refused_completion_attempt
        and r["run_id"] == liveness.SELF_DEPLOY_RUN_ID
    ]
    assert any(
        a["program_id"] == "state-dir-isolation"
        for r in rows
        for a in r["detail"]["attempts"]
    )


def test_own_state_setting_still_wins(monkeypatch, tmp_path):
    """SIMULATION matrix E14: a test's own state setting overrides the suite pin."""
    monkeypatch.setenv(TEST_STATE_SETTING, str(tmp_path / "own" / "checkpoints.sqlite"))
    reset_config()
    assert Path(config().graph_checkpoint_path).parent == tmp_path / "own"
