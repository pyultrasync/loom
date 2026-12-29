"""B1 ship consults merge-policy.

Production-assembly over _wave_ship: gate2 has written evidence.json into the run
workspace; ship consults the tier once, appends the decision to that bundle (audit of
record), and under MERGE_POLICY=enforce pauses an ineligible plan to the existing
operator gate. SIMULATION S1 (...->ship) / operator-gate pause."""
import json

import pytest
from sqlmodel import Session

import loom.core.graph as G
from loom.config import config, reset_config
from loom.core.contracts import PlanContract
from loom.core.graph import GraphDeps, _wave_ship
from loom.storage import Run, RunStatus, init_db, make_engine

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _reset_cfg(monkeypatch):
    monkeypatch.setenv("SHIP_EVIDENCE_POPULATE", "false")
    reset_config()
    yield
    reset_config()


def _seed_run(engine):
    with Session(engine) as session:
        session.add(Run(run_id="r1", user_id="u1", need="b",
                        repo_url="/local", status=RunStatus.running))
        session.commit()


def _state(tmp_path):
    return {
        "waves": [["p1"]], "wave_index": 0, "failed_plans": [], "shipped": [],
        "plane_refs": {"p1": {"project_id": "P", "issue_id": "I"}},
        "plan_contracts": {"p1": PlanContract(
            slug="p1", title="t", objective="o", allowed_files=["a.py"]).model_dump()},
        "worktree_paths": {"p1": {"path": str(tmp_path / "wt"), "branch": "impl/p1",
                                  "mode": "worktree", "lease_id": "L1"}},
        "base_shas": {"p1": "base"}, "commit_shas": {"p1": "head"},
        "run_id": "r1", "user_id": "u1", "repo_url": "/local",
    }


def _write_evidence(tmp_path, bundle):
    wt = tmp_path / "wt"
    wt.mkdir(parents=True, exist_ok=True)
    (wt / "evidence.json").write_text(json.dumps(bundle))


_ELIGIBLE = {
    "schema_version": 1,
    "gate2": {"passed": True, "checks": [{"id": "boundary", "status": "passed"}]},
    "review": {"findings": []},
    "battery": {"regressed": False},
    "diff": {"delta_lines": 0, "docs_test_only": True},
}
_INELIGIBLE = {
    "schema_version": 1,
    "gate2": {"passed": True, "checks": [{"id": "boundary", "status": "passed"}]},
}


def _deps(engine, **over):
    class _Plane:
        def create_comment(self, pid, iid, html):
            pass
    base = {
        "plane": _Plane(), "engine": engine, "run_agent": lambda *a, **k: None,
        "push": lambda *a, **k: None,
        "run_gate2": lambda ws, c: (0, "gate2: pass"),
        "ship_token": lambda u: "", "integrate_local": lambda *a: None,
        "sleep": lambda s: None, "monotonic": lambda: 0.0, "now": lambda: 0.0,
    }
    base.update(over)
    return GraphDeps(**base)


def _patch_pl(monkeypatch, transitions):
    monkeypatch.setattr(G, "_issue_state_name", lambda d, p, i: "Approved")
    monkeypatch.setattr(G, "_pl_transition",
                        lambda d, p, i, f, t: transitions.append((i, f, t)))


def test_eligible_bundle_auto_merges_and_appends_record(tmp_path, monkeypatch):
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    _seed_run(engine)
    _write_evidence(tmp_path, _ELIGIBLE)
    monkeypatch.delenv("MERGE_POLICY", raising=False)
    reset_config()
    transitions, integ = [], []
    _patch_pl(monkeypatch, transitions)
    deps = _deps(engine, integrate_local=lambda *a: integ.append(a))
    result = _wave_ship(deps, _state(tmp_path))
    assert result["shipped"] == ["p1"]
    assert ("I", "Approved", "Shipped") in transitions
    assert len(integ) == 1
    bundle = json.loads((tmp_path / "wt" / "evidence.json").read_text())
    assert bundle["merge_decision"]["tier"] == "auto_merge"
    assert bundle["merge_decision"]["eligible"] is True
    assert isinstance(bundle["merge_decision"]["rationale"], list)


