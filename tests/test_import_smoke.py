"""B28: plan-end import-smoke gate as a GraphDeps injectable seam.

SIMULATION coverage: S1-7 (a wave_execute stage between the implementer call and
head_sha capture) and E13/E14 (a broken import is a WORK failure carrying the
subprocess traceback tail — never shipped, never blamed on the environment).
Hermetic: tmp dirs, a fake subprocess seam, a fake import_smoke seam, real sqlite
in tmp_path, injected clocks — no real git, no real interpreter, no network.
"""

from __future__ import annotations

import inspect
from pathlib import Path
from types import SimpleNamespace

import pytest

from loom.config import reset_config
from loom.core import graph as G
from loom.core import import_smoke as S
from loom.core.contracts import PlanContract
from loom.core.graph import GraphDeps, _wave_execute
from loom.core.import_smoke import (
    ImportSmokeError,
    _default_import_smoke,
    _interpreter,
    _module_name,
)
from loom.core.transports import AgentResult, TokenUsage
from loom.storage import init_db, make_engine
from loom.workspace.isolation import Workspace

pytestmark = pytest.mark.unit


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


class FakeRun:
    """subprocess.run seam: returns a scripted git-diff stdout, a scripted
    git-status stdout (untracked files, F-B28-1), then a scripted
    (returncode, stderr) per import. Records every command it saw."""

    def __init__(self, *, diff="", diff_rc=0, status="", status_rc=0,
                 imports=None) -> None:
        self.diff = diff
        self.diff_rc = diff_rc
        self.status = status
        self.status_rc = status_rc
        self.imports = list(imports or [])
        self.commands: list[list[str]] = []

    def __call__(self, cmd, **kwargs):
        self.commands.append(list(cmd))
        if "diff" in cmd:
            return SimpleNamespace(returncode=self.diff_rc, stdout=self.diff, stderr="")
        if "status" in cmd:
            return SimpleNamespace(returncode=self.status_rc, stdout=self.status,
                                   stderr="")
        rc, err = self.imports.pop(0)
        return SimpleNamespace(returncode=rc, stdout="", stderr=err)


def _venv(root):
    """A workspace venv interpreter — without it the gate SKIPS (F-B28-2)."""
    venv = root / ".venv" / "bin"
    venv.mkdir(parents=True, exist_ok=True)
    (venv / "python").write_text("#!/bin/sh\n")
    return str(venv / "python")


def _gitdir(root: Path) -> Path:
    """A tmp dir that passes the .git workspace guard (no real git involved)."""
    root.mkdir(parents=True, exist_ok=True)
    (root / ".git").write_text("gitdir: /nowhere\n")
    return root


# ── _module_name: repo-relative *.py path → dotted module (or skip) ───

@pytest.mark.parametrize("rel,expected", [
    ("loom/core/foo.py", "loom.core.foo"),
    ("pkg/__init__.py", "pkg"),
    ("mod.py", "mod"),
    ("README.md", None),               # non-.py → skip
    ("__init__.py", None),             # bare __init__ (no package) → skip
    ("scripts/my-script.py", None),    # non-identifier part, not importable → skip
])
def test_module_name(rel, expected):
    assert _module_name(rel) == expected


# ── _interpreter: workspace venv, else python3, never sys.executable ──

def test_interpreter_prefers_workspace_venv(tmp_path):
    venv = tmp_path / ".venv" / "bin"
    venv.mkdir(parents=True)
    (venv / "python").write_text("#!/bin/sh\n")
    assert _interpreter(str(tmp_path)) == str(tmp_path / ".venv" / "bin" / "python")


def test_interpreter_is_none_without_venv(tmp_path):
    """F-B28-2: no workspace venv → None (caller skips) — NEVER ambient python3,
    which resolves through the orchestrator's PATH to OUR environment."""
    assert _interpreter(str(tmp_path)) is None


def test_module_never_uses_sys_executable():
    """success_criteria: sys.executable appears nowhere in the module."""
    assert "sys.executable" not in inspect.getsource(S)


# ── _default_import_smoke: diff → import each; fail-soft; work failure ──

def test_no_git_workspace_is_noop(tmp_path):
    """A dir without .git (hermetic fixture) → no subprocess at all."""
    run = FakeRun(diff="loom/core/foo.py\n", imports=[(0, "")])
    _default_import_smoke(str(tmp_path), "BASE", run=run)
    assert run.commands == []


