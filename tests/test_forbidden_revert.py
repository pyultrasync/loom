"""B31: wave_execute auto-reverts the implementer's edits to FORBIDDEN files
before the lint gate and head_sha capture — untracked matches unlinked, tracked
matches restored via `git checkout HEAD -- <path>` through the run_git seam. Files
merely OUTSIDE allowed_files (but not forbidden) are left intact for the reviewer.

SIMULATION coverage: S1-7 (implementer via run_agent in wave_execute) plus the
scope guard that forbidden drift never reaches review. Hermetic: THE run_git seam
is faked (no subprocess), a recording plane double, injected clocks, no network.
Status samples are pinned git `--porcelain` v1 captures (2-char code, space, path).
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

import loom.workspace.git as gitseam
from loom.core.contracts import PlanContract
from loom.core.graph import GraphDeps, _revert_forbidden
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


class FakeGit:
    """run_git seam: returns a canned `git status --porcelain` for the status
    call and records every argv; other git calls (checkout) return a dummy."""

    def __init__(self, status_text: str) -> None:
        self.status_text = status_text
        self.calls: list[list[str]] = []

    def __call__(self, args, **kwargs):
        self.calls.append(list(args))
        if "status" in args:
            return SimpleNamespace(stdout=self.status_text, returncode=0)
        return SimpleNamespace(stdout="", returncode=0)


class RecordingPlane:
    """Only create_comment is exercised; record (issue_id, html)."""

    def __init__(self) -> None:
        self.comments: list[tuple[str, str]] = []

    def create_comment(self, project_id, issue_id, comment_html):
        self.comments.append((issue_id, comment_html))
        return SimpleNamespace(id="c1")


_REF = {"project_id": "P", "issue_id": "I"}


def _deps(plane, head_paths=frozenset()) -> GraphDeps:
    """head_path_exists seam: True only for paths present at HEAD in the fake
    repo — tracked files pass a set; created/untracked files are absent."""
    return GraphDeps(plane=plane, engine=None, run_agent=lambda *a, **k: None,
                     run_gate2=lambda workspace, contract: (0, ""),
                     head_path_exists=lambda ws, p: p in head_paths,
                     sleep=lambda s: None, monotonic=lambda: 0.0, now=lambda: 0.0)


def _ws(root: Path) -> Workspace:
    root.mkdir(parents=True, exist_ok=True)
    return Workspace(path=root, branch="impl/x", mode="worktree", lease_id="L1")


def _plan(forbidden) -> PlanContract:
    return PlanContract(slug="p1", title="t", objective="o",
                        allowed_files=["a.py"], forbidden_files=forbidden)


def test_tracked_forbidden_file_reverted(tmp_path, monkeypatch):
    """A tracked forbidden file the implementer modified is restored via
    `git checkout HEAD -- <path>`; the path is reported in one Plane comment."""
    fake = FakeGit(" M forbidden.py\n")
    monkeypatch.setattr(gitseam, "run_git", fake)
    plane = RecordingPlane()
    ws = _ws(tmp_path / "wt")
    logs = _revert_forbidden(_deps(plane, {"forbidden.py"}), ws,
                             _plan(["forbidden.py"]), "p1", _REF)
    assert ["-C", str(ws.path), "checkout", "HEAD", "--", "forbidden.py"] in fake.calls
    assert any("forbidden.py" in m for m in logs)
    assert len(plane.comments) == 1
    assert "forbidden.py" in plane.comments[0][1]


def test_untracked_forbidden_file_unlinked(tmp_path, monkeypatch):
    """An untracked forbidden file the implementer created is unlinked from the
    workspace; no `git checkout` is issued for it."""
    fake = FakeGit("?? secret.py\n")
    monkeypatch.setattr(gitseam, "run_git", fake)
    ws = _ws(tmp_path / "wt")
    (ws.path / "secret.py").write_text("leak\n")
    logs = _revert_forbidden(_deps(RecordingPlane()), ws, _plan(["secret.py"]), "p1", _REF)
    assert not (ws.path / "secret.py").exists()
    assert all("checkout" not in c for c in fake.calls)
    assert any("secret.py" in m for m in logs)


def test_allowed_file_left_untouched(tmp_path, monkeypatch):
    """A modified ALLOWED file is never reverted: no checkout, no comment, no log —
    allowed edits are the whole point of the run."""
    fake = FakeGit(" M a.py\n")
    monkeypatch.setattr(gitseam, "run_git", fake)
    plane = RecordingPlane()
    ws = _ws(tmp_path / "wt")
    logs = _revert_forbidden(_deps(plane), ws, _plan(["forbidden.py"]), "p1", _REF)
    assert all("checkout" not in c for c in fake.calls)
    assert logs == []
    assert plane.comments == []


def test_out_of_allowlist_not_forbidden_not_reverted(tmp_path, monkeypatch):
    """A file OUTSIDE allowed_files but NOT in forbidden_files is left intact so
    the reviewer still sees it — the revert matches forbidden_files ONLY."""
    fake = FakeGit(" M stray.py\n?? new_stray.py\n")
    monkeypatch.setattr(gitseam, "run_git", fake)
    plane = RecordingPlane()
    ws = _ws(tmp_path / "wt")
    (ws.path / "new_stray.py").write_text("x\n")
    logs = _revert_forbidden(_deps(plane), ws, _plan(["forbidden.py"]), "p1", _REF)
    assert (ws.path / "new_stray.py").exists()
    assert all("checkout" not in c for c in fake.calls)
    assert logs == []
    assert plane.comments == []


def test_no_comment_when_nothing_reverted(tmp_path, monkeypatch):
    """Zero forbidden matches in the status → no Plane comment fired."""
    fake = FakeGit(" M a.py\n?? b.py\n")
    monkeypatch.setattr(gitseam, "run_git", fake)
    plane = RecordingPlane()
    ws = _ws(tmp_path / "wt")
    (ws.path / "b.py").write_text("x\n")
    _revert_forbidden(_deps(plane), ws, _plan(["forbidden.py"]), "p1", _REF)
    assert plane.comments == []


def test_empty_forbidden_list_is_noop(tmp_path, monkeypatch):
    """No forbidden_files → git status is never even queried (fast no-op)."""
    fake = FakeGit(" M a.py\n")
    monkeypatch.setattr(gitseam, "run_git", fake)
    ws = _ws(tmp_path / "wt")
    logs = _revert_forbidden(_deps(RecordingPlane()), ws, _plan([]), "p1", _REF)
    assert logs == []
    assert fake.calls == []


# ── red-review F-B31-2: staged codes (captured porcelain shapes) ────


def test_staged_add_forbidden_file_removed_not_crashed(tmp_path, monkeypatch):
    """Captured shape 'A  newfile.py' (agent ran `git add`): the file is not at
    HEAD, so `checkout HEAD --` would GitError-kill the run — the revert must
    unstage + unlink instead (F-B31-2)."""
    fake = FakeGit("A  secret.py\n")
    monkeypatch.setattr(gitseam, "run_git", fake)
    ws = _ws(tmp_path / "wt")
    (ws.path / "secret.py").write_text("leak\n")
    logs = _revert_forbidden(_deps(RecordingPlane()), ws, _plan(["secret.py"]), "p1", _REF)
    assert not (ws.path / "secret.py").exists()
    assert ["-C", str(ws.path), "reset", "-q", "HEAD", "--", "secret.py"] in fake.calls
    assert all("checkout" not in c for c in fake.calls)
    assert any("secret.py" in m for m in logs)


def test_staged_rename_reverts_both_sides(tmp_path, monkeypatch):
    """Captured shape 'R  cfg.py -> cfg_renamed.py': the OLD side is a forbidden
    -file deletion (restore it), the NEW side an escape copy (remove it) — path
    matching must consider both sides of the arrow (F-B31-2)."""
    fake = FakeGit("R  cfg.py -> cfg_renamed.py\n")
    monkeypatch.setattr(gitseam, "run_git", fake)
    ws = _ws(tmp_path / "wt")
    (ws.path / "cfg_renamed.py").write_text("moved\n")
    logs = _revert_forbidden(_deps(RecordingPlane(), {"cfg.py"}), ws,
                             _plan(["cfg.py", "cfg_renamed.py"]), "p1", _REF)
    assert ["-C", str(ws.path), "checkout", "HEAD", "--", "cfg.py"] in fake.calls
    assert not (ws.path / "cfg_renamed.py").exists()
    assert any("cfg.py" in m for m in logs) and any("cfg_renamed.py" in m for m in logs)


def test_staged_delete_forbidden_file_restored(tmp_path, monkeypatch):
    """Captured shape 'D  keep.py' (staged deletion of a forbidden file): the
    revert unstages and restores from HEAD."""
    fake = FakeGit("D  keep.py\n")
    monkeypatch.setattr(gitseam, "run_git", fake)
    ws = _ws(tmp_path / "wt")
    logs = _revert_forbidden(_deps(RecordingPlane(), {"keep.py"}), ws,
                             _plan(["keep.py"]), "p1", _REF)
    assert ["-C", str(ws.path), "reset", "-q", "HEAD", "--", "keep.py"] in fake.calls
    assert ["-C", str(ws.path), "checkout", "HEAD", "--", "keep.py"] in fake.calls
    assert any("keep.py" in m for m in logs)


# ── red-review F-B31-1: revert must re-run AFTER lint-gate repairs ──


def test_wave_execute_reverts_again_after_lint_gate(monkeypatch, tmp_path):
    """The lint gate's repair rounds re-invoke the implementer, which can
    re-introduce a forbidden edit AFTER the first revert; wave_execute must run
    _revert_forbidden again after _lint_gate so the LAST pre-commit step is a
    revert (F-B31-1). Pinned by call order on the graph module's seams."""
    import loom.core.graph as G

    order: list[str] = []
    monkeypatch.setattr(G, "_pl_transition", lambda *a, **k: None)
    monkeypatch.setattr(G, "_revert_forbidden",
                        lambda *a, **k: order.append("revert") or [])
    monkeypatch.setattr(G, "_lint_gate", lambda *a, **k: order.append("lint") or [])
    from loom.core.contracts import PlanContract as PC
    from loom.core.transports import AgentResult, TokenUsage
    from loom.storage import init_db, make_engine

    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    wt = tmp_path / "wt" / "p1"
    wt.mkdir(parents=True)
    deps = GraphDeps(
        plane=None, engine=engine,
        run_agent=lambda ws, prompt, **kw: AgentResult(
            text="ok", usage=TokenUsage(input_tokens=1, output_tokens=1)),
        head_sha=lambda path: "sha",
        import_smoke=lambda ws_path, base_sha: order.append("smoke"),
        run_gate2=lambda workspace, contract: (0, ""),
        commit_workspace=lambda path, message: order.append("commit") or True,
        provision=lambda **kw: Workspace(path=wt, branch="impl/p1",
                                         mode="worktree", lease_id="L1"),
        sleep=lambda s: None, monotonic=lambda: 0.0, now=lambda: 0.0,
    )
    state = {
        "user_id": "u1", "run_id": "r1", "repo_url": "https://x/y",
        "waves": [["p1"]], "wave_index": 0, "failed_plans": [],
        "plane_refs": {"p1": {"project_id": "P", "issue_id": "I"}},
        "plan_contracts": {"p1": PC(slug="p1", title="t", objective="o",
                                    allowed_files=["a.py"]).model_dump()},
        "log": [],
    }
    G._wave_execute(deps, state)
    assert order == ["revert", "lint", "revert", "smoke", "commit"]