def test_ineligible_bundle_pauses_under_enforce(tmp_path, monkeypatch):
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    _seed_run(engine)
    _write_evidence(tmp_path, _INELIGIBLE)
    monkeypatch.setenv("MERGE_POLICY", "enforce")
    reset_config()
    transitions, pushes = [], []
    _patch_pl(monkeypatch, transitions)
    deps = _deps(engine, push=lambda *a, **k: pushes.append(a))
    with pytest.raises(G.ResourceUnavailableError):
        _wave_ship(deps, _state(tmp_path))
    assert pushes == []
    assert ("I", "Approved", "Blocked") in transitions
    with Session(engine) as s:
        assert "I" in (s.get(Run, "r1").pause_state or {})
    bundle = json.loads((tmp_path / "wt" / "evidence.json").read_text())
    assert bundle["merge_decision"]["eligible"] is False


def test_ineligible_explicit_off_ships_and_appends(tmp_path, monkeypatch):
    """SIMULATION S1: explicit MERGE_POLICY=off keeps the pre-flip ship path (tier consulted, no hold, merges)."""
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    _seed_run(engine)
    _write_evidence(tmp_path, _INELIGIBLE)
    monkeypatch.setenv("MERGE_POLICY", "off")
    reset_config()
    transitions, integ = [], []
    _patch_pl(monkeypatch, transitions)
    deps = _deps(engine, integrate_local=lambda *a: integ.append(a))
    result = _wave_ship(deps, _state(tmp_path))
    assert result["shipped"] == ["p1"]
    assert len(integ) == 1
    bundle = json.loads((tmp_path / "wt" / "evidence.json").read_text())
    assert bundle["merge_decision"]["eligible"] is False


def test_ineligible_unset_default_enforce_holds(tmp_path, monkeypatch):
    """SIMULATION S1 / operator-gate pause: MERGE_POLICY unset now defaults to enforce,
    so an ineligible bundle is held (no push, no merge) at the operator gate."""
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    _seed_run(engine)
    _write_evidence(tmp_path, _INELIGIBLE)
    monkeypatch.delenv("MERGE_POLICY", raising=False)
    reset_config()
    transitions, pushes, integ = [], [], []
    _patch_pl(monkeypatch, transitions)
    deps = _deps(engine, push=lambda *a, **k: pushes.append(a),
                 integrate_local=lambda *a: integ.append(a))
    with pytest.raises(G.ResourceUnavailableError) as exc:
        _wave_ship(deps, _state(tmp_path))
    assert exc.value.pending_gate == {"kind": G.MERGE_POLICY_HOLD_KIND}
    assert pushes == []
    assert integ == []
    assert ("I", "Approved", "Blocked") in transitions
    bundle = json.loads((tmp_path / "wt" / "evidence.json").read_text())
    assert bundle["merge_decision"]["tier"] == "operator_gate"
    assert bundle["merge_decision"]["eligible"] is False


@pytest.mark.parametrize("raw,expected", [
    (None, "enforce"), ("", "enforce"), ("   ", "enforce"), ("off", "off"),
    (" OFF ", "off"), ("enforce", "enforce"), (" Enforce ", "enforce"), ("on", "on"),
])
def test_merge_policy_reader_resolution(monkeypatch, raw, expected):
    """SIMULATION E14: unset/blank MERGE_POLICY resolves to enforce, values are
    strip().lower()-normalised, and an unknown value is kept as-is (acts as off)."""
    if raw is None:
        monkeypatch.delenv("MERGE_POLICY", raising=False)
    else:
        monkeypatch.setenv("MERGE_POLICY", raw)
    reset_config()
    assert config().merge_policy == expected