def test_unreadable_diff_is_noop(tmp_path):
    """git diff exits non-zero → fail-soft skip, no imports attempted."""
    root = _gitdir(tmp_path)
    run = FakeRun(diff="", diff_rc=128)
    _default_import_smoke(str(root), "BASE", run=run)
    assert len(run.commands) == 1  # only the diff, no import


def test_no_py_files_in_diff_is_noop(tmp_path):
    root = _gitdir(tmp_path)
    run = FakeRun(diff="README.md\ndocs/x.rst\n")
    _default_import_smoke(str(root), "BASE", run=run)
    assert len(run.commands) == 2  # diff + status, no import


def test_diff_command_excludes_deletions(tmp_path):
    """--diff-filter=ACMR is on the git command → deleted *.py never imported."""
    root = _gitdir(tmp_path)
    run = FakeRun(diff="", imports=[])
    _default_import_smoke(str(root), "BASE", run=run)
    assert run.commands[0] == [
        "git", "-C", str(root), "diff", "--name-only", "--diff-filter=ACMR", "BASE"]


def test_clean_imports_pass(tmp_path):
    root = _gitdir(tmp_path)
    _venv(root)
    run = FakeRun(diff="loom/core/foo.py\npkg/__init__.py\n", imports=[(0, ""), (0, "")])
    _default_import_smoke(str(root), "BASE", run=run)
    imported = [c for c in run.commands if "-c" in c]
    assert [c[-1] for c in imported] == ["import loom.core.foo", "import pkg"]


def test_broken_import_raises_with_traceback_tail(tmp_path):
    root = _gitdir(tmp_path)
    _venv(root)
    tb = ("Traceback (most recent call last):\n"
          '  File "<string>", line 1, in <module>\n'
          "ModuleNotFoundError: No module named 'loom.core.gone'")
    run = FakeRun(diff="loom/core/gone.py\n", imports=[(1, tb)])
    with pytest.raises(ImportSmokeError) as ei:
        _default_import_smoke(str(root), "BASE", run=run)
    msg = str(ei.value)
    assert "loom.core.gone" in msg
    assert "ModuleNotFoundError: No module named 'loom.core.gone'" in msg


def test_uses_workspace_venv_interpreter(tmp_path):
    root = _gitdir(tmp_path)
    python = _venv(root)
    run = FakeRun(diff="mod.py\n", imports=[(0, "")])
    _default_import_smoke(str(root), "BASE", run=run)
    imp = next(c for c in run.commands if "-c" in c)
    assert imp[0] == python


def test_no_venv_skips_all_imports(tmp_path):
    """F-B28-2: a touched module but NO workspace venv → git ran, zero import
    subprocesses — the gate skips rather than judging with our interpreter."""
    root = _gitdir(tmp_path)
    run = FakeRun(diff="mod.py\n", imports=[(1, "boom")])
    _default_import_smoke(str(root), "BASE", run=run)
    assert all("-c" not in c for c in run.commands)


def test_untracked_new_module_is_smoked(tmp_path):
    """F-B28-1: the agent's CREATED file is untracked at smoke time (commit
    happens after the gate) so `git diff` never lists it — the status seam
    (captured shape '?? new_mod.py') must feed it to the import loop."""
    root = _gitdir(tmp_path)
    _venv(root)
    tb = "ModuleNotFoundError: No module named 'totally_nonexistent'"
    run = FakeRun(diff="", status="?? new_mod.py\n", imports=[(1, tb)])
    with pytest.raises(ImportSmokeError) as ei:
        _default_import_smoke(str(root), "BASE", run=run)
    assert "new_mod" in str(ei.value)


def test_untracked_union_dedupes_against_diff(tmp_path):
    """A path in BOTH the diff and the untracked list is imported once."""
    root = _gitdir(tmp_path)
    _venv(root)
    run = FakeRun(diff="mod.py\n", status="?? mod.py\n?? other.py\n",
                  imports=[(0, ""), (0, "")])
    _default_import_smoke(str(root), "BASE", run=run)
    imported = [c[-1] for c in run.commands if "-c" in c]
    assert imported == ["import mod", "import other"]


# ── wave_execute wiring: after implementer, before head_sha ─────────

def _result() -> AgentResult:
    return AgentResult(text="done", usage=TokenUsage(input_tokens=1, output_tokens=1))


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "ckpt.sqlite"))
    reset_config()
    yield monkeypatch
    reset_config()


