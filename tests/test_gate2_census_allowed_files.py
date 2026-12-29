"""SIMULATION: B22 (census-create-entries-in-allowed-files: create-mode census paths admitted to BOUNDARY)"""
import pytest
from sqlmodel import Session

import loom.core.graph as G
from loom.config import reset_config
from loom.core.contracts import PlanContract, census_write_paths
from loom.core.events import EventLedger, event_gate2_boundary_census_dropped
from loom.core.graph import GraphDeps, _wave_ship
from loom.gate2 import EXIT_BOUNDARY
from loom.plan.contracts import FileCensusEntry
from loom.storage import Run, RunStatus, init_db, make_engine

pytestmark = pytest.mark.unit


def _seed_run(engine) -> None:
    with Session(engine) as session:
        session.add(
            Run(run_id="r1", user_id="u1", need="build",
                repo_url="https://x/y", status=RunStatus.running)
        )
        session.commit()


def _base_state(tmp_path, plan_contract: PlanContract | None = None) -> dict:
    if plan_contract is None:
        plan_contract = PlanContract(
            slug="p1", title="t", objective="o", allowed_files=[]
        )
    return {
        "waves": [["p1"]],
        "wave_index": 0,
        "failed_plans": [],
        "shipped": [],
        "plane_refs": {"p1": {"project_id": "P", "issue_id": "I"}},
        "plan_contracts": {"p1": plan_contract.model_dump()},
        "worktree_paths": {
            "p1": {
                "path": str(tmp_path / "wt"),
                "branch": "impl/p1",
                "mode": "worktree",
                "lease_id": "L1",
            }
        },
        "base_shas": {"p1": "base"},
        "commit_shas": {"p1": "head"},
        "run_id": "r1",
        "user_id": "u1",
        "repo_url": "/local",
    }


def test_census_write_paths_includes_create_mode_nonexistent():
    """SIMULATION B22 — census_write_paths includes create-mode paths unconditionally"""
    result = census_write_paths([
        FileCensusEntry(path="tests/test_docs_parity.py", mode="create"),
        FileCensusEntry(path="README.md", mode="read-or-exists"),
    ])
    assert result == ["tests/test_docs_parity.py"]

    deduped = census_write_paths([
        FileCensusEntry(path="x.py", mode="create"),
        FileCensusEntry(path="x.py", mode="create"),
    ])
    assert deduped == ["x.py"]


def test_boundary_allowed_unions_create_census_and_passes(tmp_path, monkeypatch):
    """SIMULATION B22 — node-7a6b42f4 reproduction: create-mode census entry admitted to boundary"""
    # Boundary-only scope: pin the default-on named-deliverable guard off.
    monkeypatch.setenv("NAMED_DELIVERABLE_GUARD", "false")
    reset_config()
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    _seed_run(engine)

    captured_contracts: list[dict] = []
    transitions: list[tuple] = []

    monkeypatch.setattr(G, "_issue_state_name", lambda deps, pid, iid: "Approved")
    monkeypatch.setattr(
        G, "_pl_transition",
        lambda deps, pid, iid, frm, to: transitions.append((iid, frm, to)),
    )

    plan = PlanContract(
        slug="p1", title="t", objective="o",
        allowed_files=[],
        file_census=[FileCensusEntry(path="tests/test_docs_parity.py", mode="create")],
    )

    class _Plane:
        def create_comment(self, pid, iid, html):
            pass

    deps = GraphDeps(
        plane=_Plane(),
        engine=engine,
        run_agent=lambda *a, **k: None,
        push=lambda lease, url, token, **kw: None,
        run_gate2=lambda workspace, contract: captured_contracts.append(contract) or (0, "pass"),
        ship_token=lambda u: "",
        integrate_local=lambda *a: None,
        head_sha=lambda _: "sha",
        commit_workspace=lambda *a: True,
        sleep=lambda _: None,
        monotonic=lambda: 0.0,
        now=lambda: 0.0,
    )

    result = _wave_ship(deps, _base_state(tmp_path, plan))

    assert len(captured_contracts) == 1
    assert "tests/test_docs_parity.py" in captured_contracts[0]["allowed_files"]
    assert result["shipped"] == ["p1"]


