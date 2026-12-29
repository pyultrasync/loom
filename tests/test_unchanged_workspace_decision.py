"""unchanged-workspace-decided-before-gates (DARK, UNCHANGED_WORKSPACE_DECISION): a build that
left the workspace unchanged is decided in _wave_execute BEFORE any build gate or reviewer —
all named deliverables present -> Done (already_delivered); else ONE implementer repair round,
still unchanged/absent -> work failure. Real git in tmpdirs; FakePlane for Plane."""

from __future__ import annotations

from pathlib import Path

import pytest

from loom.config import config, reset_config
from loom.core.contracts import PlanContract
from loom.core.events import EventLedger, event_unchanged_workspace_decided
from loom.core.graph import (
    GraphDeps,
    _default_workspace_changed,
    _wave_execute,
    _wave_red_review,
    _wave_review,
)
from loom.core.graph_main import (
    _completion_has_evidence,
    _gate_failed_terminal,
    _terminal_verdict_from_outcome,
)
from loom.core.transports import AgentResult, TokenUsage
from loom.plan.contracts import FileCensusEntry
from loom.plane.mapping import gate_state_creates, transition_allowed
from loom.plane.schemas import IssueCreate, ProjectCreate
from loom.storage import init_db, make_engine
from loom.switch_registry import SWITCH_REGISTRY
from loom.workspace.git import run_git
from loom.workspace.isolation import Workspace
from tests.conftest import IDENT
from tests.fakes.plane import FakePlane

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _pin_check_commands_withheld_env_off(monkeypatch):
    """Pin CHECK_COMMANDS_WITHHELD_ENV off (it defaults on): these tests assert the host-env
    run_lint / import-smoke call shape and event counts of the switch-off path."""
    from loom.config import reset_config
    monkeypatch.setenv("CHECK_COMMANDS_WITHHELD_ENV", "false")
    reset_config()

_KNOB = "UNCHANGED_WORKSPACE_DECISION"


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "ckpt.sqlite"))
    monkeypatch.delenv(_KNOB, raising=False)
    reset_config()
    yield monkeypatch
    reset_config()


def _switch(env, on: bool) -> None:
    if on:
        env.setenv(_KNOB, "true")
    else:
        env.setenv(_KNOB, "false")
    reset_config()


def _git(repo: Path, *args: str) -> str:
    return run_git(["-C", str(repo), *args]).stdout


def _commit(repo: Path, msg: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, *IDENT, "commit", "-q", "-m", msg)
    return _git(repo, "rev-parse", "HEAD").strip()


def _repo(root: Path, files: dict[str, str]) -> tuple[Path, str]:
    run_git(["init", "-q", "--initial-branch=main", str(root)])
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    return root, _commit(root, "base")


class _RecordingAgent:
    """run_agent seam fake: records the model per call and writes `writes[i]` on call i."""

    def __init__(self, writes: dict[int, str] | None = None) -> None:
        self.models: list[str] = []
        self._writes = writes or {}

    def __call__(self, workspace, prompt, *, model, **kwargs) -> AgentResult:
        idx = len(self.models)
        self.models.append(model)
        rel = self._writes.get(idx)
        if rel:
            f = Path(workspace.path) / rel
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text("implemented\n")
        return AgentResult(text="done", usage=TokenUsage(input_tokens=1, output_tokens=1))


class _Counter:
    def __init__(self) -> None:
        self.calls = 0

    def smoke(self, ws_path, base_sha) -> None:
        self.calls += 1

    def lint(self, cmd, cwd, **kw) -> tuple[int, str]:
        self.calls += 1
        return 0, ""


def _issue_state(plane: FakePlane, pid: str, iid: str) -> str:
    sid = plane.get_issue(pid, iid).state
    return next(s.name for s in plane.list_states(pid).results if s.id == sid)


def _exec(tmp_path, *, census: list[FileCensusEntry], agent: _RecordingAgent):
    tmp_path.mkdir(parents=True, exist_ok=True)
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    plane = FakePlane()
    pid = plane.create_project(ProjectCreate(name="uwd", identifier="UWD")).id
    for sc in gate_state_creates():
        plane.create_state(pid, sc)
    impl = next(s.id for s in plane.list_states(pid).results if s.name == "Implementing")
    iid = plane.create_issue(pid, IssueCreate(name="p1", state=impl)).id
    ledger = EventLedger(tmp_path / "events.jsonl")
    wt, _ = _repo(tmp_path / "wt", {"README.md": "seed\n", "loom/x.py": "x = 1\n"})
    smoke, lint = _Counter(), _Counter()

    def _provision(**kw):
        return Workspace(path=wt, branch="impl/p1", mode="worktree", lease_id="L1")

    deps = GraphDeps(
        plane=plane, engine=engine, run_agent=agent, ledger=ledger, provision=_provision,
        run_lint=lint.lint, import_smoke=smoke.smoke,
        sleep=lambda s: None, monotonic=lambda: 0.0, now=lambda: 0.0)
    state = {
        "user_id": "u1", "run_id": "r1", "repo_url": "/local",
        "waves": [["p1"]], "wave_index": 0, "failed_plans": [],
        "plane_refs": {"p1": {"project_id": pid, "issue_id": iid}},
        "plan_contracts": {"p1": PlanContract(
            slug="p1", title="t", objective="o", allowed_files=["loom/x.py"],
            file_census=census).model_dump()},
        "brief": {"program": "prog", "use_cases": []}, "log": [],
    }
    out = _wave_execute(deps, state)
    return {"out": out, "deps": deps, "ledger": ledger, "plane": plane, "pid": pid,
            "iid": iid, "smoke": smoke, "state": {**state, **out}}


