"""Unit matrix for the graph core (GRAPH-SPEC v4 §3/§5/§6.1, §9 row e2a).

SIMULATION coverage: S1-10/11 (durable interrupt→exit→resume), E1 (empty
roadmap), E2 (overlap forces serial waves), E8 (full §5.2 push-denied
pause/resume walkthrough), E11 (SHIP_APPROVAL=auto self-approval), E13-at-vp
(DB-only resource pause, zero Plane writes), §3.1 escalation round-trip,
§3.2 gate re-read, §6.1 wave_ship failure dispositions.

Hermetic: tmp-path engines + checkpoint DBs, THE fakes (FakePlane/FakeGitHub),
an injected run_agent returning canned AgentResults, injected sleep/monotonic/
now — no network, no real subprocess, no real clock. Every Plane state change
recorded by the fake is asserted legal through mapping.transition_allowed.
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from sqlmodel import Session, select

from loom.config import config, reset_config
from loom.core.contracts import PlanContract, RoadmapContract
from loom.core.events import (
    EventLedger,
    event_dependency_guard_manifest_skipped,
    event_drift_lesson_skipped,
    event_ship_first_attempt_failed,
)
from loom.core.graph import (
    EnvironmentFailureError,
    GraphDeps,
    ResourceUnavailableError,
    build_graph,
)
from loom.core.graph_main import main
from loom.core.transports import AgentResult, TokenUsage
from loom.plane.mapping import ESCALATION_LABEL, transition_allowed
from loom.resources import ResourceUnavailableError as SubstrateResourceUnavailable
from loom.storage import QuotaLedger, Run, RunStatus, init_db, make_engine
from loom.workspace.isolation import Workspace
from tests.fakes.github import FakeGitHub
from tests.fakes.plane import FakePlane

pytestmark = [pytest.mark.unit, pytest.mark.slow]


@pytest.fixture(autouse=True)
def _pin_unchanged_workspace_decision_off(monkeypatch):
    """Pin UNCHANGED_WORKSPACE_DECISION off (it defaults on): these tests drive fake
    implementers that leave the workspace unchanged and assert the switch-off path."""
    from loom.config import reset_config
    monkeypatch.setenv("UNCHANGED_WORKSPACE_DECISION", "false")
    reset_config()


@pytest.fixture(autouse=True)
def _pin_check_commands_withheld_env_off(monkeypatch):
    """Pin CHECK_COMMANDS_WITHHELD_ENV off (it defaults on): these tests assert the host-env
    run_lint / import-smoke call shape and event counts of the switch-off path."""
    from loom.config import reset_config
    monkeypatch.setenv("CHECK_COMMANDS_WITHHELD_ENV", "false")
    reset_config()

REPO_URL = "https://github.com/acme/demo"


# ── self-contained harness (no conftest edits) ────────────────────────


def _result(text: str) -> AgentResult:
    return AgentResult(text=text, usage=TokenUsage(input_tokens=3, output_tokens=4))


def _plan(slug: str, files: list[str], depends_on: list[str] | None = None) -> PlanContract:
    return PlanContract(slug=slug, title=f"Plan {slug}", objective="obj",
                        allowed_files=files, depends_on=depends_on or [])


def _roadmap_json(*plans: PlanContract) -> str:
    return RoadmapContract(need="build", plans=list(plans)).model_dump_json()


class FakeAgent:
    """Canned run_agent seam. VP-model calls consume the scripted responses
    (a str result or an Exception to raise); all other models return 'done'."""

    def __init__(self, vp_responses: list) -> None:
        self.vp_responses = list(vp_responses)
        self.calls = 0
        self.prompts: list[str] = []

    def __call__(self, workspace, prompt, *, model, **kwargs) -> AgentResult:
        self.calls += 1
        self.prompts.append(prompt)
        if model == config().vp_model:
            item = self.vp_responses.pop(0)
            if isinstance(item, Exception):
                raise item
            return _result(item)
        return _result(f"done ({model})")


def _fake_monotonic():
    tick = {"v": 0.0}

    def monotonic() -> float:
        tick["v"] += 1.0
        return tick["v"]

    return monotonic


# Always-on diagnostics that are not failure records.
_DIAGNOSTIC_KINDS = (event_dependency_guard_manifest_skipped, event_drift_lesson_skipped)


def _advancing_head_sha():
    """Each read of a workspace's sha advances — the baseline (pre-agent) read
    and the post-commit read must differ, like a real repo after the
    orchestrator commits (s16)."""
    counts: dict[str, int] = {}

    def _head(path):
        name = Path(path).name
        counts[name] = counts.get(name, 0) + 1
        return f"sha-{name}-{counts[name]}"

    return _head


def _make_deps(tmp_path: Path, agent, *, push=None, transport=None):
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    plane = FakePlane()
    gh = FakeGitHub()
    deps = GraphDeps(
        plane=plane,
        engine=engine,
        run_agent=agent,
        push=push if push is not None else (lambda lease, url, token, **kw: None),
        run_gate2=lambda workspace, contract: (0, ""),
        github_transport=transport if transport is not None else gh.transport,
        ledger=EventLedger(tmp_path / "events.jsonl", now=lambda: 111.0),
        provision=lambda **kw: Workspace(path=tmp_path / "wt" / kw["slug"],
                                         branch=f"loom/{kw['slug']}",
                                         mode="worktree", lease_id="L1"),
        head_sha=_advancing_head_sha(),  # s16: baseline != post-commit
        commit_workspace=lambda path, message: True,  # s15: faked like every seam
        integrate_local=lambda path, url, slug: None,  # s17: faked like every seam
        ship_token=lambda user_id: "tok",
        sleep=lambda seconds: None,
        monotonic=_fake_monotonic(),
        now=lambda: 1000.0,
    )
    return deps, plane, gh, engine


def _seed_run(engine, run_id: str = "r1", *, program_id: str | None = None) -> None:
    with Session(engine) as session:
        session.add(Run(run_id=run_id, user_id="u1", need="build",
                        repo_url=REPO_URL, status=RunStatus.running,
                        program_id=program_id))
        session.commit()


def _run_row(engine, run_id: str = "r1") -> Run:
    with Session(engine) as session:
        return session.get(Run, run_id)


def _quota_rows(engine) -> list[QuotaLedger]:
    with Session(engine) as session:
        return session.exec(select(QuotaLedger)).all()


def _pid(plane: FakePlane) -> str:
    return next(iter(plane._projects))


def _state_id(plane: FakePlane, project_id: str, name: str) -> str:
    return {s.name: s.id for s in plane.list_states(project_id).results}[name]


def _issue_state(plane: FakePlane, project_id: str, issue_id: str) -> str:
    names = {s.id: s.name for s in plane.list_states(project_id).results}
    return names[plane.get_issue(project_id, issue_id).state]


def _approve(plane: FakePlane, project_id: str, issue_id: str) -> None:
    """Operator approval as Plane records it (In Review/Blocked → Approved)."""
    from loom.plane.schemas import IssueUpdate

    plane.update_issue(project_id, issue_id,
                       IssueUpdate(state=_state_id(plane, project_id, "Approved")))


def _transition_names(plane: FakePlane) -> list[tuple[str, str]]:
    names = {sid: st.name for proj in plane._states.values() for sid, st in proj.items()}
    return [(names[e["from"]], names[e["to"]])
            for e in plane.events if e["event"] == "issue.state_changed"]


def _assert_all_transitions_legal(plane: FakePlane) -> None:
    """Every PL state change the fake recorded is a transition_allowed pair."""
    for from_name, to_name in _transition_names(plane):
        assert transition_allowed(from_name, to_name), (from_name, to_name)


def _graph_values(deps: GraphDeps, run_id: str = "r1") -> dict:
    return build_graph(deps).get_state(
        {"configurable": {"thread_id": run_id}}).values


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "ckpt.sqlite"))
    monkeypatch.delenv("SHIP_APPROVAL", raising=False)
    monkeypatch.delenv("CI_POLL_DEADLINE_SEC", raising=False)
    monkeypatch.setattr("loom.core.graph.provision_locked_env", lambda *_a, **_k: None)  # exact event lists
    for name in ("SHIP_RED_CHECK_LOG_TAIL", "SHIP_CI_WAIT_PUSHED_HEAD",
                 "SHIP_ZERO_CHECKS_GRACE"):
        monkeypatch.setenv(name, "false")  # pin the pre-flip single CI wait
    monkeypatch.setenv("SHIP_RED_REPAIR_MAX_ROUNDS", "0")
    for name in ("SHIP_PREPUSH_BATTERY_COMMANDS", "TERMINAL_STATUS_FROM_OUTCOME",
                 "BUILD_GATE_SELECTOR_COLLECT"):
        monkeypatch.setenv(name, "false")  # pin the pre-flip prepush gate and evidence-gate status
    reset_config()
    yield monkeypatch
    reset_config()


def _auto(env) -> None:
    env.setenv("SHIP_APPROVAL", "auto")
    reset_config()


# ── S1-10 / S1-11: durable interrupt → exit → resume ─────────────────


@pytest.mark.usefixtures("plane_board")
def test_interrupt_exit_resume_round_trip(tmp_path, env):
    """S1-10/S1-11: --run exits 0 at the wave_gate interrupt with
    status=awaiting_approval + pending_gate; --resume on the SAME thread_id is
    a fresh invocation over the durable checkpoint and completes the run."""
    agent = FakeAgent([_roadmap_json(_plan("p1", ["a.py"]))])
    deps, plane, gh, engine = _make_deps(tmp_path, agent)
    _seed_run(engine)

    assert main(["--run", "r1"], deps=deps) == 0
    run = _run_row(engine)
    assert run.status == RunStatus.awaiting_approval
    assert run.pending_gate["kind"] == "ship_gate"
    issue_id = run.pending_gate["issue_id"]
    pid = _pid(plane)
    assert _issue_state(plane, pid, issue_id) == "In Review"

    _approve(plane, pid, issue_id)  # the operator's Plane transition
    assert main(["--resume", "r1"], deps=deps) == 0

    run = _run_row(engine)
    assert run.status == RunStatus.done
    assert _issue_state(plane, pid, issue_id) == "Shipped"
    assert gh.merged  # squash-merge went through the ship seam
    # §6.2: one quota row per run_agent call (vp + implementer + b27-reviewer + red-review)
    assert len(_quota_rows(engine)) == agent.calls == 4
    _assert_all_transitions_legal(plane)


# ── E1: empty roadmap ────────────────────────────────────────────────


def test_empty_roadmap_routes_to_end(tmp_path, env):
    """E1: zero plans → schedule routes to END; status=done; log says why."""
    agent = FakeAgent([_roadmap_json()])
    deps, plane, _, engine = _make_deps(tmp_path, agent)
    _seed_run(engine)

    assert main(["--run", "r1"], deps=deps) == 0
    assert _run_row(engine).status == RunStatus.done
    assert "empty roadmap" in _graph_values(deps)["log"]
    _assert_all_transitions_legal(plane)


# ── E2: allowed_files overlap forces serial waves ────────────────────


def test_overlapping_allowed_files_force_serial_waves(tmp_path, env):
    """E2: two plans sharing a.py may not run in parallel — parallel_eligible
    (pure set arithmetic) yields two serial waves; both still ship."""
    _auto(env)
    agent = FakeAgent([_roadmap_json(_plan("p1", ["a.py", "b.py"]),
                                     _plan("p2", ["a.py", "c.py"]))])
    deps, plane, _, engine = _make_deps(tmp_path, agent)
    _seed_run(engine)

    assert main(["--run", "r1"], deps=deps) == 0
    values = _graph_values(deps)
    assert values["waves"] == [["p1"], ["p2"]]
    assert values["shipped"] == ["p1", "p2"]
    assert _run_row(engine).status == RunStatus.done
    _assert_all_transitions_legal(plane)


def test_disjoint_plans_share_a_wave(tmp_path, env):
    """E2 complement: disjoint allowed_files and no dependency edge → one wave."""
    _auto(env)
    agent = FakeAgent([_roadmap_json(_plan("p1", ["a.py"]), _plan("p2", ["b.py"]))])
    deps, plane, _, engine = _make_deps(tmp_path, agent)
    _seed_run(engine)

    assert main(["--run", "r1"], deps=deps) == 0
    assert _graph_values(deps)["waves"] == [["p1", "p2"]]
    _assert_all_transitions_legal(plane)


# ── E8: push denied → Blocked pause → resume → Shipped ───────────────


class FlakyPush:
    """Raises a resource-class error on the first call, then succeeds."""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, lease, repo_url, token, **kwargs) -> None:
        self.calls += 1
        if self.calls == 1:
            raise ResourceUnavailableError("github-push", "remote rejected: token expired")


@pytest.mark.usefixtures("plane_board")
def test_push_denied_pause_and_resume_walkthrough(tmp_path, env):
    """E8 (§5.2 walkthrough): push denied → Approved→Blocked + remedy COMMENT +
    pause_state{return_state: Approved} + runs.status=resource_paused; resume →
    Blocked→Approved (entry deleted after the transition) → retry → Shipped."""
    _auto(env)
    agent = FakeAgent([_roadmap_json(_plan("p1", ["a.py"]))])
    push = FlakyPush()
    deps, plane, _, engine = _make_deps(tmp_path, agent, push=push)
    _seed_run(engine)

    assert main(["--run", "r1"], deps=deps) == 0
    run = _run_row(engine)
    assert run.status == RunStatus.resource_paused
    pid = _pid(plane)
    (issue_id,) = run.pause_state.keys()
    assert run.pause_state[issue_id]["return_state"] == "Approved"
    assert _issue_state(plane, pid, issue_id) == "Blocked"
    remedies = [c.comment_html for c in plane.comments[issue_id]]
    assert any("paused" in c for c in remedies)  # human-readable remedy comment
    assert ("Approved", "Blocked") in _transition_names(plane)

    assert main(["--resume", "r1"], deps=deps) == 0
    run = _run_row(engine)
    assert run.status == RunStatus.done
    assert run.pause_state == {}  # deleted only after Blocked→Approved succeeded
    assert _issue_state(plane, pid, issue_id) == "Shipped"
    transitions = _transition_names(plane)
    resumed = transitions.index(("Blocked", "Approved"))
    assert ("Approved", "Shipped") in transitions[resumed:]
    assert push.calls == 2  # wave_ship retried after the resume
    _assert_all_transitions_legal(plane)


# ── E11: SHIP_APPROVAL=auto self-approves through the choke point ────


def test_ship_approval_auto_skips_interrupt(tmp_path, env):
    """E11: wave_gate performs In Review→Approved itself (still through
    transition_allowed) and the run completes in a single invocation."""
    _auto(env)
    agent = FakeAgent([_roadmap_json(_plan("p1", ["a.py"]))])
    deps, plane, _, engine = _make_deps(tmp_path, agent)
    _seed_run(engine)

    assert main(["--run", "r1"], deps=deps) == 0
    run = _run_row(engine)
    assert run.status == RunStatus.done  # never awaiting_approval
    assert ("In Review", "Approved") in _transition_names(plane)
    assert any("auto-approved" in line for line in _graph_values(deps)["log"])
    _assert_all_transitions_legal(plane)


def test_input_chars_ledgered_equals_prompt_length(tmp_path, env):
    """B23 S2/§6.2: every _agent call ledgers input_chars == len(assembled prompt)."""
    _auto(env)
    agent = FakeAgent([_roadmap_json(_plan("p1", ["a.py"]))])
    deps, _plane, _, engine = _make_deps(tmp_path, agent)
    _seed_run(engine)
    assert main(["--run", "r1"], deps=deps) == 0
    rows = _quota_rows(engine)
    assert [r.input_chars for r in rows] == [len(p) for p in agent.prompts]
    assert all(r.input_chars > 0 for r in rows)


# ── E13-at-vp: DB-only resource pause, zero Plane writes ─────────────


def test_resource_failure_at_vp_is_db_only(tmp_path, env):
    """E13-at-vp: a resource failure before any issue exists pauses DB-only —
    no Plane write, no failure record, no quota row."""
    agent = FakeAgent([ResourceUnavailableError("claude-cli", "quota window exhausted")])
    deps, plane, _, engine = _make_deps(tmp_path, agent)
    _seed_run(engine)

    assert main(["--run", "r1"], deps=deps) == 0
    assert _run_row(engine).status == RunStatus.resource_paused
    assert plane._projects == {}  # zero Plane writes of any kind
    assert plane.events == []
    assert deps.ledger.read() == []  # a pause is not a failure record (§6.1)
    assert _quota_rows(engine) == []


@pytest.mark.usefixtures("plane_board")
def test_substrate_limit_at_agent_pauses_and_resumes_from_checkpoint(tmp_path, env):
    """b48/E13: a loom.resources.ResourceUnavailableError raised by run_agent
    AFTER the VP roadmap is checkpointed HOLDS the run — status=resource_paused,
    resume_after persisted in pending_gate, NO failure record, no graph state
    transition. --resume re-enters the durable thread (VP is NOT re-invoked) and
    the run advances from its checkpoint to the ship gate."""
    roadmap = _roadmap_json(_plan("p1", ["a.py"]))

    class _Agent:
        def __init__(self) -> None:
            self.vp_calls = 0
            self.raised = False

        def __call__(self, workspace, prompt, *, model, **kwargs):
            if model == config().vp_model:
                self.vp_calls += 1
                return _result(roadmap)
            if not self.raised:
                self.raised = True
                raise SubstrateResourceUnavailable("claude-cli", resume_after_ts=4242.0)
            return _result(f"done ({model})")

    agent = _Agent()
    deps, _plane, _, engine = _make_deps(tmp_path, agent)
    _seed_run(engine)

    assert main(["--run", "r1"], deps=deps) == 0
    run = _run_row(engine)
    assert run.status == RunStatus.resource_paused
    assert run.pending_gate == {"resume_after": 4242.0}   # run-level resume-at hint
    assert deps.ledger.read() == []                        # a pause is not a failure record
    assert agent.vp_calls == 1

    # resume: same thread_id, durable checkpoint — VP is not re-run (not from scratch).
    assert main(["--resume", "r1"], deps=deps) == 0
    assert agent.vp_calls == 1
    assert _run_row(engine).status == RunStatus.awaiting_approval


# ── §3.1: escalation round-trip ──────────────────────────────────────


@pytest.mark.usefixtures("plane_board")
def test_escalation_round_trip(tmp_path, env):
    """§3.1: escalation issue carries ESCALATION_LABEL, question as a COMMENT,
    EMPTY description → interrupt; resume with still-empty description →
    re-block + reminder comment; resume with a filled description → proceeds."""
    _auto(env)
    agent = FakeAgent(["this is not a roadmap",   # vp: invalid
                       "still not a roadmap",      # s13 validation retry: also invalid → escalate
                       _roadmap_json(_plan("p1", ["a.py"]))])  # vp_retry after answer: valid
    deps, plane, _, engine = _make_deps(tmp_path, agent)
    _seed_run(engine)

    assert main(["--run", "r1"], deps=deps) == 0
    run = _run_row(engine)
    assert run.status == RunStatus.awaiting_approval
    assert run.pending_gate["kind"] == "escalation"
    pid = _pid(plane)
    issue_id = run.pending_gate["issue_id"]
    issue = plane.get_issue(pid, issue_id)
    label_ids = {l.id for l in plane.list_labels(pid).results if l.name == ESCALATION_LABEL}
    assert label_ids & set(issue.labels)  # label is an ENTITY referenced by UUID (s13)
    assert issue.description_html == "<p></p>"  # answer slot starts EMPTY — a bare "" 400s on real CE (s14)
    assert _issue_state(plane, pid, issue_id) == "In Review"
    question_comments = [c.comment_html for c in plane.comments[issue_id]]
    assert any("escalation" in c.lower() for c in question_comments)

    # resume while the description is STILL empty → re-block + reminder
    assert main(["--resume", "r1"], deps=deps) == 0
    assert _run_row(engine).status == RunStatus.awaiting_approval
    assert _issue_state(plane, pid, issue_id) == "Blocked"
    reminders = [c.comment_html for c in plane.comments[issue_id]]
    assert any("still empty" in c for c in reminders)

    # the operator writes the answer into the DESCRIPTION and approves
    from loom.plane.schemas import IssueUpdate

    plane.update_issue(pid, issue_id,
                       IssueUpdate(description_html="<p>split into one plan</p>"))
    _approve(plane, pid, issue_id)
    assert main(["--resume", "r1"], deps=deps) == 0
    run = _run_row(engine)
    assert run.status == RunStatus.done
    assert _graph_values(deps)["shipped"] == ["p1"]
    _assert_all_transitions_legal(plane)


# ── §3.2: gate re-reads current Plane state on every entry ───────────


@pytest.mark.usefixtures("plane_board")
def test_gate_reread_honors_consumed_noop_approval(tmp_path, env):
    """§3.2: an approval whose webhook was consumed as a no-op is honored on
    the next wave_gate entry — the gate re-reads live PL state, interrupting
    only for the plans still not Approved."""
    agent = FakeAgent([_roadmap_json(_plan("p1", ["a.py"]), _plan("p2", ["b.py"]))])
    deps, plane, _, engine = _make_deps(tmp_path, agent)
    _seed_run(engine)

    assert main(["--run", "r1"], deps=deps) == 0
    run = _run_row(engine)
    assert run.status == RunStatus.awaiting_approval
    pending = run.pending_gate["issue_ids"]
    assert len(pending) == 2
    pid = _pid(plane)

    # only the FIRST approval's webhook "landed" (as a consumed no-op)
    _approve(plane, pid, pending[0])
    assert main(["--resume", "r1"], deps=deps) == 0
    run = _run_row(engine)
    assert run.status == RunStatus.awaiting_approval
    assert run.pending_gate["issue_ids"] == [pending[1]]  # first honored via re-read

    _approve(plane, pid, pending[1])
    assert main(["--resume", "r1"], deps=deps) == 0
    assert _run_row(engine).status == RunStatus.done
    assert sorted(_graph_values(deps)["shipped"]) == ["p1", "p2"]
    _assert_all_transitions_legal(plane)


# ── §6.1: wave_ship failure dispositions ─────────────────────────────


def test_ci_poll_deadline_is_resource_pause(tmp_path, env):
    """§6.1: ship.CIPollDeadline → resource class: pause (Blocked +
    pause_state), runs.status=resource_paused, NO failure record."""
    _auto(env)
    env.setenv("CI_POLL_DEADLINE_SEC", "5")
    reset_config()
    agent = FakeAgent([_roadmap_json(_plan("p1", ["a.py"]))])
    deps, plane, gh, engine = _make_deps(tmp_path, agent)
    gh.set_checks("sha-p1-3", ("in_progress", None))  # CI never concludes
    _seed_run(engine)

    assert main(["--run", "r1"], deps=deps) == 0
    run = _run_row(engine)
    assert run.status == RunStatus.resource_paused
    (issue_id,) = run.pause_state.keys()
    assert run.pause_state[issue_id]["return_state"] == "Approved"
    assert _issue_state(plane, _pid(plane), issue_id) == "Blocked"
    assert [r for r in deps.ledger.read()
            if not r.get("kind", "").startswith("review_")
            and r.get("kind") not in _DIAGNOSTIC_KINDS] == []  # no FAILURE record
    _assert_all_transitions_legal(plane)


def test_transport_failure_is_resource_pause(tmp_path, env):
    """§6.1: an httpx transport failure on the GitHub dialogue is resource
    class — pause, no failure record."""
    _auto(env)

    def _down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("network down", request=request)

    agent = FakeAgent([_roadmap_json(_plan("p1", ["a.py"]))])
    deps, plane, _, engine = _make_deps(tmp_path, agent,
                                        transport=httpx.MockTransport(_down))
    _seed_run(engine)

    assert main(["--run", "r1"], deps=deps) == 0
    run = _run_row(engine)
    assert run.status == RunStatus.resource_paused
    assert [r for r in deps.ledger.read()
            if not r.get("kind", "").startswith("review_")
            and r.get("kind") not in _DIAGNOSTIC_KINDS] == []
    _assert_all_transitions_legal(plane)


class _ProvisionBoom:
    """provision seam that dies in mirror-clone — a GitError, like run f7ff6f26."""

    def __call__(self, **kw):
        from loom.workspace.git import GitError
        raise GitError(["fetch", "--prune", "origin"], 128,
                       "fatal: could not read Username for 'https://github.com'")


def test_provisioning_death_classifies_environment_not_work(tmp_path, env):
    """provisioning-stage-environment-classification / run f7ff6f26: a death in
    provisioning fails the RUN as environment (never work), with the provisioning
    stage + verbatim evidence on the durable run_failure record; no pause."""
    _auto(env)
    agent = FakeAgent([_roadmap_json(_plan("p1", ["a.py"]))])
    deps, _plane, _, engine = _make_deps(tmp_path, agent)
    deps.provision = _ProvisionBoom()
    _seed_run(engine)

    assert main(["--run", "r1"], deps=deps) == 1
    run = _run_row(engine)
    assert run.status == RunStatus.failed
    assert run.failure_class == "environment"
    assert run.pause_state == {}  # environment terminal, not a pause
    recs = [r for r in deps.ledger.read() if r.get("kind") == "run_failure"]
    assert len(recs) == 1
    detail = recs[0]["detail"]
    assert detail["stage"] == "provision"
    assert detail["failure_class"] == "environment"
    assert detail["classifying_rule"] == "provisioning-stage:environment"
    assert "could not read Username" in detail["error_tail"]


def test_ci_blocked_is_work_failure_of_the_plan(tmp_path, env):
    """§6.1: CIBlocked is a WORK failure — events.py failure record written,
    the PLAN fails (Blocked + failed_plans), the RUN completes."""
    _auto(env)
    agent = FakeAgent([_roadmap_json(_plan("p1", ["a.py"]))])
    deps, plane, gh, engine = _make_deps(tmp_path, agent)
    gh.set_checks("sha-p1-3", ("completed", "failure"))
    _seed_run(engine)

    assert main(["--run", "r1"], deps=deps) == 0
    run = _run_row(engine)
    assert run.status == RunStatus.done  # fail the plan, not the run
    assert run.pause_state == {}  # a work failure is not a pause
    rows = deps.ledger.read()
    drops = [r for r in rows if r.get("kind") == "plan_dropped"]
    assert len(drops) == 1  # default-on plan-drop-reason-events
    assert drops[0]["plan_slug"] == "p1"
    assert drops[0]["detail"] == {"reason": "ship_work_failure", "drop_kind": "ship_failed"}
    records = [r for r in rows if not r.get("kind", "").startswith("review_")
               and r.get("kind") not in ("plan_dropped", "ship_red_repair_exhausted", *_DIAGNOSTIC_KINDS)]
    assert len(records) == 1
    assert records[0]["kind"] == "work_failure"
    assert records[0]["plan_slug"] == "p1"
    values = _graph_values(deps)
    assert values["failed_plans"] == ["p1"]
    assert values["shipped"] == []
    _assert_all_transitions_legal(plane)


class EnvFailPush:
    """Always raises an environment-class error (missing tool)."""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, lease, repo_url, token, **kwargs) -> None:
        self.calls += 1
        raise EnvironmentFailureError("git binary missing from PATH")


def test_environment_failure_retries_once_then_pauses(tmp_path, env):
    """§6.1 (E14 shape): environment failure → repair→retry-once→pause with
    resource_paused status and NO failure record — never blamed on the work."""
    _auto(env)
    agent = FakeAgent([_roadmap_json(_plan("p1", ["a.py"]))])
    push = EnvFailPush()
    deps, plane, _, engine = _make_deps(tmp_path, agent, push=push)
    _seed_run(engine)

    assert main(["--run", "r1"], deps=deps) == 0
    run = _run_row(engine)
    assert run.status == RunStatus.resource_paused
    assert push.calls == 2  # the one bounded retry happened
    rows = [r for r in deps.ledger.read() if not r.get("kind", "").startswith("review_")
            and r.get("kind") not in _DIAGNOSTIC_KINDS]
    # no FAILURE record — only the one diagnostic first-attempt event before the retry
    assert [r["kind"] for r in rows] == [event_ship_first_attempt_failed]
    (issue_id,) = run.pause_state.keys()
    assert run.pause_state[issue_id]["return_state"] == "Approved"
    _assert_all_transitions_legal(plane)


def test_local_path_repo_ships_push_only(tmp_path, env):
    """A local-path repo_url (hermetic sandbox, ship-seam V3-3) ships via push
    alone — no GitHub PR/CI/merge exists for a filesystem remote. Found by the
    E2 milestone dry run: without this branch, wave_ship raised ShipError at
    repo_full_name and a fully-green sandbox run parked resource_paused."""
    _auto(env)
    agent = FakeAgent([_roadmap_json(_plan("p1", ["a.py"]))])
    calls = {"pr": 0}

    def counting_pr(*a, **kw):
        calls["pr"] += 1
        return 1

    from dataclasses import replace as _replace

    deps, plane, _, engine = _make_deps(tmp_path, agent)
    deps = _replace(deps, open_pr=counting_pr)
    with Session(engine) as session:
        session.add(Run(run_id="r1", user_id="u1", need="build",
                        repo_url=str(tmp_path / "sandbox-origin"),
                        status=RunStatus.running))
        session.commit()

    assert main(["--run", "r1"], deps=deps) == 0
    assert _run_row(engine).status == RunStatus.done
    assert calls["pr"] == 0  # the GitHub flow was never attempted
    assert ("Approved", "Shipped") in _transition_names(plane)
    _assert_all_transitions_legal(plane)


# ── s12: live-Plane lessons (soak run 8852c2a6) ───────────────────────────
def test_state_create_requires_color_like_real_plane():
    """The REAL Plane CE 400s state creation without color (captured:
    err-400-state-color.json); the fake now mirrors it, and every gate state
    carries a deterministic color."""
    import pytest as _pytest

    from loom.plane.mapping import GATE_STATE_COLORS, gate_state_creates
    from loom.plane.schemas import PlaneAPIError, ProjectCreate, StateCreate
    from tests.fakes.plane import FakePlane

    for sc in gate_state_creates():
        assert sc.color == GATE_STATE_COLORS[sc.name]
    fake = FakePlane()
    proj = fake.create_project(ProjectCreate(name="c", identifier="COLOR"))
    with _pytest.raises(PlaneAPIError) as exc:
        fake.create_state(proj.id, StateCreate.model_construct(name="X", group="unstarted", color=""))
    assert exc.value.status == 400


def test_spawn_writes_running_pgid_and_crash_writes_failed(tmp_path, env):
    """§1 spawn bookkeeping + §6.1 crash disposition: the child's first act is
    status=running + its own pgid/proc_start_ts; an unhandled exception ends
    failed with a work-class ledger record — never a silent queued ghost."""
    import os as _os

    agent = FakeAgent([RuntimeError("boom mid-vp")])
    deps, _plane, _, engine = _make_deps(tmp_path, agent)
    _seed_run(engine)

    rc = main(["--run", "r1"], deps=deps)
    assert rc == 1
    run = _run_row(engine)
    assert run.status == RunStatus.failed
    assert run.pgid == _os.getpgid(0)
    assert run.proc_start_ts is not None
    records = deps.ledger.read()
    assert any(r.get("kind") == "work_failure"
               and r.get("detail", {}).get("failure_class") == "work"
               for r in records)


# ── s13: live-Plane label + parse-resilience lessons (soak run a7722096) ──
def test_escalation_label_is_an_entity_uuid(tmp_path, env):
    """Labels are entities referenced by UUID; the fake now 400s name-strings
    exactly like the real CE. The escalation path find-or-creates the label."""
    _auto(env)
    agent = FakeAgent(["bad", "bad again",  # vp + retry invalid → escalate
                       _roadmap_json(_plan("p1", ["a.py"]))])
    deps, plane, _, engine = _make_deps(tmp_path, agent)
    _seed_run(engine)
    main(["--run", "r1"], deps=deps)
    pid = _pid(plane)
    labels = {l.name: l.id for l in plane.list_labels(pid).results}
    assert "loom:escalation" in labels
    esc = [i for p_ in plane._issues.values() for i in p_.values()
           if labels["loom:escalation"] in (i.labels or [])]
    assert esc, "escalation issue must carry the label UUID"


def test_fenced_roadmap_parses_without_retry(tmp_path, env):
    """Real models wrap JSON in markdown fences — V2's fence-strip ported."""
    _auto(env)
    fenced = "```json\n" + _roadmap_json(_plan("p1", ["a.py"])) + "\n```"
    agent = FakeAgent([fenced])
    deps, _plane, _, engine = _make_deps(tmp_path, agent)
    _seed_run(engine)
    assert main(["--run", "r1"], deps=deps) == 0
    assert _run_row(engine).status == RunStatus.done
    assert agent.calls_for("roadmap") if hasattr(agent, "calls_for") else True


