"""B25 SatisfiedPlan/ParkedPlan roadmap union + HEAD-evidence pass.

Hermetic (THE fakes, tmp engines/checkpoints, injected run_agent/clocks, no
network, no real subprocess): satisfied plans go Scoped→Done with no worktree,
parked plans go to Blocked (reason comment + state.parked) with no implementer
call, and a plain-PlanContract roadmap stays byte-identical to pre-B25. Mirrors
the self-contained harness of test_graph_gates.py (conftest untouched).
SIMULATION: B25 (satisfied/parked variants; §3 roadmap partition).
"""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlmodel import Session

from loom.config import config, reset_config
from loom.core.contracts import (
    ParkedPlan,
    PlanContract,
    RoadmapContract,
    SatisfiedPlan,
)
from loom.core.events import EventLedger
from loom.core.graph import GraphDeps, build_graph
from loom.core.graph_main import main
from loom.core.transports import AgentResult, TokenUsage
from loom.plane.mapping import transition_allowed
from loom.storage import Run, RunStatus, init_db, make_engine
from loom.workspace.isolation import Workspace
from tests.fakes.github import FakeGitHub
from tests.fakes.plane import FakePlane

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _pin_unchanged_workspace_decision_off(monkeypatch):
    """Pin UNCHANGED_WORKSPACE_DECISION off (it defaults on): these tests drive fake
    implementers that leave the workspace unchanged and assert the switch-off path."""
    from loom.config import reset_config
    monkeypatch.setenv("UNCHANGED_WORKSPACE_DECISION", "false")
    reset_config()

REPO_URL = "https://github.com/acme/demo"


def _result(text: str) -> AgentResult:
    return AgentResult(text=text, usage=TokenUsage(input_tokens=1, output_tokens=1))


def _plan(slug: str, files: list[str]) -> PlanContract:
    return PlanContract(slug=slug, title=f"Plan {slug}", objective="obj",
                        allowed_files=files)


class FakeAgent:
    """VP-model calls consume scripted responses; every other model → 'done'.
    Records non-VP (implementer/reviewer) call count and the last VP prompt."""

    def __init__(self, vp_responses: list) -> None:
        self.vp_responses = list(vp_responses)
        self.calls = 0
        self.non_vp_calls = 0
        self.vp_prompt = ""
        self.non_vp_prompts: list[str] = []

    def __call__(self, workspace, prompt, *, model, **kwargs) -> AgentResult:
        self.calls += 1
        if model == config().vp_model:
            self.vp_prompt = prompt
            return _result(self.vp_responses.pop(0))
        self.non_vp_calls += 1
        self.non_vp_prompts.append(prompt)
        return _result(f"done ({model})")


def _fake_monotonic():
    tick = {"v": 0.0}

    def monotonic() -> float:
        tick["v"] += 1.0
        return tick["v"]

    return monotonic


def _advancing_head_sha():
    counts: dict[str, int] = {}

    def _head(path):
        name = Path(path).name
        counts[name] = counts.get(name, 0) + 1
        return f"sha-{name}-{counts[name]}"

    return _head


def _make_deps(tmp_path, agent, *, head_path_exists=None, provision_record=None, verify_park=None):
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    plane = FakePlane()
    gh = FakeGitHub()

    def _provision(**kw):
        if provision_record is not None:
            provision_record.append(kw["slug"])
        return Workspace(path=tmp_path / "wt" / kw["slug"],
                         branch=f"loom/{kw['slug']}", mode="worktree", lease_id="L1")

    kwargs = {
        "plane": plane, "engine": engine, "run_agent": agent,
        "push": lambda lease, url, token, **kw: None,
        "run_gate2": lambda workspace, contract: (0, ""),
        "github_transport": gh.transport,
        "ledger": EventLedger(tmp_path / "events.jsonl", now=lambda: 111.0),
        "provision": _provision,
        "head_sha": _advancing_head_sha(),
        "commit_workspace": lambda path, message: True,
        "integrate_local": lambda path, url, slug: None,
        "ship_token": lambda user_id: "tok",
        "sleep": lambda seconds: None,
        "monotonic": _fake_monotonic(),
        "now": lambda: 1000.0,
    }
    if head_path_exists is not None:
        kwargs["head_path_exists"] = head_path_exists
    if verify_park is not None:
        kwargs["verify_park"] = verify_park
    return GraphDeps(**kwargs), plane, gh, engine