def _decided(ledger: EventLedger) -> list[dict]:
    return [r for r in ledger.read() if r["kind"] == event_unchanged_workspace_decided]


def _reviewer_calls(h, review) -> list[str]:
    agent = _RecordingAgent()
    h["deps"].run_agent = agent
    review(h["deps"], h["state"])
    return agent.models


def test_switch_default_on_registry_and_edges(env):
    """E-UWD-1: default-on (unset reads on), off with 'false'; registered with its fire event; the widened Implementing->Done edge is legal while Blocked->Done stays illegal."""
    assert config().unchanged_workspace_decision is True
    _switch(env, False)
    assert config().unchanged_workspace_decision is False
    assert SWITCH_REGISTRY[_KNOB].fire_event == event_unchanged_workspace_decided
    assert event_unchanged_workspace_decided == "unchanged_workspace_decided"
    assert transition_allowed("Implementing", "Done") is True
    assert transition_allowed("Blocked", "Done") is False


@pytest.mark.parametrize("raw", [None, "", "  "])
def test_switch_default_on_unset_or_blank(env, raw):
    """E-UWD-1: UNCHANGED_WORKSPACE_DECISION is default-on: unset or blank reads on."""
    if raw is None:
        env.delenv(_KNOB, raising=False)
    else:
        env.setenv(_KNOB, raw)
    reset_config()
    assert config().unchanged_workspace_decision is True


@pytest.mark.parametrize("raw", ["0", "false", "no", "off", " FALSE ", "Off"])
def test_switch_explicit_off_honoured(env, raw):
    """E-UWD-1: an explicit off spelling still turns the decision off."""
    env.setenv(_KNOB, raw)
    reset_config()
    assert config().unchanged_workspace_decision is False


@pytest.mark.parametrize("raw", ["true", "1", "on", " TRUE "])
def test_switch_explicit_on_honoured(env, raw):
    """E-UWD-1: an explicit on value keeps the decision on."""
    env.setenv(_KNOB, raw)
    reset_config()
    assert config().unchanged_workspace_decision is True


@pytest.mark.slow
def test_unchanged_with_deliverable_present_is_already_delivered(tmp_path, env):
    """E-UWD-2: unchanged + every named deliverable at HEAD -> Done, no repair, no build gate,
    one typed event; downstream review nodes make zero agent calls."""
    _switch(env, True)
    agent = _RecordingAgent()
    h = _exec(tmp_path, census=[FileCensusEntry(path="loom/x.py", mode="create")], agent=agent)
    assert _issue_state(h["plane"], h["pid"], h["iid"]) == "Done"
    assert h["out"]["already_delivered"] == ["p1"]
    assert h["out"]["failed_plans"] == []
    assert len(agent.models) == 1
    assert h["smoke"].calls == 0
    [ev] = _decided(h["ledger"])
    assert ev["run_id"] == "r1"
    assert ev["plan_slug"] == "p1"
    assert ev["detail"]["decision"] == "already_delivered"
    assert ev["detail"]["deliverables_checked"] == ["loom/x.py"]
    assert ev["detail"]["repair_rounds"] == 0
    assert _reviewer_calls(h, _wave_review) == []
    assert _reviewer_calls(h, _wave_red_review) == []


@pytest.mark.slow
def test_unchanged_absent_repair_exhausted(tmp_path, env):
    """E-UWD-3: absent deliverable and the agent never writes -> exactly one repair round,
    then a work failure (Blocked, failed_plans, record); no build gate, no reviewer."""
    _switch(env, True)
    agent = _RecordingAgent()
    h = _exec(tmp_path, census=[FileCensusEntry(path="loom/new.py", mode="create")], agent=agent)
    assert agent.models == [config().implementer_model] * 2
    [ev] = _decided(h["ledger"])
    assert ev["detail"]["decision"] == "repair_exhausted"
    assert ev["detail"]["absent"] == ["loom/new.py"]
    assert ev["detail"]["repair_rounds"] == 1
    assert ev["detail"]["still_unchanged"] is True
    assert _issue_state(h["plane"], h["pid"], h["iid"]) == "Blocked"
    assert "p1" in h["out"]["failed_plans"]
    failures = [r for r in h["ledger"].read() if r["kind"] == "work_failure"]
    assert [f["detail"]["reason"] for f in failures] == ["unchanged_workspace_repair_exhausted"]
    assert h["smoke"].calls == 0
    assert _reviewer_calls(h, _wave_review) == []


