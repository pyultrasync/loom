"""record-delivery-ref-at-ship-stage — Run.delivery_ref recorded at ship, threaded
to the program_nodes success writeback.

A GitHub-path ship (push → open_pr → wait_ci_green → merge_pr) records the merged
PR reference "owner/repo#N" on the run of record; a local-path ship records
nothing (""). The executor's success writeback copies the launched run's
delivery_ref into that node's program_nodes.pr_url — "" stays "" (nothing
delivered, the proof cites nothing). SIMULATION ship stage S1."""
import json
import subprocess

import pytest
from sqlalchemy import text
from sqlmodel import Session

import loom.core.graph as G
from loom.config import reset_config
from loom.core.contracts import PlanContract
from loom.core.graph import GraphDeps, _wave_ship
from loom.plan.contracts import IssueSpec, ProgramBrief, ProgramPlan
from loom.plan.executor import LaunchOutcome, execute_program
from loom.plan.persist import persist_plan
from loom.storage import Run, RunStatus, init_db, make_engine
from tests.fakes.plane import FakePlane

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _reset_cfg(monkeypatch):
    for knob in ("SHIP_EVIDENCE_POPULATE", "MERGE_POLICY",
                 "MERGE_GATE_DETERMINISTIC", "NAMED_DELIVERABLE_GUARD"):
        monkeypatch.delenv(knob, raising=False)
    monkeypatch.setenv("SHIP_EVIDENCE_POPULATE", "false")
    monkeypatch.setenv("MERGE_POLICY", "off")
    reset_config()
    yield
    reset_config()


def _seed_run(engine, repo_url="/local"):
    with Session(engine) as session:
        session.add(Run(run_id="r1", user_id="u1", need="b",
                        repo_url=repo_url, status=RunStatus.running))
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


@pytest.mark.slow
def test_wave_ship_merged_populates_delivery_ref(tmp_path, monkeypatch):
    """A GitHub-path ship whose merge_pr returned (merge confirmed in hand)
    records f"{repo}#{pr}" on the run of record. SIMULATION ship stage S1."""
    base, head = _git_wt(tmp_path)
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    _seed_run(engine, repo_url="https://github.com/o/r")
    transitions = []
    _patch_pl(monkeypatch, transitions)
    deps = _deps(engine,
                 open_pr=lambda *a, **k: 7,
                 find_open_pr=lambda *a, **k: None,
                 wait_ci_green=lambda *a, **k: None,
                 merge_pr=lambda *a, **k: "sha",
                 ship_token=lambda u: "t",
                 run_gate2=lambda ws, c: (0, "pass"))
    state = _state(tmp_path, base, head, repo_url="https://github.com/o/r")
    result = _wave_ship(deps, state)
    assert result["shipped"] == ["p1"]
    with Session(engine) as session:
        assert session.get(Run, "r1").delivery_ref == "o/r#7"


@pytest.mark.slow
def test_wave_ship_local_leaves_delivery_ref_empty(tmp_path, monkeypatch):
    """A local-path ship (integrate_local) delivers no PR — the run's
    delivery_ref stays the explicit "" default. SIMULATION ship stage S1."""
    base, head = _git_wt(tmp_path)
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    _seed_run(engine, repo_url="/local")
    transitions, integ = [], []
    _patch_pl(monkeypatch, transitions)
    deps = _deps(engine, integrate_local=lambda *a: integ.append(a))
    result = _wave_ship(deps, _state(tmp_path, base, head))
    assert result["shipped"] == ["p1"]
    assert len(integ) == 1
    with Session(engine) as session:
        assert session.get(Run, "r1").delivery_ref == ""


def _issue(title: str) -> IssueSpec:
    return IssueSpec(
        title=title, need=f"need-{title}", complexity="standard",
        model_hint="haiku", priority="none", acceptance=[f"acc-{title}"],
        estimate_pts=1, scope_tag="s", advances=["uc-1"],
    )


def _single_issue_program(engine, plane):
    plan = ProgramPlan(
        brief=ProgramBrief(goal="g", config_answers={"program": "g"}),
        issues=[_issue("A")], edges=[],
    )
    res = persist_plan(plan, plane, engine)
    return res.program_id, res.issue_ids[0]


def _node_pr_urls(engine, program_id):
    """Query program_nodes directly from storage — never through the read model."""
    with engine.connect() as conn:
        rows = conn.execute(
            text("SELECT pr_url FROM program_nodes WHERE program_id = :p"),
            {"p": program_id}).fetchall()
    return [r[0] for r in rows]


def _seed_delivered_run(engine, delivery_ref):
    with Session(engine) as session:
        session.add(Run(run_id="rr", user_id="u", program_id="PG",
                        status=RunStatus.running, delivery_ref=delivery_ref))
        session.commit()


def test_node_success_writeback_copies_delivery_ref(tmp_path):
    """The success writeback copies the launched run's Run.delivery_ref into
    that node's program_nodes.pr_url. SIMULATION ship stage S1."""
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    _seed_delivered_run(engine, "o/r#7")
    plane = FakePlane()
    program_id, _issue_id = _single_issue_program(engine, plane)
    result = execute_program(
        engine, plane, program_id,
        launch=lambda i, n, h: LaunchOutcome(issue_id=i, success=True, run_id="rr"),
        escalate=lambda o: None)
    assert result.succeeded
    assert _node_pr_urls(engine, program_id) == ["o/r#7"]


def test_node_no_delivery_cites_nothing(tmp_path):
    """A run that delivered nothing (delivery_ref "") leaves the node's pr_url
    empty — the completion proof cites nothing. SIMULATION ship stage S1."""
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    _seed_delivered_run(engine, "")
    plane = FakePlane()
    program_id, _issue_id = _single_issue_program(engine, plane)
    result = execute_program(
        engine, plane, program_id,
        launch=lambda i, n, h: LaunchOutcome(issue_id=i, success=True, run_id="rr"),
        escalate=lambda o: None)
    assert result.succeeded
    assert _node_pr_urls(engine, program_id) == [""]
