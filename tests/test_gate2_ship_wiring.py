"""SIMULATION: B22 (Layer 2 wired into _wave_ship; SECOND-GATE-SPEC §2)"""
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlmodel import Session

import loom.core.graph as G
from loom.core.contracts import PlanContract
from loom.core.graph import GraphDeps, _default_run_gate2, _wave_ship
from loom.storage import Run, RunStatus, init_db, make_engine

pytestmark = pytest.mark.unit


def _seed_run(engine) -> None:
    with Session(engine) as session:
        session.add(
            Run(run_id="r1", user_id="u1", need="build",
                repo_url="https://x/y", status=RunStatus.running)
        )
        session.commit()


def _base_state(tmp_path: Path) -> dict:
    return {
        "waves": [["p1"]],
        "wave_index": 0,
        "failed_plans": [],
        "shipped": [],
        "plane_refs": {"p1": {"project_id": "P", "issue_id": "I"}},
        "plan_contracts": {
            "p1": PlanContract(
                slug="p1", title="t", objective="o", allowed_files=["a.py"]
            ).model_dump()
        },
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


def test_gate2_pass_ships_unchanged(tmp_path, monkeypatch):
    """Gate2 exit 0: push called, Approved→Shipped transition, plan in shipped."""
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    _seed_run(engine)

    push_calls: list = []
    gate2_calls: list[tuple] = []
    transitions: list[tuple] = []

    monkeypatch.setattr(G, "_issue_state_name", lambda deps, pid, iid: "Approved")
    monkeypatch.setattr(
        G, "_pl_transition",
        lambda deps, pid, iid, frm, to: transitions.append((iid, frm, to)),
    )

    class _Plane:
        def create_comment(self, pid, iid, html):
            pass

    deps = GraphDeps(
        plane=_Plane(),
        engine=engine,
        run_agent=lambda *a, **k: None,
        push=lambda lease, url, token, **kw: push_calls.append((lease, url)),
        run_gate2=lambda workspace, contract: gate2_calls.append((workspace, contract)) or (0, "gate2: pass"),
        ship_token=lambda u: "",
        integrate_local=lambda *a: None,
        sleep=lambda s: None,
        monotonic=lambda: 0.0,
        now=lambda: 0.0,
    )

    result = _wave_ship(deps, _base_state(tmp_path))

    assert len(gate2_calls) == 1
    ws, contract = gate2_calls[0]
    assert ws == str(tmp_path / "wt")
    assert "base_sha" in contract
    assert "allowed_files" in contract
    assert "forbidden_files" in contract

    assert len(push_calls) == 1
    assert result["shipped"] == ["p1"]
    assert ("I", "Approved", "Shipped") in transitions


def test_gate2_nonzero_blocks_and_skips_push(tmp_path, monkeypatch):
    """Gate2 non-zero exit: Approved→Blocked, no push, plan in failed_plans, comment has report."""
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    _seed_run(engine)

    push_calls: list = []
    transitions: list[tuple] = []
    comments: list[tuple] = []

    monkeypatch.setattr(G, "_issue_state_name", lambda deps, pid, iid: "Approved")
    monkeypatch.setattr(
        G, "_pl_transition",
        lambda deps, pid, iid, frm, to: transitions.append((iid, frm, to)),
    )

    class _Plane:
        def create_comment(self, pid, iid, html):
            comments.append((pid, iid, html))

    deps = GraphDeps(
        plane=_Plane(),
        engine=engine,
        run_agent=lambda *a, **k: None,
        push=lambda lease, url, token, **kw: push_calls.append((lease, url)),
        run_gate2=lambda workspace, contract: (3, "gate2: BOUNDARY violation"),
        ship_token=lambda u: "",
        integrate_local=lambda *a: None,
        sleep=lambda s: None,
        monotonic=lambda: 0.0,
        now=lambda: 0.0,
    )

    result = _wave_ship(deps, _base_state(tmp_path))

    assert len(push_calls) == 0
    assert result["failed_plans"] == ["p1"]
    assert result["shipped"] == []
    assert ("I", "Approved", "Blocked") in transitions
    assert any("gate2: BOUNDARY violation" in comment for _, _, comment in comments)


def test_default_run_gate2_invokes_module_entry():
    """_default_run_gate2 writes a temp JSON, spawns the right argv, cleans up the file."""
    captured: dict = {}

    def fake_run(argv, **kwargs):
        captured["argv"] = list(argv)
        with open(argv[-1]) as fh:
            captured["contract"] = json.load(fh)
        return SimpleNamespace(returncode=0, stdout="ok")

    contract = {"base_sha": "b", "allowed_files": ["a.py"], "forbidden_files": []}
    result = _default_run_gate2("/ws", contract, run=fake_run)

    assert result == (0, "ok")
    argv = captured["argv"]
    assert argv == [sys.executable, "-m", "loom.gate2", "/ws", argv[-1]]
    assert captured["contract"] == contract
    assert not Path(argv[-1]).exists()