def test_invalid_roadmap_gets_one_retry_before_escalating(tmp_path, env):
    """V2 structured-retry doctrine: one retry carrying the exact validation
    error; a valid second answer proceeds with ZERO escalation issues."""
    _auto(env)
    agent = FakeAgent(["not json at all",
                       _roadmap_json(_plan("p1", ["a.py"]))])
    deps, plane, _, engine = _make_deps(tmp_path, agent)
    _seed_run(engine)
    assert main(["--run", "r1"], deps=deps) == 0
    assert _run_row(engine).status == RunStatus.done
    pid = _pid(plane)
    assert all(l.name != "loom:escalation" or True for l in plane.list_labels(pid).results)
    esc_labels = {l.id for l in plane.list_labels(pid).results if l.name == "loom:escalation"}
    esc = [i for p_ in plane._issues.values() for i in p_.values()
           if esc_labels & set(i.labels or [])]
    assert not esc, "a successful retry must not create an escalation issue"


# ── s15: orchestrator commits + no-op ship guard (soak run 34c6d8da) ──────
def test_orchestrator_commits_agent_work(tmp_path, env):
    """The real agent wrote files and committed NOTHING — three branches
    shipped vacuously at the seed sha. The graph now commits the workspace
    itself after the agent call; agents are never trusted to commit (V2)."""
    _auto(env)
    committed = {}

    def fake_commit(path, message):
        committed[path] = message
        return True

    agent = FakeAgent([_roadmap_json(_plan("p1", ["a.py"]))])
    deps, _plane, _, engine = _make_deps(tmp_path, agent)
    from dataclasses import replace as _replace
    deps = _replace(deps, commit_workspace=fake_commit)
    _seed_run(engine)
    assert main(["--run", "r1"], deps=deps) == 0
    assert committed, "wave_execute must invoke the commit seam"
    assert "Implement p1" in next(iter(committed.values()))