def _seed_run(engine, need="build the thing", run_id="r1"):
    with Session(engine) as session:
        session.add(Run(run_id=run_id, user_id="u1", need=need,
                        repo_url=REPO_URL, status=RunStatus.running))
        session.commit()


def _run_row(engine, run_id="r1"):
    with Session(engine) as session:
        return session.get(Run, run_id)


def _pid(plane):
    return next(iter(plane._projects))


def _issue_state(plane, project_id, issue_id):
    names = {s.id: s.name for s in plane.list_states(project_id).results}
    return names[plane.get_issue(project_id, issue_id).state]


def _issue_id_named(plane, project_id, name):
    for iid, issue in plane._issues[project_id].items():
        if issue.name == name:
            return iid
    raise KeyError(name)


def _transition_names(plane):
    names = {sid: st.name for proj in plane._states.values() for sid, st in proj.items()}
    return [(names[e["from"]], names[e["to"]])
            for e in plane.events if e["event"] == "issue.state_changed"]


def _assert_all_transitions_legal(plane):
    for frm, to in _transition_names(plane):
        assert transition_allowed(frm, to), (frm, to)


def _graph_values(deps, run_id="r1"):
    return build_graph(deps).get_state(
        {"configurable": {"thread_id": run_id}}).values


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "ckpt.sqlite"))
    monkeypatch.setenv("SHIP_APPROVAL", "auto")
    monkeypatch.delenv("CI_POLL_DEADLINE_SEC", raising=False)
    monkeypatch.setenv("TERMINAL_STATUS_FROM_OUTCOME", "false")
    reset_config()
    yield monkeypatch
    reset_config()


# ── contract-level (criterion #1) ────────────────────────


def test_plain_roadmap_deserializes_to_plancontracts_unchanged():
    """Criterion #1: a payload of only ordinary PlanContract dicts validates to
    exactly PlanContract objects (smart-union does not mis-coerce)."""
    rm = RoadmapContract(need="n", plans=[_plan("p1", ["a.py"]), _plan("p2", ["b.py"])])
    got = RoadmapContract.model_validate_json(rm.model_dump_json())
    assert [type(p) for p in got.plans] == [PlanContract, PlanContract]
    assert got.plans == rm.plans


def test_union_resolves_each_variant_to_its_type():
    """Criterion #1: a mixed union round-trips to the right concrete types."""
    rm = RoadmapContract(need="n", plans=[
        _plan("real", ["a.py"]),
        SatisfiedPlan(slug="sat", satisfied_reason="already at HEAD"),
        ParkedPlan(slug="park", blocked_reason="prereq missing"),
    ])
    got = RoadmapContract.model_validate_json(rm.model_dump_json())
    assert [type(p) for p in got.plans] == [PlanContract, SatisfiedPlan, ParkedPlan]


def test_ambiguous_satisfied_and_parked_payload_fails_loud():
    """red-review F-B25-1: a payload carrying BOTH satisfied_reason and
    blocked_reason (models emit this when uncertain) must FAIL validation —
    before extra='forbid' it silently resolved to SatisfiedPlan and marked the
    VP's BLOCKED plan terminally Done with no requeue path."""
    import pydantic

    with pytest.raises(pydantic.ValidationError):
        RoadmapContract.model_validate({"need": "n", "plans": [
            {"slug": "x", "satisfied_reason": "s", "blocked_reason": "b"}]})


# ── graph behavior (criterion #3) ──────────────────────