def test_boundary_refusal_emits_dropped_census_diagnostic(tmp_path, monkeypatch):
    """SIMULATION B22 — read-or-exists census entry produces dropped-entry diagnostic on BOUNDARY refusal"""
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    _seed_run(engine)

    transitions: list[tuple] = []

    monkeypatch.setattr(G, "_issue_state_name", lambda deps, pid, iid: "Approved")
    monkeypatch.setattr(
        G, "_pl_transition",
        lambda deps, pid, iid, frm, to: transitions.append((iid, frm, to)),
    )

    plan = PlanContract(
        slug="p1", title="t", objective="o",
        allowed_files=[],
        file_census=[FileCensusEntry(path="README.md", mode="read-or-exists")],
    )

    class _Plane:
        def create_comment(self, pid, iid, html):
            pass

    ledger = EventLedger(tmp_path / "events.jsonl")

    deps = GraphDeps(
        plane=_Plane(),
        engine=engine,
        run_agent=lambda *a, **k: None,
        push=lambda lease, url, token, **kw: None,
        run_gate2=lambda workspace, contract: (EXIT_BOUNDARY, "gate2: BOUNDARY violation"),
        ship_token=lambda u: "",
        integrate_local=lambda *a: None,
        head_sha=lambda _: "sha",
        commit_workspace=lambda *a: True,
        ledger=ledger,
        sleep=lambda _: None,
        monotonic=lambda: 0.0,
        now=lambda: 0.0,
    )

    result = _wave_ship(deps, _base_state(tmp_path, plan))

    records = ledger.read()
    dropped_records = [r for r in records if r["kind"] == event_gate2_boundary_census_dropped]
    assert len(dropped_records) == 1
    dropped = dropped_records[0]["detail"]["dropped_census"]
    assert len(dropped) == 1
    assert dropped[0]["path"] == "README.md"
    assert dropped[0]["mode"] == "read-or-exists"
    assert "non-write" in dropped[0]["reason"]
    assert "p1" in result["failed_plans"]


def test_non_census_edit_not_weakened(tmp_path, monkeypatch):
    """SIMULATION B22 — read-or-exists census entry is NOT granted to boundary allowed_files"""
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    _seed_run(engine)

    captured_contracts: list[dict] = []
    transitions: list[tuple] = []

    monkeypatch.setattr(G, "_issue_state_name", lambda deps, pid, iid: "Approved")
    monkeypatch.setattr(
        G, "_pl_transition",
        lambda deps, pid, iid, frm, to: transitions.append((iid, frm, to)),
    )

    plan = PlanContract(
        slug="p1", title="t", objective="o",
        allowed_files=["a.py"],
        file_census=[FileCensusEntry(path="b.py", mode="read-or-exists")],
    )

    class _Plane:
        def create_comment(self, pid, iid, html):
            pass

    deps = GraphDeps(
        plane=_Plane(),
        engine=engine,
        run_agent=lambda *a, **k: None,
        push=lambda lease, url, token, **kw: None,
        run_gate2=lambda workspace, contract: captured_contracts.append(contract) or (0, "pass"),
        ship_token=lambda u: "",
        integrate_local=lambda *a: None,
        head_sha=lambda _: "sha",
        commit_workspace=lambda *a: True,
        sleep=lambda _: None,
        monotonic=lambda: 0.0,
        now=lambda: 0.0,
    )

    _wave_ship(deps, _base_state(tmp_path, plan))

    assert len(captured_contracts) == 1
    assert captured_contracts[0]["allowed_files"] == ["a.py"]
    assert "b.py" not in captured_contracts[0]["allowed_files"]