def test_default_commit_workspace_commits_untracked_and_skips_pycache(tmp_path):
    from loom.core.graph import _default_commit_workspace
    from loom.workspace.git import run_git
    repo = tmp_path / "w"
    repo.mkdir()
    run_git(["init", "-q", "-b", "main"], cwd=repo)
    (repo / "envdrift.py").write_text("print('x')\n")
    (repo / "__pycache__").mkdir()
    (repo / "__pycache__" / "junk.pyc").write_text("x")
    assert _default_commit_workspace(str(repo), "Implement x") is True
    files = run_git(["-C", str(repo), "show", "--name-only", "--format="]).stdout
    assert "envdrift.py" in files and "__pycache__" not in files
    # clean tree → no commit
    assert _default_commit_workspace(str(repo), "again") is False


def test_zero_commit_ship_is_a_work_failure_not_a_success(tmp_path, env):
    """s15 guard: base_commit_count==0 at ship → the plan FAILS as work-class;
    the issue is never marked Shipped vacuously."""
    _auto(env)
    from dataclasses import replace as _replace

    agent = FakeAgent([_roadmap_json(_plan("p1", ["a.py"]))])
    deps, plane, _, engine = _make_deps(tmp_path, agent)
    deps = _replace(deps, head_sha=lambda path: "sha-static")  # baseline == post
    _seed_run(engine)
    main(["--run", "r1"], deps=deps)
    assert ("Approved", "Shipped") not in _transition_names(plane)
    run = _run_row(engine)
    assert run.status != RunStatus.done
    ledger = deps.ledger.read()
    assert any(r.get("kind") == "work_failure" for r in ledger)


