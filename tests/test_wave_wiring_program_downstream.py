"""wave-wiring-excuse-downstream-program-nodes — a foundation symbol consumed only by
a DOWNSTREAM PROGRAM node (typed RunBrief.program_downstream) clears the wave wiring
gate and emits event_wiring_excused_by_downstream_program_node; an empty downstream
field is still refused byte-identically. SIMULATION: wave-gate-orphan-refuse-ship."""
from pathlib import Path

import pytest
from sqlmodel import Session

import loom.core.graph as G
from loom.core.contracts import PlanContract, WiringConsumer
from loom.core.events import (
    EventLedger,
    event_wiring_excused_by_downstream_program_node,
)
from loom.core.graph import GraphDeps, _wave_ship, _wiring_refusal
from loom.storage import Run, RunStatus, init_db, make_engine

pytestmark = pytest.mark.unit

ENTRY = {"loom/server/app.py": "def main():\n    return 1\n"}


def _write(root: Path, files: dict) -> str:
    for rel, src in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(src)
    return str(root)


def test_downstream_program_node_spares_and_emits(tmp_path):
    """A foundation symbol whose consumer is a downstream PROGRAM node passes the
    gate and emits the typed excuse event naming the symbol + node id."""
    events = []
    root = _write(tmp_path, {**ENTRY, "loom/orphan.py": "class Orphan:\n    pass\n"})
    plan = PlanContract(slug="found", title="t", objective="o",
                        allowed_files=["loom/orphan.py"],
                        wiring_consumers=[WiringConsumer(symbol="Orphan",
                                                         inventory_tag="node-D")])
    assert _wiring_refusal(
        ["loom/orphan.py"], root, plan, "found",
        program_nodes=frozenset({"node-D"}),
        emit=lambda sym, nodes: events.append((sym, nodes))) is None
    assert events == [("Orphan", ("node-D",))]


def test_empty_downstream_field_still_refuses(tmp_path):
    """Regression: an empty program_nodes field (leaf node / no program) refuses the
    bare orphan exactly as PR #366 — no excuse event."""
    events = []
    root = _write(tmp_path, {**ENTRY, "loom/orphan.py": "class Orphan:\n    pass\n"})
    plan = PlanContract(slug="found", title="t", objective="o",
                        allowed_files=["loom/orphan.py"])
    r = _wiring_refusal(["loom/orphan.py"], root, plan, "found",
                        program_nodes=frozenset(),
                        emit=lambda sym, nodes: events.append(sym))
    assert r is not None and r.reason == "orphan_unexcused"
    assert events == []


def _seed(engine):
    with Session(engine) as session:
        session.add(Run(run_id="r1", user_id="u1", need="build",
                        repo_url="/local", status=RunStatus.running))
        session.commit()


class _PlaneStub:
    def create_comment(self, pid, iid, html):
        pass


def test_wave_ship_emits_downstream_excuse_event(tmp_path, monkeypatch):
    """_wave_ship threads RunBrief.program_downstream into the gate: the orphan is
    excused, the plan ships, and the typed event literal is written to the ledger."""
    wt_path = str(tmp_path / "wt")
    _write(Path(wt_path), {**ENTRY, "loom/orphan.py": "class Orphan:\n    pass\n"})
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    _seed(engine)
    push_calls = []
    transitions = []
    monkeypatch.setattr(G, "_issue_state_name", lambda deps, pid, iid: "Approved")
    monkeypatch.setattr(
        G, "_pl_transition",
        lambda deps, pid, iid, frm, to: transitions.append((iid, frm, to)))
    monkeypatch.setattr(
        G, "_diff_changed_files", lambda path, base, head: ["loom/orphan.py"])
    ledger = EventLedger(tmp_path / "events.jsonl", now=lambda: 0.0)
    state = {
        "waves": [["p1"]], "wave_index": 0, "failed_plans": [], "shipped": [],
        "program_id": "prog",
        "brief": {"program": "prog", "use_cases": [],
                  "program_downstream": [{"node_id": "node-D", "issue_id": "node-D"}]},
        "plane_refs": {"p1": {"project_id": "P", "issue_id": "I"}},
        "plan_contracts": {"p1": PlanContract(
            slug="p1", title="t", objective="o", allowed_files=["loom/orphan.py"],
            wiring_consumers=[WiringConsumer(symbol="Orphan",
                                             inventory_tag="node-D")]).model_dump()},
        "worktree_paths": {"p1": {"path": wt_path, "branch": "impl/p1",
                                 "mode": "worktree", "lease_id": "L1"}},
        "base_shas": {"p1": "base"}, "commit_shas": {"p1": "head"},
        "run_id": "r1", "user_id": "u1", "repo_url": "/local",
    }
    deps = GraphDeps(
        plane=_PlaneStub(), engine=engine, run_agent=lambda *a, **k: None,
        push=lambda lease, url, token, **kw: push_calls.append((lease, url)),
        run_gate2=lambda workspace, contract: (0, ""),
        ship_token=lambda u: "", integrate_local=lambda *a: None,
        sleep=lambda s: None, monotonic=lambda: 0.0, now=lambda: 0.0,
        ledger=ledger)
    result = _wave_ship(deps, state)
    kinds = [(e["kind"], e["detail"]) for e in ledger.read()]
    assert (event_wiring_excused_by_downstream_program_node,
            {"symbol": "Orphan", "downstream_nodes": ["node-D"],
             "program_id": "prog"}) in kinds
    assert result["shipped"] == ["p1"]
    assert result["failed_plans"] == []
    assert len(push_calls) == 1
    assert ("I", "Approved", "Shipped") in transitions
