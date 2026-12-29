"""B60 satisfied verdict-gate: the satisfied-without-build verdict is refused/
ledgered through the scenario probe. Hermetic (THE fakes, tmp engine/ckpt,
injected run_agent/clocks/probe, no network). SIMULATION: B60 (satisfied-verdict
scenario probe gate).
"""
from __future__ import annotations

import pytest
from sqlmodel import Session

from loom.battery.probe import ProbeResult, ScenarioEvidence
from loom.config import reset_config
from loom.core.contracts import RoadmapContract, SatisfiedPlan
from loom.core.events import EventLedger
from loom.core.graph import GraphDeps
from loom.core.graph_main import main
from loom.core.transports import AgentResult, TokenUsage
from loom.storage import Run, RunStatus, init_db, make_engine
from tests.fakes.github import FakeGitHub
from tests.fakes.plane import FakePlane

pytestmark = pytest.mark.unit
REPO_URL = "https://github.com/acme/demo"


def _result(text):
    return AgentResult(text=text, usage=TokenUsage(input_tokens=1, output_tokens=1))


class FakeAgent:
    def __init__(self, vp_responses):
        self.vp_responses = list(vp_responses)

    def __call__(self, workspace, prompt, *, model, **kwargs):
        from loom.config import config
        if model == config().vp_model:
            return _result(self.vp_responses.pop(0))
        return _result(f"done ({model})")


def _mono():
    t = {"v": 0.0}
    def m():
        t["v"] += 1.0
        return t["v"]
    return m


def _make_deps(tmp_path, agent, probe):
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    plane = FakePlane()
    gh = FakeGitHub()
    ledger = EventLedger(tmp_path / "events.jsonl", now=lambda: 111.0)
    deps = GraphDeps(
        plane=plane, engine=engine, run_agent=agent,
        push=lambda lease, url, token, **kw: None,
        run_gate2=lambda workspace, contract: (0, ""),
        github_transport=gh.transport, ledger=ledger,
        provision=lambda **kw: None,
        head_sha=lambda p: "sha",
        commit_workspace=lambda p, m: True,
        integrate_local=lambda p, u, s: None,
        ship_token=lambda user_id: "tok",
        probe_satisfied=probe,
        sleep=lambda s: None, monotonic=_mono(), now=lambda: 1000.0)
    return deps, plane, ledger, engine


def _seed(engine, program_id=None, plane=None):
    """Seed the run row; when the run carries a program_id AND a FakePlane is
    given, pre-create that program's Plane project UNDER THAT ID (the bind rule:
    program runs bind to the existing program project, never create — PR #267),
    mirroring production where B49 planning created it long before any run."""
    with Session(engine) as s:
        s.add(Run(run_id="r1", user_id="u1", need="n", repo_url=REPO_URL,
                  status=RunStatus.running, program_id=program_id))
        s.commit()
    if program_id is not None and plane is not None:
        _seed_program_project(plane, program_id)


def _seed_program_project(plane, program_id):
    """Pre-create the program's Plane project UNDER ITS OWN ID in the fake (the
    bind rule, PR #267): production's B49 planning made it long before any run."""
    import uuid as _uuid

    from loom.plane.schemas import PlaneProject, PlaneState
    from tests.fakes.plane import _DEFAULT_STATES
    project = PlaneProject(id=program_id, name=f"prog-{program_id}",
                           identifier=program_id[:5].upper())
    plane._projects[project.id] = project
    plane._states[project.id] = {}
    plane._issues[project.id] = {}
    for name, group in _DEFAULT_STATES:
        st = PlaneState(id=_uuid.uuid4().hex, name=name, group=group)
        plane._states[project.id][st.id] = st


def _pid(plane):
    return next(iter(plane._projects))


def _iid(plane, pid, name):
    for iid, issue in plane._issues[pid].items():
        if issue.name == name:
            return iid
    raise KeyError(name)