@pytest.mark.slow
def test_unchanged_absent_repair_delivers(tmp_path, env):
    """E-UWD-3b: the repair round writes the absent deliverable -> decision 'repair' and the
    plan continues through today's gates and commit."""
    _switch(env, True)
    agent = _RecordingAgent(writes={1: "loom/new.py"})
    h = _exec(tmp_path, census=[FileCensusEntry(path="loom/new.py", mode="create")], agent=agent)
    [ev] = _decided(h["ledger"])
    assert ev["detail"]["decision"] == "repair"
    assert ev["detail"]["absent"] == []
    assert ev["detail"]["still_unchanged"] is False
    assert len(agent.models) == 2
    assert h["smoke"].calls == 1
    assert h["out"]["failed_plans"] == []
    assert h["out"]["already_delivered"] == []
    assert "committed p1" in h["out"]["log"]


@pytest.mark.slow
def test_unchanged_no_deliverables_named_repairs_then_fails(tmp_path, env):
    """E-UWD-3c: a plan naming no deliverable is never a silent pass -> one repair round,
    event carries deliverables_checked []."""
    _switch(env, True)
    h = _exec(tmp_path, census=[], agent=_RecordingAgent())
    [ev] = _decided(h["ledger"])
    assert ev["detail"]["decision"] == "repair_exhausted"
    assert ev["detail"]["deliverables_checked"] == []
    assert ev["detail"]["repair_rounds"] == 1
    assert "p1" in h["out"]["failed_plans"]


@pytest.mark.slow
def test_changed_workspace_identical_on_and_off(tmp_path, env):
    """E-UWD-4: a build that changed the workspace takes today's path either way: same agent
    sequence, same gate calls, zero decision events, reviewer still runs."""
    seen = []
    for on in (True, False):
        _switch(env, on)
        agent = _RecordingAgent(writes={0: "loom/y.py"})
        h = _exec(tmp_path / str(on), census=[FileCensusEntry(path="loom/y.py", mode="create")],
                  agent=agent)
        assert _decided(h["ledger"]) == []
        reviewers = _reviewer_calls(h, _wave_review)
        assert config().reviewer_model in reviewers
        seen.append((agent.models, h["smoke"].calls, h["out"]["failed_plans"]))
    assert seen[0] == seen[1]


@pytest.mark.slow
def test_switch_off_unchanged_is_todays_behavior(tmp_path, env):
    """E-UWD-5: off -> the unchanged build reaches today's commit warning, no event, no
    already_delivered key, no Implementing->Done, reviewer still called."""
    _switch(env, False)
    h = _exec(tmp_path, census=[FileCensusEntry(path="loom/x.py", mode="create")],
              agent=_RecordingAgent())
    assert "WARNING: no changes to commit for p1" in h["out"]["log"]
    assert "already_delivered" not in h["out"]
    assert _decided(h["ledger"]) == []
    assert _issue_state(h["plane"], h["pid"], h["iid"]) == "Implementing"
    assert config().reviewer_model in _reviewer_calls(h, _wave_review)


def test_graph_main_terminal_reads_already_delivered():
    """E-UWD-6: the existing guarded terminal writer treats already_delivered like shipped."""
    result = {"roadmap": {"plans": [{"slug": "p1"}]}, "already_delivered": ["p1"]}
    assert _terminal_verdict_from_outcome(result, [], program_context=True) == ("done", None, None)
    assert _completion_has_evidence(result, program_context=True) is True
    mixed = {"roadmap": {"plans": [{"slug": "p1"}, {"slug": "p2"}]}, "failed_plans": ["p2"]}
    assert _gate_failed_terminal({**mixed, "already_delivered": ["p1"]}) is False
    assert _gate_failed_terminal(mixed) is True


@pytest.mark.slow
def test_default_workspace_changed_real_git(tmp_path):
    """E-UWD-7: the seam over real git — unchanged False, untracked True, new commit True,
    bytecode-only False."""
    repo, base = _repo(tmp_path / "r", {"a.py": "a = 1\n"})
    assert _default_workspace_changed(str(repo), base) is False
    (repo / "__pycache__").mkdir()
    (repo / "__pycache__" / "a.cpython-312.pyc").write_bytes(b"\0")
    (repo / "b.pyc").write_bytes(b"\0")
    assert _default_workspace_changed(str(repo), base) is False
    (repo / "new.py").write_text("n = 1\n")
    assert _default_workspace_changed(str(repo), base) is True
    _git(repo, "add", "new.py")
    _git(repo, *IDENT, "commit", "-q", "-m", "c")
    assert _default_workspace_changed(str(repo), base) is True