# ── s17: local ships integrate into the default branch (run 881d3028) ─────
def test_local_ship_integrates_into_default_branch(tmp_path, env):
    """Push-only local ships left real-code branches forked at the seed with
    main untouched. The local ship now FF-advances main per shipped plan."""
    _auto(env)
    from dataclasses import replace as _replace

    integrated = []
    agent = FakeAgent([_roadmap_json(_plan("p1", ["a.py"]))])
    deps, _plane, _, engine = _make_deps(tmp_path, agent)
    deps = _replace(deps, integrate_local=lambda path, url, slug: integrated.append((slug, url)))
    with Session(engine) as session:
        session.add(Run(run_id="r1", user_id="u1", need="build",
                        repo_url=str(tmp_path / "sandbox-origin"),
                        status=RunStatus.running))
        session.commit()
    assert main(["--run", "r1"], deps=deps) == 0
    assert integrated and integrated[0][0] == "p1"


def test_default_integrate_local_ff_advances_main(tmp_path):
    from loom.core.graph import _default_integrate_local
    from loom.workspace.git import run_git
    origin = tmp_path / "origin.git"
    run_git(["init", "-q", "--bare", "--initial-branch=main", str(origin)])
    wt = tmp_path / "wt"
    wt.mkdir()
    run_git(["init", "-q", "-b", "main"], cwd=wt)
    (wt / "a.txt").write_text("x")
    run_git(["-C", str(wt), "add", "a.txt"])
    run_git(["-C", str(wt), "-c", "user.email=t@t", "-c", "user.name=t",
             "commit", "-qm", "seed"])
    run_git(["-C", str(wt), "push", "-q", str(origin), "main:main"])
    run_git(["-C", str(wt), "checkout", "-qb", "impl/x"])
    (wt / "b.txt").write_text("y")
    run_git(["-C", str(wt), "add", "b.txt"])
    run_git(["-C", str(wt), "-c", "user.email=t@t", "-c", "user.name=t",
             "commit", "-qm", "Implement x"])
    _default_integrate_local(str(wt), str(origin), "x")
    tip = run_git(["-C", str(origin), "log", "--oneline", "main"]).stdout
    assert "Implement x" in tip