def _wiring_deps(tmp_path, *, order, import_smoke):
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)

    def _agent(workspace, prompt, *, model, **kwargs):
        order.append(("agent", model))
        return _result()

    def _head(path):
        order.append(("head_sha", Path(path).name))
        return f"sha-{Path(path).name}"

    return GraphDeps(
        plane=None, engine=engine, run_agent=_agent, head_sha=_head,
        run_lint=lambda cmd, cwd: 0, import_smoke=import_smoke,
        run_gate2=lambda workspace, contract: (0, ""),
        commit_workspace=lambda path, message: True,
        sleep=lambda s: None, monotonic=lambda: 0.0, now=lambda: 0.0,
    )


def _wave_state():
    return {
        "user_id": "u1", "run_id": "r1", "repo_url": "https://x/y",
        "waves": [["p1"]], "wave_index": 0, "failed_plans": [],
        "plane_refs": {"p1": {"project_id": "P", "issue_id": "I"}},
        "plan_contracts": {"p1": PlanContract(
            slug="p1", title="t", objective="o", allowed_files=["a.py"]).model_dump()},
        "log": [],
    }


def test_smoke_runs_after_implementer_before_head_sha(tmp_path, env, monkeypatch):
    """S1-7: the seam sits strictly between the implementer call and head_sha."""
    monkeypatch.setattr(G, "_pl_transition", lambda *a, **k: None)
    wt = tmp_path / "wt" / "p1"
    wt.mkdir(parents=True)
    order: list = []

    def _smoke(ws_path, base_sha):
        order.append(("import_smoke", Path(ws_path).name))

    deps = _wiring_deps(tmp_path, order=order, import_smoke=_smoke)
    monkeypatch.setattr(
        deps, "provision",
        lambda **kw: Workspace(path=wt, branch="impl/p1", mode="worktree", lease_id="L1"))
    _wave_execute(deps, _wave_state())
    kinds = [k for k, _ in order]
    last_head = max(i for i, k in enumerate(kinds) if k == "head_sha")
    assert kinds.index("agent") < kinds.index("import_smoke") < last_head


def test_smoke_failure_fails_the_plan_not_the_run(tmp_path, env, monkeypatch):
    """red-review F-B28-3: a broken import is a WORK failure of the PLAN —
    issue Implementing→Blocked with the traceback comment, slug recorded in
    failed_plans, no commit — and _wave_execute RETURNS (run continues),
    mirroring _wave_ship's work-failure disposition."""
    transitions: list[tuple] = []
    comments: list[tuple] = []
    monkeypatch.setattr(
        G, "_pl_transition",
        lambda deps, pid, iid, frm, to: transitions.append((iid, frm, to)))
    wt = tmp_path / "wt" / "p1"
    wt.mkdir(parents=True)
    order: list = []

    def _smoke(ws_path, base_sha):
        raise ImportSmokeError("boom: ModuleNotFoundError")

    deps = _wiring_deps(tmp_path, order=order, import_smoke=_smoke)
    monkeypatch.setattr(
        deps, "provision",
        lambda **kw: Workspace(path=wt, branch="impl/p1", mode="worktree", lease_id="L1"))
    monkeypatch.setattr(
        deps, "plane",
        SimpleNamespace(create_comment=lambda pid, iid, html: comments.append((iid, html))))
    delta = _wave_execute(deps, _wave_state())
    assert delta["failed_plans"] == ["p1"]
    assert "p1" not in delta["commit_shas"]  # never committed, never shipped
    assert delta["task_results"]["p1"]["is_error"] is True
    assert ("I", "Implementing", "Blocked") in transitions
    assert comments and "ModuleNotFoundError" in comments[0][1]


def test_gate_and_ship_skip_failed_plans(tmp_path, env, monkeypatch):
    """A failed_plans slug is invisible to wave_gate (never auto-approved out of
    Blocked) and wave_ship (no worktree lookup → no KeyError crash)."""
    state = _wave_state()
    state["failed_plans"] = ["p1"]
    state["worktree_paths"] = {}
    state["commit_shas"] = {}
    deps = _wiring_deps(tmp_path, order=[], import_smoke=lambda *a: None)
    monkeypatch.setattr(
        G, "_issue_state_name",
        lambda *a, **k: pytest.fail("gate/ship must not read a failed plan's issue"))
    gate = G._wave_gate(deps, state)
    assert gate["approvals"] == {}
    ship = G._wave_ship(deps, state)
    assert ship["failed_plans"] == ["p1"] and ship["shipped"] == []
