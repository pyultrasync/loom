"""B45 red-review assembly tests (SIMULATION: B45). Hermetic: injected fakes, no network, no subprocess."""

from __future__ import annotations

import json
from dataclasses import replace as _replace
from pathlib import Path

import pytest
from sqlmodel import Session, select

from loom.config import config, reset_config
from loom.core.contracts import PlanContract, RoadmapContract
from loom.core.events import EventLedger
from loom.core.graph import GraphDeps, build_graph
from loom.core.graph_main import main
from loom.core.transports import AgentResult, TokenUsage
from loom.plane.mapping import transition_allowed
from loom.storage import QuotaLedger, Run, RunStatus, init_db, make_engine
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


# ── helpers (verbatim from tests/test_graph_gates.py) ────────────────


def _result(text: str) -> AgentResult:
    return AgentResult(text=text, usage=TokenUsage(input_tokens=3, output_tokens=4))


def _plan(slug: str, files: list[str], depends_on: list[str] | None = None) -> PlanContract:
    return PlanContract(slug=slug, title=f"Plan {slug}", objective="obj",
                        allowed_files=files, depends_on=depends_on or [])


def _roadmap_json(*plans: PlanContract) -> str:
    return RoadmapContract(need="build", plans=list(plans)).model_dump_json()


def _fake_monotonic():
    tick = {"v": 0.0}

    def monotonic() -> float:
        tick["v"] += 1.0
        return tick["v"]

    return monotonic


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


def _seed_run(engine, run_id: str = "r1") -> None:
    with Session(engine) as session:
        session.add(Run(run_id=run_id, user_id="u1", need="build",
                        repo_url=REPO_URL, status=RunStatus.running))
        session.commit()


def _run_row(engine, run_id: str = "r1") -> Run:
    with Session(engine) as session:
        return session.get(Run, run_id)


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
    monkeypatch.setenv("TERMINAL_STATUS_FROM_OUTCOME", "false")
    reset_config()
    yield monkeypatch
    reset_config()


def _auto(env) -> None:
    env.setenv("SHIP_APPROVAL", "auto")
    reset_config()


# ── B45-specific helpers ──────────────────────────────────────────────


class RedAgent:
    def __init__(self, roadmap, red_responses):
        self.roadmap = roadmap
        self.red = list(red_responses)
        self.calls = []

    def __call__(self, workspace, prompt, *, model, **kw):
        self.calls.append(model)
        if model == config().vp_model:
            return _result(self.roadmap)
        if model == config().reviewer_escalation_model:
            return _result(self.red.pop(0))
        return _result(f'done ({model})')


def _f(sev):
    return json.dumps({'findings': [{'severity': sev, 'file': 'loom/x.py', 'claim': 'c', 'scenario': 's'}]})


_clean = json.dumps({'findings': []})
_roadmap = _roadmap_json(_plan('p1', ['a.py']))


# ── B45 assembly tests ────────────────────────────────────────────────


def test_zero_findings_ships(tmp_path, env):
    _auto(env)
    agent = RedAgent(_roadmap, [_clean])
    deps, plane, gh, engine = _make_deps(tmp_path, agent)
    gh.set_checks('sha-p1-2', ('completed', 'success'))
    _seed_run(engine)
    assert main(['--run', 'r1'], deps=deps) == 0
    values = _graph_values(deps)
    assert values['shipped'] == ['p1']
    assert sum(m == config().reviewer_escalation_model for m in agent.calls) == 1
    assert ('Approved', 'Shipped') in _transition_names(plane)
    _assert_all_transitions_legal(plane)