def test_satisfied_plan_reaches_done_without_worktree(tmp_path, env):
    """Criterion #3: satisfied plan → Scoped→Done, no provision, no implementer."""
    rm = RoadmapContract(need="n", plans=[
        SatisfiedPlan(slug="already", satisfied_reason="ships nothing")])
    provisioned: list[str] = []
    agent = FakeAgent([rm.model_dump_json()])
    deps, plane, _, engine = _make_deps(tmp_path, agent, provision_record=provisioned)
    _seed_run(engine)

    assert main(["--run", "r1"], deps=deps) == 0
    pid = _pid(plane)
    iid = _issue_id_named(plane, pid, "already")
    assert _issue_state(plane, pid, iid) == "Done"
    assert provisioned == []            # no worktree
    assert agent.non_vp_calls == 0      # implementer never invoked
    assert _run_row(engine).status == RunStatus.done
    _assert_all_transitions_legal(plane)


def test_parked_plan_blocks_and_records(tmp_path, env):
    """Criterion #3: parked plan → Blocked + reason comment + state.parked, no
    implementer call."""
    rm = RoadmapContract(need="n", plans=[
        ParkedPlan(slug="blocked1", blocked_reason="waits on sibling")])
    agent = FakeAgent([rm.model_dump_json()])
    provisioned: list[str] = []
    deps, plane, _, engine = _make_deps(tmp_path, agent, provision_record=provisioned,
                                        verify_park=lambda _: None)
    _seed_run(engine)

    assert main(["--run", "r1"], deps=deps) == 0
    pid = _pid(plane)
    iid = _issue_id_named(plane, pid, "blocked1")
    assert _issue_state(plane, pid, iid) == "Blocked"
    comments = [c.comment_html for c in plane.comments.get(iid, [])]
    assert any("waits on sibling" in c for c in comments)
    parked = _graph_values(deps)["parked"]
    assert parked["blocked1"]["blocked_reason"] == "waits on sibling"
    assert parked["blocked1"]["issue_id"] == iid
    assert provisioned == []
    assert agent.non_vp_calls == 0
    _assert_all_transitions_legal(plane)


def _cr(verdict, command="ls -ld x.py", output="raw"):
    from loom.park_verify import CheckResult
    from loom.park_verify import Verdict as V
    return CheckResult(verdict=V(verdict), command=command, output=output, claim=None)


def _read_ledger(tmp_path, kind):
    return [r for r in EventLedger(tmp_path / "events.jsonl").read() if r["kind"] == kind]


@pytest.mark.slow
def test_contradicted_park_refused_routes_to_build_and_ledgers(tmp_path, env):
    """Criteria #1/#4: a park the verifier CONTRADICTS is refused and RE-ENTERS the
    build path — provisioned + committed (not dropped), never Blocked, excluded
    from state.parked, with a typed park_refused row carrying check command+output
    and routed_to_build=True. SIMULATION: B25 (park-refusal routes to build)."""
    rm = RoadmapContract(need="n", plans=[
        ParkedPlan(slug="bogus", blocked_reason="file x.py is ABSENT")])
    agent = FakeAgent([rm.model_dump_json()])
    provisioned: list[str] = []
    deps, plane, _, engine = _make_deps(
        tmp_path, agent, provision_record=provisioned,
        verify_park=lambda reason: _cr("contradicted"))
    _seed_run(engine)
    assert main(["--run", "r1"], deps=deps) == 0
    values = _graph_values(deps)
    assert provisioned == ["bogus"]                     # reached wave_execute
    assert "bogus" in values["commit_shas"]             # produced a commit
    assert "bogus" not in values.get("parked", {})      # no done-gate evidence
    pid = _pid(plane)
    assert _issue_state(plane, pid, _issue_id_named(plane, pid, "bogus")) != "Blocked"
    rows = _read_ledger(tmp_path, "park_refused")
    assert rows and rows[0]["detail"]["check_command"] == "ls -ld x.py"
    assert rows[0]["detail"]["check_output"] == "raw"
    assert rows[0]["detail"]["routed_to_build"] is True
    _assert_all_transitions_legal(plane)