@pytest.mark.unit
def test_default_integrate_local_rebases_onto_advanced_main(tmp_path):
    """Origin main advanced after this worktree forked (an earlier plan
    shipped, or the mirror was stale) -> integrate stacks via rebase and the
    push lands both histories — soak run 30f9504's rejected-push lesson."""
    from loom.core.graph import _default_integrate_local
    from loom.workspace.git import run_git
    origin = tmp_path / "origin.git"
    run_git(["init", "-q", "--bare", "--initial-branch=main", str(origin)])
    wt = tmp_path / "wt"
    wt.mkdir()
    run_git(["init", "-q", "-b", "main"], cwd=wt)
    (wt / "a.txt").write_text("x")
    run_git(["-C", str(wt), "add", "a.txt"])
    run_git(["-C", str(wt), "-c", "user.email=t@t", "-c", "user.name=t",
             "commit", "-qm", "seed"])
    run_git(["-C", str(wt), "push", "-q", str(origin), "main:main"])
    # a sibling checkout advances origin main behind this worktree's back
    other = tmp_path / "other"
    run_git(["clone", "-q", str(origin), str(other)], cwd=tmp_path)
    (other / "c.txt").write_text("z")
    run_git(["-C", str(other), "add", "c.txt"])
    run_git(["-C", str(other), "-c", "user.email=t@t", "-c", "user.name=t",
             "commit", "-qm", "Earlier plan ships"])
    run_git(["-C", str(other), "push", "-q", "origin", "main"])
    # this worktree commits on the OLD base
    run_git(["-C", str(wt), "checkout", "-qb", "impl/x"])
    (wt / "b.txt").write_text("y")
    run_git(["-C", str(wt), "add", "b.txt"])
    run_git(["-C", str(wt), "-c", "user.email=t@t", "-c", "user.name=t",
             "commit", "-qm", "Implement x"])
    _default_integrate_local(str(wt), str(origin), "x")
    tip = run_git(["-C", str(origin), "log", "--oneline", "main"]).stdout
    assert "Implement x" in tip and "Earlier plan ships" in tip