def _state(plane, pid, iid):
    names = {st.id: st.name for st in plane.list_states(pid).results}
    return names[plane.get_issue(pid, iid).state]


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "ckpt.sqlite"))
    monkeypatch.setenv("SHIP_APPROVAL", "auto")
    monkeypatch.setenv("TERMINAL_STATUS_FROM_OUTCOME", "false")
    reset_config()
    yield
    reset_config()


def _rm(slug="sat"):
    return RoadmapContract(need="n", plans=[
        SatisfiedPlan(slug=slug, satisfied_reason="ships nothing")]).model_dump_json()


def test_green_probe_satisfied_stands_no_unverified(tmp_path, env):
    """Criterion #2: mapped GREEN → satisfied stands (Done), no unverified row."""
    pr = ProbeResult(verdict="green",
                     evidence=ScenarioEvidence(scenario_id="s", entry="p/s.check",
                                               output_excerpt="status=green"))
    agent = FakeAgent([_rm()])
    deps, plane, ledger, engine = _make_deps(tmp_path, agent, lambda sp: pr)
    _seed(engine)
    assert main(["--run", "r1"], deps=deps) == 0
    pid = _pid(plane)
    assert _state(plane, pid, _iid(plane, pid, "sat")) == "Done"
    kinds = [r["kind"] for r in ledger.read()]
    assert "satisfied_unverified" not in kinds
    assert "work_failure" not in kinds


def test_red_probe_refuses_and_records_work_failure(tmp_path, env):
    """Criterion #2: mapped RED → satisfied refused (Blocked, not Done) + a
    work-class failure record carrying the scenario evidence."""
    ev = ScenarioEvidence(scenario_id="s", entry="p/s.check", output_excerpt="status=red")
    pr = ProbeResult(verdict="red", evidence=ev)
    agent = FakeAgent([_rm()])
    deps, plane, ledger, engine = _make_deps(tmp_path, agent, lambda sp: pr)
    _seed(engine)
    assert main(["--run", "r1"], deps=deps) == 0
    pid = _pid(plane)
    assert _state(plane, pid, _iid(plane, pid, "sat")) == "Blocked"
    fails = [r for r in ledger.read() if r["kind"] == "work_failure"]
    assert len(fails) == 1
    assert fails[0]["detail"]["failure_class"] == "work"
    assert fails[0]["detail"]["scenario_evidence"]["output_excerpt"] == "status=red"
    assert not [r for r in ledger.read() if r["kind"] == "satisfied_unverified"]


def test_satisfied_verdict_row_on_allow_field_by_field(tmp_path, env):
    """loom-satisfied-verdict-ledger-row: GREEN allow -> exactly one
    satisfied_verdict row, asserted field-by-field via exact dict equality.
    SIMULATION: B60."""
    pr = ProbeResult(verdict="green",
                     evidence=ScenarioEvidence(scenario_id="uc-x", entry="p/uc-x.check",
                                               output_excerpt="status=green"),
                     battery_dir_resolved=True, has_use_cases=True)
    agent = FakeAgent([_rm("sat")])
    deps, _plane, ledger, engine = _make_deps(tmp_path, agent, lambda sp: pr)
    _seed(engine)
    assert main(["--run", "r1"], deps=deps) == 0
    rows = [r for r in ledger.read() if r["kind"] == "satisfied_verdict"]
    assert len(rows) == 1
    assert rows[0]["plan_slug"] == "sat"
    assert rows[0]["detail"] == {
        "run_id": "r1", "slug": "sat", "probe_constructed": True,
        "probe_verdict": "green", "scenario_id_or_none": "uc-x",
        "battery_dir_resolved": True, "has_use_cases": True, "decision": "passed"}


