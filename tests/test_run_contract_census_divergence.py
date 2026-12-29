"""run-contract-census-divergence-event -- graph _schedule emits ONE typed
run_contract_census_diverged event when the run's contract file list differs (as a set)
from the node census on its RunBrief; equal / reordered / absent census emits nothing,
and the schedule outcome is unchanged. SIMULATION: E-RCCD-1 (widened -> one event),
E-RCCD-2 (equal/reordered -> none), E-RCCD-3 (no census -> none)."""
import pytest

from loom.config import reset_config
from loom.core.contracts import PlanContract
from loom.core.events import EventLedger, event_run_contract_census_diverged
from loom.core.graph import GraphDeps, _census_divergence, _schedule

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _seed_switch_off(monkeypatch):
    """Pin RUN_CONTRACT_SEED_FROM_CENSUS off: these cases observe the model-scoped contract
    against the census before any seeding (the switch is default-on)."""
    monkeypatch.setenv("RUN_CONTRACT_SEED_FROM_CENSUS", "false")
    reset_config()
    yield
    reset_config()


def _deps(tmp_path):
    ledger = EventLedger(tmp_path / "events.jsonl", now=lambda: 0.0)
    deps = GraphDeps(plane=None, engine=None, run_agent=lambda *a, **k: None,
                     ledger=ledger)
    return deps, ledger


def _state(census, allowed):
    return {"run_id": "r1", "program_id": "P",
            "brief": {"program": "prog", "use_cases": [],
                      "declared_file_census": [{"path": p, "mode": m} for p, m in census]},
            "plan_contracts": {"p1": PlanContract(
                slug="p1", title="t", objective="o", allowed_files=allowed).model_dump()}}


def _events(ledger):
    return [e for e in ledger.read() if e["kind"] == event_run_contract_census_diverged]


WIDENED_CENSUS = [("loom/a.py", "modify"), ("tests/test_a.py", "create")]
WIDENED_ALLOWED = ["loom/a.py", "tests/test_a.py", "loom/extra.py"]


def test_widened_contract_emits_exactly_one_event(tmp_path):
    """E-RCCD-1: a contract wider than the census emits one event naming the added file."""
    deps, ledger = _deps(tmp_path)
    _schedule(deps, _state(WIDENED_CENSUS, list(WIDENED_ALLOWED)))
    evs = _events(ledger)
    assert len(evs) == 1
    assert evs[0]["detail"]["added_files"] == ["loom/extra.py"]
    assert evs[0]["detail"]["dropped_files"] == []
    assert evs[0]["detail"]["program_id"] == "P"
    assert evs[0]["run_id"] == "r1"


def test_matching_set_in_different_order_emits_none(tmp_path):
    """E-RCCD-2: the same set in a different order is not a divergence."""
    deps, ledger = _deps(tmp_path)
    _schedule(deps, _state([("tests/test_a.py", "modify"), ("loom/a.py", "modify")],
                           ["loom/a.py", "tests/test_a.py"]))
    assert _events(ledger) == []


def test_no_census_emits_none(tmp_path):
    """E-RCCD-3: a node with no census row emits nothing from _schedule."""
    deps, ledger = _deps(tmp_path)
    _schedule(deps, _state([], ["loom/a.py"]))
    assert _events(ledger) == []


def test_narrowed_contract_reports_dropped(tmp_path):
    """E-RCCD-1: a contract narrower than the census reports the dropped file."""
    deps, ledger = _deps(tmp_path)
    _schedule(deps, _state([("loom/a.py", "modify"), ("loom/b.py", "create")],
                           ["loom/a.py"]))
    evs = _events(ledger)
    assert len(evs) == 1
    assert evs[0]["detail"]["added_files"] == []
    assert evs[0]["detail"]["dropped_files"] == ["loom/b.py"]


def test_read_only_census_entry_is_not_dropped():
    """E-RCCD-2: read-or-exists census entries never count as dropped."""
    plan = PlanContract(slug="p1", title="t", objective="o", allowed_files=["loom/a.py"])
    assert _census_divergence([plan], [
        {"path": "loom/a.py", "mode": "modify"},
        {"path": "loom/ref.py", "mode": "read-or-exists"}]) is None


def test_dot_slash_prefix_normalized():
    """E-RCCD-2: a './' prefix normalizes to the same path."""
    plan = PlanContract(slug="p1", title="t", objective="o", allowed_files=["./loom/a.py"])
    assert _census_divergence([plan], [{"path": "loom/a.py", "mode": "modify"}]) is None


def test_schedule_output_unchanged_by_divergence(tmp_path):
    """E-RCCD-1: divergence is observation only -- waves and allowed_files are unchanged."""
    deps, _ledger = _deps(tmp_path)
    out = _schedule(deps, _state(WIDENED_CENSUS, list(WIDENED_ALLOWED)))
    assert out["waves"] == [["p1"]]
    assert out["plan_contracts"]["p1"]["allowed_files"] == WIDENED_ALLOWED
