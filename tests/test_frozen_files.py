"""frozen-files-guard (DARK, FROZEN_FILES_GUARD): brief field + normalization, the
plan-time refusal in _wave_execute (before provisioning and any implementer session),
and the base-relative push guard. Real git in tmpdirs; FakePlane for Plane."""

from __future__ import annotations

from pathlib import Path

import pytest

from loom.config import config, reset_config
from loom.core.contracts import PlanContract
from loom.core.events import (
    EventLedger,
    event_frozen_file_plan_refused,
    event_frozen_file_restored,
)
from loom.core.graph import GraphDeps, _guard_frozen, _wave_execute
from loom.core.transports import AgentResult, TokenUsage
from loom.plan.brief_shape import ShapeNormalization, normalize_brief
from loom.plan.contracts import ProgramBrief
from loom.plane.mapping import gate_state_creates
from loom.plane.schemas import IssueCreate, ProjectCreate
from loom.storage import init_db, make_engine
from loom.switch_registry import STATUS_NO_RECORDING_POINT, surface_dormant_decisions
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

_FROZEN_KINDS = {event_frozen_file_plan_refused, event_frozen_file_restored}


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "ckpt.sqlite"))
    monkeypatch.delenv("FROZEN_FILES_GUARD", raising=False)
    reset_config()
    yield monkeypatch
    reset_config()


def _switch(env, on: bool) -> None:
    env.setenv("FROZEN_FILES_GUARD", "true" if on else "false")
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


def _ledger_kinds(ledger: EventLedger, kinds: set[str]) -> list[dict]:
    return [r for r in ledger.read() if r["kind"] in kinds]


# ── brief field + normalization ─────────────────────────────────────


def test_brief_field_default_and_normalized():
    """S1-7: frozen_files is additive (default []) and normalized at brief load with
    exactly ONE typed ShapeNormalization; a canonical list is a no-op (same object)."""
    assert ProgramBrief(goal="g").frozen_files == []
    raw = ProgramBrief(goal="g", frozen_files=["./a.py", "a.py", " b/c.py ", "./", ""])
    out, applied = normalize_brief(raw)
    assert out.frozen_files == ["a.py", "b/c.py"]
    assert len(applied) == 1
    assert isinstance(applied[0], ShapeNormalization)
    assert applied[0].field == "frozen_files"
    canon = ProgramBrief(goal="g", frozen_files=["a.py", "b/c.py"])
    same, none = normalize_brief(canon)
    assert same is canon
    assert none == []


@pytest.mark.parametrize("raw", [None, "", "  "])
def test_switch_default_on(env, raw):
    """S1-7: FROZEN_FILES_GUARD is default-on: unset or blank reads on."""
    if raw is None:
        env.delenv("FROZEN_FILES_GUARD", raising=False)
    else:
        env.setenv("FROZEN_FILES_GUARD", raw)
    reset_config()
    assert config().frozen_files_guard is True


@pytest.mark.parametrize("raw", ["0", "false", "no", "off", " FALSE ", "Off"])
def test_switch_explicit_off_honoured(env, raw):
    """S1-7: an explicit off spelling still turns the guard off."""
    env.setenv("FROZEN_FILES_GUARD", raw)
    reset_config()
    assert config().frozen_files_guard is False


# ── plan-time refusal (_wave_execute) ───────────────────────────────


class _RecordingAgent:
    def __init__(self, write: str | None = None) -> None:
        self.calls: list[str] = []
        self._write = write

    def __call__(self, workspace, prompt, *, model, **kwargs) -> AgentResult:
        self.calls.append(prompt)
        if self._write:
            f = Path(workspace.path) / self._write
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text("implemented\n")
        return AgentResult(text="done", usage=TokenUsage(input_tokens=1, output_tokens=1))


def _plane_issue() -> tuple[FakePlane, str, str]:
    plane = FakePlane()
    pid = plane.create_project(ProjectCreate(name="frozen", identifier="FRZ")).id
    for sc in gate_state_creates():
        plane.create_state(pid, sc)
    impl = next(s.id for s in plane.list_states(pid).results if s.name == "Implementing")
    iid = plane.create_issue(pid, IssueCreate(name="p1", state=impl)).id
    return plane, pid, iid