def test_satisfied_verdict_row_on_refuse_field_by_field(tmp_path, env):
    """loom-satisfied-verdict-ledger-row: RED refuse -> exactly one
    satisfied_verdict row, decision='refused', asserted via exact dict equality.
    SIMULATION: B60."""
    ev = ScenarioEvidence(scenario_id="uc-y", entry="p/uc-y.check", output_excerpt="status=red")
    pr = ProbeResult(verdict="red", evidence=ev,
                     battery_dir_resolved=True, has_use_cases=True)
    agent = FakeAgent([_rm("sat")])
    deps, _plane, ledger, engine = _make_deps(tmp_path, agent, lambda sp: pr)
    _seed(engine)
    assert main(["--run", "r1"], deps=deps) == 0
    rows = [r for r in ledger.read() if r["kind"] == "satisfied_verdict"]
    assert len(rows) == 1
    assert rows[0]["detail"] == {
        "run_id": "r1", "slug": "sat", "probe_constructed": True,
        "probe_verdict": "red", "scenario_id_or_none": "uc-y",
        "battery_dir_resolved": True, "has_use_cases": True, "decision": "refused"}


def test_unmapped_stands_and_ledgers_exactly_one_unverified(tmp_path, env):
    """Criterion #2/#3: UNMAPPED → satisfied stands (Done) + EXACTLY ONE typed
    satisfied_unverified event carrying the slug."""
    pr = ProbeResult(verdict="unmapped")
    agent = FakeAgent([_rm("sat")])
    deps, plane, ledger, engine = _make_deps(tmp_path, agent, lambda sp: pr)
    _seed(engine)
    assert main(["--run", "r1"], deps=deps) == 0
    pid = _pid(plane)
    assert _state(plane, pid, _iid(plane, pid, "sat")) == "Done"
    unv = [r for r in ledger.read() if r["kind"] == "satisfied_unverified"]
    assert len(unv) == 1
    assert unv[0]["plan_slug"] == "sat"
    assert unv[0]["detail"]["slug"] == "sat"
    assert unv[0]["detail"]["reason"] == "no scenario mapped"


def test_program_run_briefless_refuses_satisfied(tmp_path, env):
    """loom-probe-briefless-refuse: a program run (program_id set) with no brief
    can build no probe (seam None). The wiring installs a REFUSING probe, not
    None -> satisfied resolves Blocked (not Done) + a work-class failure. The
    safety net that would have stopped efed6eeb from resolving done. B60."""
    agent = FakeAgent([_rm()])
    deps, plane, ledger, engine = _make_deps(tmp_path, agent, None)
    _seed(engine, program_id="092fd644", plane=plane)
    assert main(["--run", "r1"], deps=deps) == 0
    pid = _pid(plane)
    assert _state(plane, pid, _iid(plane, pid, "sat")) == "Blocked"
    fails = [r for r in ledger.read() if r["kind"] == "work_failure"]
    assert len(fails) == 1
    assert fails[0]["detail"]["failure_class"] == "work"
    assert not [r for r in ledger.read() if r["kind"] == "satisfied_unverified"]


def test_non_program_run_briefless_retains_unmapped_allow(tmp_path, env):
    """Criterion #3: an ad-hoc run (program_id None) with no brief legitimately
    carries no probe -> refusal is scoped to program runs. Behavior unchanged:
    satisfied stands (Done) + exactly one satisfied_unverified row. B60."""
    agent = FakeAgent([_rm()])
    deps, plane, ledger, engine = _make_deps(tmp_path, agent, None)
    _seed(engine)
    assert main(["--run", "r1"], deps=deps) == 0
    pid = _pid(plane)
    assert _state(plane, pid, _iid(plane, pid, "sat")) == "Done"
    unv = [r for r in ledger.read() if r["kind"] == "satisfied_unverified"]
    assert len(unv) == 1