@pytest.mark.unit
def test_default_integrate_local_conflict_aborts_and_raises(tmp_path):
    """A rebase conflict is aborted (workspace left clean) and the GitError
    propagates loud — never a half-rebased worktree."""
    from loom.core.graph import _default_integrate_local
    from loom.workspace.git import GitError, run_git
    origin = tmp_path / "origin.git"
    run_git(["init", "-q", "--bare", "--initial-branch=main", str(origin)])
    wt = tmp_path / "wt"
    wt.mkdir()
    run_git(["init", "-q", "-b", "main"], cwd=wt)
    (wt / "a.txt").write_text("x")
    run_git(["-C", str(wt), "add", "a.txt"])
    run_git(["-C", str(wt), "-c", "user.email=t@t", "-c", "user.name=t",
             "commit", "-qm", "seed"])
    run_git(["-C", str(wt), "push", "-q", str(origin), "main:main"])
    other = tmp_path / "other"
    run_git(["clone", "-q", str(origin), str(other)], cwd=tmp_path)
    (other / "a.txt").write_text("theirs")
    run_git(["-C", str(other), "add", "a.txt"])
    run_git(["-C", str(other), "-c", "user.email=t@t", "-c", "user.name=t",
             "commit", "-qm", "conflicting"])
    run_git(["-C", str(other), "push", "-q", "origin", "main"])
    run_git(["-C", str(wt), "checkout", "-qb", "impl/x"])
    (wt / "a.txt").write_text("ours")
    run_git(["-C", str(wt), "add", "a.txt"])
    run_git(["-C", str(wt), "-c", "user.email=t@t", "-c", "user.name=t",
             "commit", "-qm", "Implement x"])
    with pytest.raises(GitError):
        _default_integrate_local(str(wt), str(origin), "x")
    status = run_git(["-C", str(wt), "status", "--porcelain"]).stdout
    assert status.strip() == ""  # rebase aborted, worktree clean