def _issue_state(plane: FakePlane, pid: str, iid: str) -> str:
    sid = plane.get_issue(pid, iid).state
    return next(s.name for s in plane.list_states(pid).results if s.id == sid)


def _exec(tmp_path, *, allowed, frozen, agent, provision):
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    plane, pid, iid = _plane_issue()
    ledger = EventLedger(tmp_path / "events.jsonl")
    deps = GraphDeps(
        plane=plane, engine=engine, run_agent=agent, ledger=ledger, provision=provision,
        run_lint=lambda cmd, cwd: (0, ""), import_smoke=lambda ws_path, base_sha: None,
        sleep=lambda s: None, monotonic=lambda: 0.0, now=lambda: 0.0)
    brief = {"program": "prog", "use_cases": []}
    if frozen is not None:
        brief["frozen_files"] = frozen
    state = {
        "user_id": "u1", "run_id": "r1", "repo_url": "/local",
        "waves": [["p1"]], "wave_index": 0, "failed_plans": [],
        "plane_refs": {"p1": {"project_id": pid, "issue_id": iid}},
        "plan_contracts": {"p1": PlanContract(
            slug="p1", title="t", objective="o", allowed_files=allowed).model_dump()},
        "brief": brief, "log": [],
    }
    out = _wave_execute(deps, state)
    return out, ledger, plane, pid, iid


def _real_provision(tmp_path):
    wt, _ = _repo(tmp_path / "wt", {"README.md": "seed\n", "loom/x.py": "x = 1\n"})

    def _provision(**kw):
        return Workspace(path=wt, branch="impl/p1", mode="worktree", lease_id="L1")
    return _provision


def _refuse_provision(**kw):
    raise AssertionError("provision must not be reached for a refused plan")


def test_plan_with_frozen_file_refused_before_any_agent(tmp_path, env):
    """S1-7: a plan scope naming a frozen file is refused before provisioning and any
    implementer session; ONE frozen_file_plan_refused per path; issue Blocked."""
    _switch(env, True)
    agent = _RecordingAgent()
    out, ledger, plane, pid, iid = _exec(
        tmp_path, allowed=["loom/x.py", "docs/y.md", "loom/z.py"],
        frozen=["./loom/x.py", "docs/y.md"], agent=agent, provision=_refuse_provision)
    assert agent.calls == []
    assert "p1" in out["failed_plans"]
    refused = _ledger_kinds(ledger, {event_frozen_file_plan_refused})
    assert [r["detail"]["path"] for r in refused] == ["docs/y.md", "loom/x.py"]
    assert all(r["detail"]["reason"] == "frozen_file_in_plan_scope" for r in refused)
    assert _issue_state(plane, pid, iid) == "Blocked"


@pytest.mark.slow
def test_nonfrozen_plan_proceeds(tmp_path, env):
    """S1-7: a plan whose scope names no frozen file proceeds as today."""
    _switch(env, True)
    agent = _RecordingAgent(write="loom/z.py")
    out, ledger, *_ = _exec(
        tmp_path, allowed=["loom/z.py"], frozen=["./loom/x.py", "docs/y.md"],
        agent=agent, provision=_real_provision(tmp_path))
    assert len(agent.calls) == 1
    assert _ledger_kinds(ledger, _FROZEN_KINDS) == []
    assert "p1" not in out["failed_plans"]


@pytest.mark.slow
@pytest.mark.parametrize(("on", "declared"), [(False, True), (True, False), (False, False)])
def test_inert_switch_off_or_undeclared(tmp_path, env, on, declared):
    """S1-7 inertness lock: switch off or nothing declared -> the plan proceeds exactly
    as today (agent called, zero frozen_* events, same task_results/failed_plans)."""
    _switch(env, on)
    agent = _RecordingAgent(write="loom/x.py")
    out, ledger, *_ = _exec(
        tmp_path, allowed=["loom/x.py"], frozen=["loom/x.py"] if declared else None,
        agent=agent, provision=_real_provision(tmp_path))
    assert len(agent.calls) == 1
    assert _ledger_kinds(ledger, _FROZEN_KINDS) == []
    assert out["failed_plans"] == []
    assert out["task_results"] == {"p1": {"text": "done", "is_error": False}}