@pytest.mark.slow
def test_refusal_evidence_rides_builder_context(tmp_path, env):
    """Criterion #2: the refutation output rides the TYPED park_refusal field on
    the synthesized plan, reaching the implementer's rendered context/prompt.
    SIMULATION: B25 (park-refusal evidence carriage)."""
    rm = RoadmapContract(need="n", plans=[
        ParkedPlan(slug="bogus", blocked_reason="file x.py is ABSENT")])
    agent = FakeAgent([rm.model_dump_json()])
    deps, _, _, engine = _make_deps(
        tmp_path, agent,
        verify_park=lambda reason: _cr("contradicted", output="x.py EXISTS at HEAD"))
    _seed_run(engine)
    assert main(["--run", "r1"], deps=deps) == 0
    impl = [p for p in agent.non_vp_prompts
            if p.startswith("Implement this plan contract:")]
    assert impl, "implementer was never invoked for the routed park"
    assert "x.py EXISTS at HEAD" in impl[0]
    assert "file x.py is ABSENT" in impl[0]


def test_confirmed_park_stands_with_evidence_attached(tmp_path, env):
    """Criterion #3: a CONFIRMED claim → park stands (Blocked) with the check
    output attached to state.parked and a typed park_verified row.
    SIMULATION: B25 (park-evidence-gate confirm)."""
    rm = RoadmapContract(need="n", plans=[
        ParkedPlan(slug="real", blocked_reason="file y.py is ABSENT")])
    agent = FakeAgent([rm.model_dump_json()])
    deps, plane, _, engine = _make_deps(
        tmp_path, agent, verify_park=lambda reason: _cr("confirmed", output="absent-ok"))
    _seed_run(engine)
    assert main(["--run", "r1"], deps=deps) == 0
    pid = _pid(plane)
    iid = _issue_id_named(plane, pid, "real")
    assert _issue_state(plane, pid, iid) == "Blocked"
    parked = _graph_values(deps)["parked"]["real"]
    assert parked["check_output"] == "absent-ok"
    verified = _read_ledger(tmp_path, "park_verified")
    assert verified and verified[0]["detail"].get("routed_to_build") is not True
    _assert_all_transitions_legal(plane)


def test_no_claim_park_stands_and_ledgers_unverified(tmp_path, env):
    """Criterion #4: a free-text park (NO_CLAIM) → park stands (Blocked) + a typed
    park_unverified debt row. SIMULATION: B25 (park-evidence-gate unverified)."""
    rm = RoadmapContract(need="n", plans=[
        ParkedPlan(slug="vague", blocked_reason="waits on a sibling design call")])
    agent = FakeAgent([rm.model_dump_json()])
    deps, plane, _, engine = _make_deps(
        tmp_path, agent, verify_park=lambda reason: _cr("no_claim", command="", output=""))
    _seed_run(engine)
    assert main(["--run", "r1"], deps=deps) == 0
    pid = _pid(plane)
    iid = _issue_id_named(plane, pid, "vague")
    assert _issue_state(plane, pid, iid) == "Blocked"
    assert "vague" in _graph_values(deps)["parked"]
    rows = _read_ledger(tmp_path, "park_unverified")
    assert rows and rows[0]["detail"]["verdict"] == "no_claim"
    _assert_all_transitions_legal(plane)


