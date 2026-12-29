"""per-project-approval-policy: RunBrief.approval_policy threading + the
_resolve_ship_approval decision point (typed event on the project hit, byte-identical
global fallback when unset). SIMULATION E11 (ship-approval gate)."""
import pytest

import loom.core.graph as G
from loom.config import reset_config
from loom.core.events import event_ship_approval_policy_resolved
from loom.plan.contracts import RunBrief, approval_policy_of

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _cfg():
    reset_config()
    yield
    reset_config()


def test_run_brief_carries_approval_policy():
    assert RunBrief(program="p", approval_policy="auto").model_dump()["approval_policy"] == "auto"
    assert RunBrief(program="p").model_dump()["approval_policy"] is None


def test_approval_policy_of_reads_config_answers():
    assert approval_policy_of({"approval_policy": "plane"}) == "plane"
    assert approval_policy_of({}) is None
    assert approval_policy_of({"approval_policy": "  "}) is None


def test_resolve_ship_approval_project_hit_emits_event():
    emitted: list[tuple[str, dict]] = []
    result = G._resolve_ship_approval(
        {"run_id": "r1", "brief": {"approval_policy": "auto"}},
        lambda k, d: emitted.append((k, d)),
    )
    assert result == "auto"
    assert len(emitted) == 1
    assert emitted[0][0] == event_ship_approval_policy_resolved
    assert emitted[0][1] == {"source": "project", "policy": "auto"}


def test_two_projects_take_different_ship_paths():
    emitted: list[tuple[str, dict]] = []
    auto = G._resolve_ship_approval(
        {"run_id": "ra", "brief": {"approval_policy": "auto"}},
        lambda k, d: emitted.append((k, d)),
    )
    assert auto == "auto"
    plane = G._resolve_ship_approval(
        {"run_id": "rp", "brief": {"approval_policy": "plane"}},
        lambda k, d: emitted.append((k, d)),
    )
    assert plane == "plane"
    assert auto != plane


def test_resolve_ship_approval_unset_is_global_no_event():
    def resolve(state: dict) -> tuple[str, list[tuple[str, dict]]]:
        emitted: list[tuple[str, dict]] = []
        return G._resolve_ship_approval(state, lambda k, d: emitted.append((k, d))), emitted

    for state in ({"run_id": "r2"}, {"run_id": "r3", "brief": {}}):
        result, emitted = resolve(state)
        assert emitted == []
        assert result == G.config().ship_approval
