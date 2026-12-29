"""derive-declarations-from-program-downstream -- a SINGLE-PLAN run whose RunBrief
carries program_downstream nodes gains one wiring-consumer declaration per new
production module tagged with each downstream node, excusing the previously-orphaned
foundation symbol at the wave wiring gate; ad-hoc / empty-downstream runs stay
byte-identical. SIMULATION: wave-gate-orphan-refuse-ship."""
import pytest

from loom.core.contracts import PlanContract
from loom.core.events import (
    EventLedger,
    event_wiring_consumers_derived_from_dag,
    event_wiring_consumers_derived_from_program_downstream,
)
from loom.core.graph import (
    GraphDeps,
    _derive_program_downstream_consumers,
    _schedule,
    _wiring_refusal,
)

pytestmark = pytest.mark.unit

ENTRY = {"loom/server/app.py": "def main():\n    return 1\n"}


def _repo(tmp_path, files):
    for rel, src in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(src)
    return str(tmp_path)


def _brief(*node_ids):
    return {"program": "prog", "use_cases": [],
            "program_downstream": [{"node_id": n, "issue_id": n} for n in node_ids]}


def test_pure_helper_tags_each_module_with_each_node():
    found = PlanContract(slug="found", title="t", objective="o",
                         allowed_files=["loom/shared.py", "tests/test_x.py"])
    derived = _derive_program_downstream_consumers(
        [found], frozenset({"node-D", "node-E"}))
    assert {(c.symbol, c.inventory_tag) for c in derived["found"]} == {
        ("loom/shared.py", "node-D"), ("loom/shared.py", "node-E")}


def test_pure_helper_empty_nodes_is_noop():
    found = PlanContract(slug="found", title="t", objective="o",
                         allowed_files=["loom/shared.py"])
    assert _derive_program_downstream_consumers([found], frozenset()) == {}


def test_schedule_single_plan_derives_and_emits_event(tmp_path):
    """A single-plan program run whose brief carries program_downstream gains one
    declaration per production module tagged with the downstream node, and emits the
    typed derivation event."""
    found = PlanContract(slug="found", title="t", objective="o",
                         allowed_files=["loom/shared.py"])
    ledger = EventLedger(tmp_path / "events.jsonl", now=lambda: 0.0)
    deps = GraphDeps(plane=None, engine=None, run_agent=lambda *a, **k: None,
                     ledger=ledger)
    state = {"run_id": "r1", "program_id": "P", "brief": _brief("node-D"),
            "plan_contracts": {"found": found.model_dump()}}
    out = _schedule(deps, state)
    got = PlanContract.model_validate(out["plan_contracts"]["found"])
    assert ("loom/shared.py", "node-D") in {
        (c.symbol, c.inventory_tag) for c in got.wiring_consumers}
    kinds = [e["kind"] for e in ledger.read()]
    assert event_wiring_consumers_derived_from_program_downstream in kinds
    assert event_wiring_consumers_derived_from_dag not in kinds


def test_derived_declaration_excuses_orphan_at_gate(tmp_path):
    """The program-downstream-derived declaration spares the previously-orphaned
    foundation symbol; the bare plan is still refused."""
    root = _repo(tmp_path, {**ENTRY, "loom/shared.py": "class Shared:\n    pass\n"})
    found = PlanContract(slug="found", title="t", objective="o",
                         allowed_files=["loom/shared.py"])
    found.wiring_consumers = _derive_program_downstream_consumers(
        [found], frozenset({"node-D"}))["found"]
    assert _wiring_refusal(["loom/shared.py"], root, found, "found",
                           program_nodes=frozenset({"node-D"})) is None
    bare = PlanContract(slug="found", title="t", objective="o",
                        allowed_files=["loom/shared.py"])
    r = _wiring_refusal(["loom/shared.py"], root, bare, "found",
                        program_nodes=frozenset({"node-D"}))
    assert r is not None and r.reason == "orphan_unexcused"


def test_ad_hoc_and_empty_downstream_byte_identical(tmp_path):
    """Regression-lock: a non-program run and a program run with empty
    program_downstream both leave wiring_consumers empty and emit no derivation event."""
    found = PlanContract(slug="found", title="t", objective="o",
                         allowed_files=["loom/shared.py"])
    ledger = EventLedger(tmp_path / "events.jsonl", now=lambda: 0.0)
    deps = GraphDeps(plane=None, engine=None, run_agent=lambda *a, **k: None,
                     ledger=ledger)
    base = {"run_id": "r1", "plan_contracts": {"found": found.model_dump()}}
    out_adhoc = _schedule(deps, dict(base))
    assert PlanContract.model_validate(
        out_adhoc["plan_contracts"]["found"]).wiring_consumers == []
    out_empty = _schedule(deps, {**base, "program_id": "P", "brief": _brief()})
    assert PlanContract.model_validate(
        out_empty["plan_contracts"]["found"]).wiring_consumers == []
    assert event_wiring_consumers_derived_from_program_downstream not in [
        e["kind"] for e in ledger.read()]