def test_red_review_row_carries_cache_figures(tmp_path, env):
    """SIMULATION row 7: the red-review quota row stores both cache input figures."""

    class _CacheRedAgent(RedAgent):
        def __call__(self, workspace, prompt, *, model, **kw):
            result = super().__call__(workspace, prompt, model=model, **kw)
            if model != config().reviewer_escalation_model:
                return result
            return result.model_copy(update={'usage': TokenUsage(
                input_tokens=3, output_tokens=4,
                cache_read_input_tokens=5001, cache_creation_input_tokens=702)})

    _auto(env)
    agent = _CacheRedAgent(_roadmap, [_clean])
    deps, _, gh, engine = _make_deps(tmp_path, agent)
    gh.set_checks('sha-p1-2', ('completed', 'success'))
    _seed_run(engine)
    assert main(['--run', 'r1'], deps=deps) == 0
    with Session(engine) as session:
        rows = session.exec(select(QuotaLedger).where(
            QuotaLedger.role == 'reviewer',
            QuotaLedger.model == config().reviewer_escalation_model)).all()
    assert len(rows) == 1
    row = rows[0]
    assert (row.input_tokens, row.cache_read_input_tokens, row.cache_creation_input_tokens) == (
        3, 5001, 702)


@pytest.mark.slow
def test_high_repairs_then_ships(tmp_path, env):
    _auto(env)
    agent = RedAgent(_roadmap, [_f('HIGH'), _clean])
    deps, plane, gh, engine = _make_deps(tmp_path, agent)
    gh.set_checks('sha-p1-3', ('completed', 'success'))
    _seed_run(engine)
    assert main(['--run', 'r1'], deps=deps) == 0
    values = _graph_values(deps)
    assert values['shipped'] == ['p1']
    assert sum(m == config().reviewer_escalation_model for m in agent.calls) == 2
    assert sum(m == config().implementer_model for m in agent.calls) == 2
    records = [r for r in deps.ledger.read() if r.get('kind') == 'review_high_repair']
    assert len(records) == 1 and records[0]['detail']['count'] == 1
    _assert_all_transitions_legal(plane)


@pytest.mark.slow
def test_high_persists_blocks_ship(tmp_path, env):
    _auto(env)
    agent = RedAgent(_roadmap, [_f('HIGH'), _f('HIGH')])
    deps, plane, _, engine = _make_deps(tmp_path, agent)
    _seed_run(engine)
    assert main(['--run', 'r1'], deps=deps) == 0
    values = _graph_values(deps)
    assert values['failed_plans'] == ['p1']
    assert values['shipped'] == []
    assert ('Approved', 'Shipped') not in _transition_names(plane)
    pid = _pid(plane)
    issue_states = {iid: _issue_state(plane, pid, iid) for iid in plane._issues.get(pid, {})}
    assert 'Blocked' in issue_states.values()
    work_failures = [r for r in deps.ledger.read()
                     if r.get('kind') == 'work_failure' and r.get('plan_slug') == 'p1']
    assert work_failures
    assert sum(m == config().implementer_model for m in agent.calls) == 2
    _assert_all_transitions_legal(plane)


@pytest.mark.slow
def test_medium_note_rides_into_pr_body(tmp_path, env):
    _auto(env)
    agent = RedAgent(_roadmap, [_f('MEDIUM')])
    captured = {}

    def capturing_pr(repo, branch, base_branch, title, body, token, **kw):
        captured['body'] = body
        return 1

    deps, plane, gh, engine = _make_deps(tmp_path, agent)
    deps = _replace(deps, open_pr=capturing_pr)
    gh.set_checks('sha-p1-2', ('completed', 'success'))
    _seed_run(engine)
    assert main(['--run', 'r1'], deps=deps) == 0
    assert _graph_values(deps)['shipped'] == ['p1']
    assert 'body' in captured
    assert 'Red-review notes (MEDIUM)' in captured['body']
    assert 'loom/x.py: c' in captured['body']
    _assert_all_transitions_legal(plane)


@pytest.mark.slow
def test_low_finding_logged_only(tmp_path, env):
    _auto(env)
    agent = RedAgent(_roadmap, [_f('LOW')])
    deps, plane, gh, engine = _make_deps(tmp_path, agent)
    gh.set_checks('sha-p1-2', ('completed', 'success'))
    _seed_run(engine)
    assert main(['--run', 'r1'], deps=deps) == 0
    assert _graph_values(deps)['shipped'] == ['p1']
    low_records = [r for r in deps.ledger.read() if r.get('kind') == 'review_low_finding']
    assert low_records and low_records[0]['detail']['file'] == 'loom/x.py'
    work_failures = [r for r in deps.ledger.read() if r.get('kind') == 'work_failure']
    assert not work_failures
    _assert_all_transitions_legal(plane)
