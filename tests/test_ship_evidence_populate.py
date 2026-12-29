"""populate-evidence-bundle-at-ship (SHIP_EVIDENCE_POPULATE, dark, default-off).

Real-path regression over _wave_ship: with the knob off the bundle and the tier
decision are byte-identical to today (no ship facts injected); with the knob on,
honestly-available ship-time facts (MEDIUM review notes, diff size/docs-test-only
from the already-computed diff, battery/targeted-test/lint typed carriers) are
merged into evidence.json BEFORE the merge-tier consult reads it — and an absent
battery carrier resolves to the honest operator_gate, never a fabricated default.
SIMULATION S1 (...->ship) / operator-gate pause."""
import json
import subprocess

import pytest
from sqlmodel import Session

import loom.core.graph as G
from loom.config import reset_config
from loom.core.contracts import PlanContract
from loom.core.graph import GraphDeps, _wave_ship
from loom.storage import Run, RunStatus, init_db, make_engine

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _reset_cfg():
    reset_config()
    yield
    reset_config()


def _seed_run(engine):
    with Session(engine) as session:
        session.add(Run(run_id="r1", user_id="u1", need="b",
                        repo_url="/local", status=RunStatus.running))
        session.commit()


def _base_bundle():
    return {"schema_version": 1,
            "gate2": {"passed": True,
                      "checks": [{"id": "boundary", "status": "passed"}]}}


def _git(wt, *args):
    subprocess.run(["git", "-C", str(wt), *args], check=True,
                   capture_output=True, text=True)


def _git_wt(tmp_path):
    """Real git repo in tmp_path/'wt' with a docs-only two-commit history; the
    evidence bundle is written AFTER the commits so it stays out of the diff."""
    wt = tmp_path / "wt"
    wt.mkdir(parents=True, exist_ok=True)
    _git(wt, "init")
    _git(wt, "config", "user.email", "t@t")
    _git(wt, "config", "user.name", "t")
    (wt / "README.md").write_text("hello\n")
    _git(wt, "add", "README.md")
    _git(wt, "commit", "-m", "base")
    base = subprocess.run(["git", "-C", str(wt), "rev-parse", "HEAD"],
                          check=True, capture_output=True, text=True).stdout.strip()
    (wt / "README.md").write_text("hello\nworld\n")
    _git(wt, "add", "README.md")
    _git(wt, "commit", "-m", "head")
    head = subprocess.run(["git", "-C", str(wt), "rev-parse", "HEAD"],
                          check=True, capture_output=True, text=True).stdout.strip()
    (wt / "evidence.json").write_text(json.dumps(_base_bundle()))
    return base, head


def _state(tmp_path, base, head, **over):
    state = {
        "waves": [["p1"]], "wave_index": 0, "failed_plans": [], "shipped": [],
        "plane_refs": {"p1": {"project_id": "P", "issue_id": "I"}},
        "plan_contracts": {"p1": PlanContract(
            slug="p1", title="t", objective="o", allowed_files=["a.py"]).model_dump()},
        "worktree_paths": {"p1": {"path": str(tmp_path / "wt"), "branch": "impl/p1",
                                  "mode": "worktree", "lease_id": "L1"}},
        "base_shas": {"p1": base}, "commit_shas": {"p1": head},
        "run_id": "r1", "user_id": "u1", "repo_url": "/local",
    }
    state.update(over)
    return state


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


@pytest.mark.parametrize("off", ["false", "0", "no", "off", " OFF "])
def test_flag_off_is_inert(tmp_path, monkeypatch, off):
    monkeypatch.setenv("SHIP_EVIDENCE_POPULATE", off)
    monkeypatch.setenv("MERGE_POLICY", "off")
    reset_config()
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    _seed_run(engine)
    wt = tmp_path / "wt"
    wt.mkdir(parents=True, exist_ok=True)
    (wt / "evidence.json").write_text(json.dumps(_base_bundle()))
    transitions = []
    _patch_pl(monkeypatch, transitions)
    result = _wave_ship(_deps(engine), _state(tmp_path, "base", "head"))
    assert result["shipped"] == ["p1"]
    bundle = json.loads((wt / "evidence.json").read_text())
    assert "review" not in bundle
    assert "diff" not in bundle
    assert "battery" not in bundle
    assert bundle["merge_decision"]["tier"] == "operator_gate"
    assert bundle["merge_decision"]["eligible"] is False


def test_flag_on_eligible_auto_merges(tmp_path, monkeypatch):
    base, head = _git_wt(tmp_path)
    monkeypatch.setenv("SHIP_EVIDENCE_POPULATE", "true")
    monkeypatch.setenv("MERGE_GATE_DETERMINISTIC", "true")
    monkeypatch.setenv("MERGE_POLICY", "enforce")
    reset_config()
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    _seed_run(engine)
    transitions, integ = [], []
    _patch_pl(monkeypatch, transitions)
    deps = _deps(engine, integrate_local=lambda *a: integ.append(a))
    state = _state(tmp_path, base, head,
                   brief={"risk_tier": "medium"},
                   ship_battery={"regressed": False})
    result = _wave_ship(deps, state)
    assert result["shipped"] == ["p1"]
    assert len(integ) == 1
    bundle = json.loads((tmp_path / "wt" / "evidence.json").read_text())
    assert bundle["review"]["findings"] == []
    assert bundle["diff"]["docs_test_only"] is True
    assert isinstance(bundle["diff"]["delta_lines"], int)
    assert bundle["battery"] == {"regressed": False}
    assert bundle["merge_decision"]["tier"] == "auto_merge"
    assert bundle["merge_decision"]["eligible"] is True