@pytest.mark.slow
def test_mixed_roadmap_executes_only_real_plans(tmp_path, env):
    """Criterion #3: a real plan ships while satisfied→Done and parked→Blocked;
    only the real plan is provisioned/implemented."""
    rm = RoadmapContract(need="n", plans=[
        _plan("realwork", ["a.py"]),
        SatisfiedPlan(slug="done1", satisfied_reason="present"),
        ParkedPlan(slug="park1", blocked_reason="later"),
    ])
    agent = FakeAgent([rm.model_dump_json()])
    provisioned: list[str] = []
    deps, plane, _, engine = _make_deps(tmp_path, agent, provision_record=provisioned,
                                        verify_park=lambda _: None)
    _seed_run(engine)

    assert main(["--run", "r1"], deps=deps) == 0
    pid = _pid(plane)
    assert _issue_state(plane, pid, _issue_id_named(plane, pid, "Plan realwork")) == "Shipped"
    assert _issue_state(plane, pid, _issue_id_named(plane, pid, "done1")) == "Done"
    assert _issue_state(plane, pid, _issue_id_named(plane, pid, "park1")) == "Blocked"
    assert provisioned == ["realwork"]  # ONLY the real plan
    values = _graph_values(deps)
    assert values["shipped"] == ["realwork"]
    assert list(values["plan_contracts"]) == ["realwork"]
    assert list(values["parked"]) == ["park1"]
    _assert_all_transitions_legal(plane)


# ── HEAD evidence pass (criterion #2) ───────────────────


@pytest.mark.slow
def test_head_evidence_block_probes_named_paths_information_only(tmp_path, env):
    """Criterion #2: paths named in the need are probed via the head_path_exists
    seam and the result rides the VP prompt — advisory only (the VP still emits
    ordinary PlanContracts and the run proceeds normally)."""
    probed: list = []

    def _hpe(repo_ref, path):
        probed.append((repo_ref, path))
        return path == "loom/core/contracts.py"

    rm = RoadmapContract(need="n", plans=[_plan("p1", ["a.py"])])
    agent = FakeAgent([rm.model_dump_json()])
    deps, _, _, engine = _make_deps(tmp_path, agent, head_path_exists=_hpe)
    _seed_run(engine, need="edit loom/core/contracts.py and loom/core/graph.py")

    assert main(["--run", "r1"], deps=deps) == 0
    assert (REPO_URL, "loom/core/contracts.py") in probed
    assert (REPO_URL, "loom/core/graph.py") in probed
    assert "HEAD DELIVERABLE EVIDENCE" in agent.vp_prompt
    assert "loom/core/contracts.py: present" in agent.vp_prompt
    assert "loom/core/graph.py: absent" in agent.vp_prompt
    assert _run_row(engine).status == RunStatus.done


@pytest.mark.slow
def test_no_paths_in_need_renders_block_without_probing(tmp_path, env):
    """Criterion #2 degenerate case: a need naming no concrete path renders the
    evidence block deterministically and never calls the git seam."""
    probed: list = []
    rm = RoadmapContract(need="n", plans=[_plan("p1", ["a.py"])])
    agent = FakeAgent([rm.model_dump_json()])
    deps, _, _, engine = _make_deps(
        tmp_path, agent,
        head_path_exists=lambda r, p: probed.append((r, p)) or True)
    _seed_run(engine, need="build a thing with no paths")

    assert main(["--run", "r1"], deps=deps) == 0
    assert probed == []
    assert "no concrete file paths named in the need" in agent.vp_prompt


def test_park_verify_missing_workspace_pauses_environment_not_blocked_verdict(tmp_path, env):
    """prereq-check-inside-provisioned-workspace: a park check with NO resolvable
    workspace is an ENVIRONMENT failure of the CHECK — resource_paused HOLD, an
    environment ledger row carrying the reason, no futile retry, and NO work_failure
    / park-stands work verdict blaming the plan. SIMULATION: E14."""
    from loom.park_verify import WorkspaceUnresolvedError
    calls = {"n": 0}
    def _no_ws(reason):
        calls["n"] += 1
        raise WorkspaceUnresolvedError("/tmp/does/not/exist")
    rm = RoadmapContract(need="n", plans=[
        ParkedPlan(slug="nows", blocked_reason="file z.py is ABSENT")])
    agent = FakeAgent([rm.model_dump_json()])
    deps, plane, _, engine = _make_deps(tmp_path, agent, verify_park=_no_ws)
    _seed_run(engine)
    assert main(["--run", "r1"], deps=deps) == 0
    assert _run_row(engine).status == RunStatus.resource_paused
    assert calls["n"] == 1                                   # no futile retry
    env_rows = _read_ledger(tmp_path, "park_verify_environment")
    assert env_rows and env_rows[0]["detail"]["failure_class"] == "environment"
    assert env_rows[0]["detail"]["reason"] == "workspace_unresolved"
    assert env_rows[0]["plan_slug"] == "nows"
    assert _read_ledger(tmp_path, "work_failure") == []      # never blamed the plan
    assert _read_ledger(tmp_path, "park_verified") == []     # no park-stands work verdict
    assert agent.non_vp_calls == 0
    _assert_all_transitions_legal(plane)


