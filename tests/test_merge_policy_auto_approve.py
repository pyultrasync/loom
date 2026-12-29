"""deterministic-merge-policy-hold-resume (a) — SIMULATION E11 (an auto approval policy
passes the gate straight through, still logged) over the B1 merge-policy consult:
with approval_mode 'auto' an ineligible operator_gate-tier decision is self-approved
at consult time — the TRUE ineligible decision stays in the audit bundle, exactly one
typed merge_policy_auto_approved event fires, and NO external mirror write happens.
With approval_mode 'plane' the decision stays ineligible, whatever the instance setting."""
import json

import pytest

from loom.config import reset_config
from loom.core.events import event_merge_policy_auto_approved
from loom.core.graph import _consult_merge_policy
from loom.ship.merge_policy import TIER_OPERATOR_GATE

pytestmark = pytest.mark.unit


# Ineligible bundle shape (verbatim from tests/test_ship_merge_policy.py):
# gate2 passed but no review/battery/diff sections -> decide() falls to
# operator_gate with eligible False.
_INELIGIBLE = {
    "schema_version": 1,
    "gate2": {"passed": True, "checks": [{"id": "boundary", "status": "passed"}]},
}


@pytest.fixture(autouse=True)
def _reset_cfg():
    reset_config()
    yield
    reset_config()


def _workspace(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "evidence.json").write_text(json.dumps(_INELIGIBLE))
    return ws


def test_auto_approve_marks_eligible_and_emits(tmp_path):
    """SIMULATION E11: approval mode 'auto' self-approves the operator_gate tier at
    consult time — returned decision eligible, ONE typed event, audit bundle keeps
    the true ineligible decision (no mirror write, no pause)."""
    ws = _workspace(tmp_path)
    recorded: list[tuple[str, dict]] = []

    decision = _consult_merge_policy(
        str(ws), None, approval_mode="auto",
        emit=lambda kind, detail: recorded.append((kind, detail)))

    assert decision is not None
    assert decision.eligible is True
    assert decision.tier == TIER_OPERATOR_GATE
    assert len(recorded) == 1
    kind, detail = recorded[0]
    assert kind == event_merge_policy_auto_approved
    assert detail["tier"] == TIER_OPERATOR_GATE
    # The audit bundle keeps the TRUE (ineligible) decision — only the in-memory
    # return is marked eligible; nothing external was written or paused.
    bundle = json.loads((ws / "evidence.json").read_text())
    assert bundle["merge_decision"]["eligible"] is False
    assert bundle["merge_decision"]["tier"] == TIER_OPERATOR_GATE


def test_no_auto_approve_under_plane(tmp_path, monkeypatch):
    """SIMULATION E11 inverse: approval mode 'plane' — the branch never fires even on an
    auto instance; the returned decision stays ineligible and no event is emitted."""
    ws = _workspace(tmp_path)
    monkeypatch.setenv("SHIP_APPROVAL", "auto")
    reset_config()
    recorded: list[tuple[str, dict]] = []

    decision = _consult_merge_policy(
        str(ws), None, approval_mode="plane",
        emit=lambda kind, detail: recorded.append((kind, detail)))

    assert decision is not None
    assert decision.eligible is False
    assert decision.tier == TIER_OPERATOR_GATE
    assert recorded == []