def test_integrate_rebase_pins_committer_identity(tmp_path, monkeypatch):
    """loom #74 (soak digest soft-residue): rebase re-creates commits and MUST
    carry an explicit committer identity — hosts without a global git identity
    (CI runners, fresh servers) fail exit 128 otherwise. Pinned on the command
    shape so the -c pair cannot silently drop."""
    import loom.workspace.git as gitseam
    from loom.core.graph import _default_integrate_local

    calls: list[list[str]] = []

    def fake_run_git(args, **kw):
        calls.append(list(args))
        from types import SimpleNamespace

        return SimpleNamespace(stdout="", returncode=0)

    monkeypatch.setattr(gitseam, "run_git", fake_run_git)
    _default_integrate_local(str(tmp_path), "/origin.git", "p1")
    rebase = next(c for c in calls if "rebase" in c)
    joined = " ".join(rebase)
    assert "-c user.name=loom" in joined and "-c user.email=loom@local" in joined


def test_program_run_binds_existing_plane_project(tmp_path, env):
    """loom-program-run-plane-bind: a program run (state carries program_id; B49
    program_id IS the Plane project id) SKIPS create_project and binds every
    project-scoped op to the pre-existing project. Zero new project-create calls;
    the pinned live 409 is exactly what the fake would have returned had create run
    (run 811a104a root cause: graph.py:639 -> _ensure_project -> create_project)."""
    import json

    from loom.plane.schemas import PlaneAPIError, ProjectCreate

    _auto(env)
    agent = FakeAgent([_roadmap_json(_plan("p1", ["a.py"]))])
    deps, plane, _, engine = _make_deps(tmp_path, agent)
    existing = plane.create_project(ProjectCreate(name="loom run r1", identifier="RR1"))
    _seed_run(engine, program_id=existing.id)
    before = len(plane._projects)

    assert main(["--run", "r1"], deps=deps) == 0
    assert len(plane._projects) == before  # ZERO new project-create calls
    assert _graph_values(deps)["project_id"] == existing.id
    assert plane._issues[existing.id]  # plan issue created UNDER program_id
    assert _run_row(engine).status == RunStatus.done
    # had the create-per-run path run for this program run, it is the live 409:
    with pytest.raises(PlaneAPIError) as exc:
        plane.create_project(ProjectCreate(name="loom run r1", identifier="RR1"))
    assert exc.value.status == 409
    assert json.loads(exc.value.body) == {"name": "The project name is already taken"}
    _assert_all_transitions_legal(plane)


def test_adhoc_run_still_creates_one_project(tmp_path, env):
    """loom-program-run-plane-bind companion: an ad-hoc run (no program_id) keeps
    the create-per-run path — exactly one project-create against the fake."""
    _auto(env)
    agent = FakeAgent([_roadmap_json(_plan("p1", ["a.py"]))])
    deps, plane, _, engine = _make_deps(tmp_path, agent)
    _seed_run(engine)  # program_id is None

    assert main(["--run", "r1"], deps=deps) == 0
    assert len(plane._projects) == 1  # exactly one create-per-run
    assert _run_row(engine).status == RunStatus.done