def test_park_verify_transport_error_pauses_environment_not_work(tmp_path, env):
    """park-verify-transport-env-wiring: a park-verify clone that dies on transport is an
    ENVIRONMENT failure of the CHECK — bounded retry then a resource_paused HOLD, an
    environment-class ledger row attributed to the check, and NO work_failure record
    blaming the plan. SIMULATION: E14 (environment pause; park-verify transport)."""
    from loom.park_checkout import ParkCheckoutTransportError
    calls = {"n": 0}
    def _boom(reason):
        calls["n"] += 1
        raise ParkCheckoutTransportError("fatal: could not read Username for 'https://github.com'")
    rm = RoadmapContract(need="n", plans=[
        ParkedPlan(slug="envfail", blocked_reason="file z.py is ABSENT")])
    agent = FakeAgent([rm.model_dump_json()])
    deps, plane, _, engine = _make_deps(tmp_path, agent, verify_park=_boom)
    _seed_run(engine)
    assert main(["--run", "r1"], deps=deps) == 0            # resource_paused exits 0
    assert _run_row(engine).status == RunStatus.resource_paused
    assert calls["n"] == config().park_verify_max_attempts  # bounded retry; ran instantly (fake sleep)
    pid = _pid(plane)
    iid = _issue_id_named(plane, pid, "envfail")
    assert _issue_state(plane, pid, iid) == "Blocked"
    env_rows = _read_ledger(tmp_path, "park_verify_environment")
    assert env_rows and env_rows[0]["detail"]["failure_class"] == "environment"
    assert env_rows[0]["plan_slug"] == "envfail"
    assert _read_ledger(tmp_path, "work_failure") == []     # never blamed the plan
    assert agent.non_vp_calls == 0                          # implementer never invoked
    _assert_all_transitions_legal(plane)


@pytest.mark.slow
def test_park_verify_transport_retry_recovers_then_refutes(tmp_path, env):
    """park-verify-transport-env-wiring: a transient transport blip is retried; when the
    retry RUNS and refutes, the existing park-refusal→build outcome is unchanged (no
    pause, no environment record). SIMULATION: E14 (bounded retry recovers)."""
    from loom.park_checkout import ParkCheckoutTransportError
    seq = {"n": 0}
    def _flaky(reason):
        seq["n"] += 1
        if seq["n"] == 1:
            raise ParkCheckoutTransportError("transient transport")
        return _cr("contradicted", output="z.py EXISTS at HEAD")
    rm = RoadmapContract(need="n", plans=[
        ParkedPlan(slug="flaky", blocked_reason="file z.py is ABSENT")])
    agent = FakeAgent([rm.model_dump_json()])
    provisioned: list[str] = []
    deps, plane, _, engine = _make_deps(tmp_path, agent, provision_record=provisioned,
                                        verify_park=_flaky)
    _seed_run(engine)
    assert main(["--run", "r1"], deps=deps) == 0
    assert _run_row(engine).status != RunStatus.resource_paused
    assert provisioned == ["flaky"]                         # refuted → routed to build
    assert _read_ledger(tmp_path, "park_refused")           # existing refusal outcome intact
    assert _read_ledger(tmp_path, "park_verify_environment") == []
    _assert_all_transitions_legal(plane)