# ── push guard ──────────────────────────────────────────────────────


def _guard_repo(tmp_path) -> tuple[Path, str]:
    repo, base = _repo(tmp_path / "ws", {
        "a.txt": "a0\n", "gone.txt": "g0\n", "other.txt": "o0\n"})
    (repo / "a.txt").write_text("a1\n")
    (repo / "new.txt").write_text("n1\n")
    (repo / "gone.txt").unlink()
    (repo / "other.txt").write_text("o1\n")
    _commit(repo, "agent edits")
    return repo, base


def _guard_deps(tmp_path) -> GraphDeps:
    return GraphDeps(plane=None, engine=None, run_agent=_RecordingAgent(),
                     ledger=EventLedger(tmp_path / "events.jsonl"))


_FROZEN_STATE = {"run_id": "r1", "brief": {"frozen_files": ["a.txt", "gone.txt", "new.txt"]}}


@pytest.mark.slow
def test_push_guard_restores_modify_add_delete(tmp_path, env):
    """S1-12: modify/add/delete of frozen paths since base are restored before push;
    the non-frozen change survives; ONE frozen_file_restored per path."""
    _switch(env, True)
    repo, base = _guard_repo(tmp_path)
    deps = _guard_deps(tmp_path)
    hits = _guard_frozen(deps, _FROZEN_STATE, str(repo), base, "p1", stage="wave_ship")
    assert hits == ["a.txt", "gone.txt", "new.txt"]
    assert _git(repo, "diff", "--name-only", base, "HEAD").split() == ["other.txt"]
    restored = _ledger_kinds(deps.ledger, {event_frozen_file_restored})
    assert [r["detail"]["path"] for r in restored] == hits
    assert all(r["detail"]["stage"] == "wave_ship" for r in restored)
    assert all(r["detail"]["base_sha"] == base for r in restored)


@pytest.mark.slow
def test_pushed_branch_excludes_frozen(tmp_path, env, origin):
    """S1-12: the branch that reaches the remote carries no frozen-path change."""
    _switch(env, True)
    repo, base = _guard_repo(tmp_path)
    _guard_frozen(_guard_deps(tmp_path), _FROZEN_STATE, str(repo), base, "p1",
                  stage="wave_ship")
    _git(repo, "push", "-q", str(origin), "HEAD:refs/heads/impl/p1")
    changed = run_git(["-C", str(origin), "diff", "--name-only", base,
                       "impl/p1"]).stdout.split()
    assert "other.txt" in changed
    assert not {"a.txt", "gone.txt", "new.txt"} & set(changed)


@pytest.mark.slow
@pytest.mark.parametrize(("on", "declared"), [(False, True), (True, False)])
def test_push_guard_inert(tmp_path, env, on, declared):
    """S1-12 inertness lock: switch off or nothing declared -> no restore, HEAD
    unchanged, zero events."""
    _switch(env, on)
    repo, base = _guard_repo(tmp_path)
    head = _git(repo, "rev-parse", "HEAD").strip()
    deps = _guard_deps(tmp_path)
    state = _FROZEN_STATE if declared else {"run_id": "r1", "brief": {}}
    assert _guard_frozen(deps, state, str(repo), base, "p1", stage="wave_ship") == []
    assert _git(repo, "rev-parse", "HEAD").strip() == head
    assert _ledger_kinds(deps.ledger, _FROZEN_KINDS) == []


@pytest.mark.slow
def test_registry_entry_has_no_recording_point():
    """S1-7: FROZEN_FILES_GUARD is registered with NO record_fire call site (the
    loom-6a5f15b1 quarantine cause stays locked)."""
    assert surface_dormant_decisions()["FROZEN_FILES_GUARD"] == STATUS_NO_RECORDING_POINT