def test_brief_run_constructs_nonnull_probe_in_production_assembly(tmp_path, env, monkeypatch):
    """SC2 (P43 reachability, not module existence): a run carrying a brief,
    assembled through the REAL main() with probe_satisfied unset, has the probe
    CONSTRUCTED from the brief and installed non-None on the deps handed to
    build_graph. Proved by capturing the assembled deps; build_graph is spied so
    the constructed probe is never invoked (no clone/network), and the empty
    roadmap keeps main() on the done path. SIMULATION: B60."""
    captured = {}

    class _EndGraph:
        def invoke(self, *args, **kwargs):
            return {"roadmap": {"plans": []}}

    def _spy(deps):
        captured["probe"] = deps.probe_satisfied
        return _EndGraph()

    monkeypatch.setattr("loom.core.graph_main.build_graph", _spy)
    deps, plane, _ledger, engine = _make_deps(tmp_path, FakeAgent([]), None)
    with Session(engine) as s:
        s.add(Run(run_id="r1", user_id="u1", need="n", repo_url=REPO_URL,
                  status=RunStatus.running, program_id="092fd644",
                  brief={"program": "prog-slug",
                         "use_cases": [{"id": "uc-x", "actor": "a",
                                        "scenario": "s", "expected_outcome": "o"}]}))
        s.commit()
    _seed_program_project(plane, "092fd644")
    # This run carries program_id + brief and its fake graph ends EMPTY — under
    # the empty-roadmap-illegal rule (this PR) a program run's vacuous no-op is
    # a WORK failure (rc 1), and that is the correct outcome here; the test's
    # purpose (probe constructed in production assembly) is unchanged.
    assert main(["--run", "r1"], deps=deps) == 1
    assert captured["probe"] is not None
    assert callable(captured["probe"])


def test_brief_run_mapped_red_refused_in_production_assembly(tmp_path, env, monkeypatch):
    """SC3: a brief-carrying run assembled through the REAL main() with
    probe_satisfied unset has the probe CONSTRUCTED from the brief; when that
    constructed probe maps to a RED scenario the satisfied verdict is REFUSED
    (Scoped->Blocked) + one work-class failure, never Done. The git clone and the
    scenario probe are the only fakes (no network, no real scenario); the refusal
    wiring, the real graph, and _resolve_satisfied are exercised as assembled.
    SIMULATION: B60."""
    def _red(issue, **kw):
        return ProbeResult(verdict="red", evidence=ScenarioEvidence(
            scenario_id="s", entry="p/s.check", output_excerpt="status=red"))

    monkeypatch.setattr("loom.core.graph_main.subprocess.run", lambda *a, **k: None)
    monkeypatch.setattr("loom.battery.probe.probe_satisfied_issue", _red)
    deps, plane, ledger, engine = _make_deps(tmp_path, FakeAgent([_rm()]), None)
    with Session(engine) as s:
        s.add(Run(run_id="r1", user_id="u1", need="n", repo_url=REPO_URL,
                  status=RunStatus.running, program_id="092fd644",
                  brief={"program": "prog-slug",
                         "use_cases": [{"id": "uc-x", "actor": "a",
                                        "scenario": "s", "expected_outcome": "o"}]}))
        s.commit()
    _seed_program_project(plane, "092fd644")
    assert main(["--run", "r1"], deps=deps) == 0
    pid = _pid(plane)
    assert _state(plane, pid, _iid(plane, pid, "sat")) == "Blocked"
    fails = [r for r in ledger.read() if r["kind"] == "work_failure"]
    assert len(fails) == 1
    assert fails[0]["detail"]["failure_class"] == "work"
    assert not [r for r in ledger.read() if r["kind"] == "satisfied_unverified"]