def test_flag_on_battery_absent_is_operator_gate(tmp_path, monkeypatch):
    base, head = _git_wt(tmp_path)
    monkeypatch.setenv("SHIP_EVIDENCE_POPULATE", "true")
    monkeypatch.setenv("MERGE_GATE_DETERMINISTIC", "true")
    monkeypatch.setenv("MERGE_POLICY", "enforce")
    reset_config()
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    _seed_run(engine)
    transitions = []
    _patch_pl(monkeypatch, transitions)
    state = _state(tmp_path, base, head, brief={"risk_tier": "medium"})
    with pytest.raises(G.ResourceUnavailableError):
        _wave_ship(_deps(engine), state)
    assert ("I", "Approved", "Blocked") in transitions
    with Session(engine) as s:
        assert "I" in (s.get(Run, "r1").pause_state or {})
    bundle = json.loads((tmp_path / "wt" / "evidence.json").read_text())
    assert bundle["battery"] is None
    assert bundle["merge_decision"]["eligible"] is False
    assert bundle["merge_decision"]["tier"] == "operator_gate"


@pytest.mark.parametrize(("raw", "want"), [
    (None, True), ("", True), ("  ", True), ("true", True), ("on", True),
    ("false", False), ("0", False), ("no", False), ("off", False), (" Off ", False)])
def test_reader_default_on_explicit_off(monkeypatch, raw, want):
    """SIMULATION S1: SHIP_EVIDENCE_POPULATE reads on when unset/blank, off only
    for an explicit false/0/no/off word."""
    if raw is None:
        monkeypatch.delenv("SHIP_EVIDENCE_POPULATE", raising=False)
    else:
        monkeypatch.setenv("SHIP_EVIDENCE_POPULATE", raw)
    reset_config()
    assert G.config().ship_evidence_populate is want


def _default_env(monkeypatch):
    monkeypatch.delenv("SHIP_EVIDENCE_POPULATE", raising=False)
    monkeypatch.setenv("MERGE_GATE_DETERMINISTIC", "true")
    monkeypatch.setenv("MERGE_POLICY", "enforce")
    reset_config()


def _rationale(bundle):
    return {c["name"]: c for c in bundle["merge_decision"]["rationale"]}


def test_default_unset_populates_bundle_and_tier_reads_it(tmp_path, monkeypatch):
    """SIMULATION S1: with the knob unset (default-on) the populated review/diff/
    battery facts reach evidence.json and the merge tier reads them."""
    base, head = _git_wt(tmp_path)
    _default_env(monkeypatch)
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    _seed_run(engine)
    transitions, integ = [], []
    _patch_pl(monkeypatch, transitions)
    deps = _deps(engine, integrate_local=lambda *a: integ.append(a))
    state = _state(tmp_path, base, head,
                   brief={"risk_tier": "medium"},
                   review_notes={"p1": ["minor naming nit"]},
                   ship_battery={"regressed": False})
    result = _wave_ship(deps, state)
    assert result["shipped"] == ["p1"]
    bundle = json.loads((tmp_path / "wt" / "evidence.json").read_text())
    assert bundle["review"]["findings"] == [
        {"severity": "MEDIUM", "note": "minor naming nit"}]
    assert bundle["diff"]["docs_test_only"] is True
    assert isinstance(bundle["diff"]["delta_lines"], int)
    r = _rationale(bundle)
    assert r["reviewer"]["passed"] is True
    assert r["reviewer"]["detail"] == "zero HIGH reviewer findings"
    assert r["delta"]["passed"] is True
    assert r["delta"]["detail"] == (
        f"delta {bundle['diff']['delta_lines']} within ceiling 200")
    assert bundle["merge_decision"]["tier"] == "auto_merge"


def test_default_unset_no_battery_routes_to_person(tmp_path, monkeypatch):
    """SIMULATION S1 / operator-gate pause: with the knob unset (default-on) and no
    battery carrier, a small docs-only change cannot auto-merge — it routes to
    the operator gate with null battery/targeted-test/lint facts."""
    base, head = _git_wt(tmp_path)
    _default_env(monkeypatch)
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    _seed_run(engine)
    transitions, integ = [], []
    _patch_pl(monkeypatch, transitions)
    deps = _deps(engine, integrate_local=lambda *a: integ.append(a))
    state = _state(tmp_path, base, head,
                   brief={"risk_tier": "medium"},
                   review_notes={"p1": ["minor naming nit"]})
    with pytest.raises(G.ResourceUnavailableError):
        _wave_ship(deps, state)
    assert integ == []
    assert ("I", "Approved", "Blocked") in transitions
    bundle = json.loads((tmp_path / "wt" / "evidence.json").read_text())
    assert bundle["battery"] is None
    assert bundle["targeted_tests"] is None
    assert bundle["lint"] is None
    r = _rationale(bundle)
    assert r["battery"]["passed"] is False
    assert r["reviewer"]["passed"] is True
    assert r["delta"]["passed"] is True
    assert bundle["merge_decision"]["tier"] == "operator_gate"
    assert bundle["merge_decision"]["eligible"] is False