def test_assembled_satisfied_green_writes_verdict_trail_row(tmp_path, env, monkeypatch):
    """SC1: a brief-carrying program run assembled through the REAL main() with
    probe_satisfied unset has the probe CONSTRUCTED from the brief; a GREEN mapped
    scenario resolves Scoped->Done and durably appends EXACTLY ONE satisfied_verdict
    trail row, decision='passed', carrying the scenario_id (evidence-gate GREEN half
    for un-holding 092fd644). Clone + scenario probe are the only fakes; the real
    graph, constructed probe, and _resolve_satisfied run as assembled. SIMULATION: B60.
    """
    def _green(issue, **kw):
        return ProbeResult(verdict="green", battery_dir_resolved=True,
                           has_use_cases=True, evidence=ScenarioEvidence(
                               scenario_id="uc-x", entry="p/uc-x.check",
                               output_excerpt="status=green"))

    monkeypatch.setattr("loom.core.graph_main.subprocess.run", lambda *a, **k: None)
    monkeypatch.setattr("loom.battery.probe.probe_satisfied_issue", _green)
    deps, plane, ledger, engine = _make_deps(tmp_path, FakeAgent([_rm()]), None)
    with Session(engine) as s:
        s.add(Run(run_id="r1", user_id="u1", need="n", repo_url=REPO_URL,
                  status=RunStatus.running, program_id="092fd644",
                  brief={"program": "prog-slug",
                         "use_cases": [{"id": "uc-x", "actor": "a",
                                        "scenario": "s", "expected_outcome": "o"}]}))
        s.commit()
    _seed_program_project(plane, "092fd644")
    assert main(["--run", "r1"], deps=deps) == 0
    pid = _pid(plane)
    assert _state(plane, pid, _iid(plane, pid, "sat")) == "Done"
    rows = [r for r in ledger.read() if r["kind"] == "satisfied_verdict"]
    assert len(rows) == 1
    assert rows[0]["detail"] == {
        "run_id": "r1", "slug": "sat", "probe_constructed": True,
        "probe_verdict": "green", "scenario_id_or_none": "uc-x",
        "battery_dir_resolved": True, "has_use_cases": True, "decision": "passed"}
    assert not [r for r in ledger.read() if r["kind"] == "satisfied_unverified"]


def test_assembled_satisfied_red_records_scenario_id_on_trail_row(tmp_path, env, monkeypatch):
    """SC2: the RED companion — a brief-carrying program run assembled through the
    REAL main() with probe_satisfied unset and a RED mapped scenario REFUSES the
    verdict (Scoped->Blocked) and durably appends EXACTLY ONE satisfied_verdict trail
    row, decision='refused', recording the refusal against the scenario_id (also on
    the work-class failure). Clone + scenario probe are the only fakes; the refusal
    wiring, real graph, and _resolve_satisfied run as assembled. SIMULATION: B60.
    """
    def _red(issue, **kw):
        return ProbeResult(verdict="red", battery_dir_resolved=True,
                           has_use_cases=True, evidence=ScenarioEvidence(
                               scenario_id="uc-y", entry="p/uc-y.check",
                               output_excerpt="status=red"))

    monkeypatch.setattr("loom.core.graph_main.subprocess.run", lambda *a, **k: None)
    monkeypatch.setattr("loom.battery.probe.probe_satisfied_issue", _red)
    deps, plane, ledger, engine = _make_deps(tmp_path, FakeAgent([_rm()]), None)
    with Session(engine) as s:
        s.add(Run(run_id="r1", user_id="u1", need="n", repo_url=REPO_URL,
                  status=RunStatus.running, program_id="092fd644",
                  brief={"program": "prog-slug",
                         "use_cases": [{"id": "uc-y", "actor": "a",
                                        "scenario": "s", "expected_outcome": "o"}]}))
        s.commit()
    _seed_program_project(plane, "092fd644")
    assert main(["--run", "r1"], deps=deps) == 0
    pid = _pid(plane)
    assert _state(plane, pid, _iid(plane, pid, "sat")) == "Blocked"
    rows = [r for r in ledger.read() if r["kind"] == "satisfied_verdict"]
    assert len(rows) == 1
    assert rows[0]["detail"] == {
        "run_id": "r1", "slug": "sat", "probe_constructed": True,
        "probe_verdict": "red", "scenario_id_or_none": "uc-y",
        "battery_dir_resolved": True, "has_use_cases": True, "decision": "refused"}
    fails = [r for r in ledger.read() if r["kind"] == "work_failure"]
    assert len(fails) == 1
    assert fails[0]["detail"]["scenario_evidence"]["scenario_id"] == "uc-y"
    assert not [r for r in ledger.read() if r["kind"] == "satisfied_unverified"]
