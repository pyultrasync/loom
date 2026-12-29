"""ship-ci-wait-binds-pushed-head: wave-level locks for SHIP_CI_WAIT_PUSHED_HEAD (dark).
Switch ON: a run resumed after its prepush-repair agent had committed pushes the lease
branch tip (the agent's commit), and that pushed head -- not the commit recorded before
the prepush gate -- is what the CI wait polls; the divergence emits ONE typed
ship_ci_wait_pushed_head_diverged, an unreadable head emits a typed
ship_ci_wait_pushed_head_unresolved and waits on the recorded commit. Switch OFF: the
wave's serialised events, CI-wait arguments and GitHub dialogue equal the baselines
recorded from the pre-change switch-off path.

SIMULATION coverage: S1 step 12 (push + PR + CI wait + merge), S1-7 (commit adoption /
resume) and E14 (dark switch). Real git in tmp_path (repo-local identity, CI-safe) with a
real local bare remote; THE fakes: GitHub (tests/fakes/github.py) for the PR/CI/merge
dialogue, prepush (tests/fakes/prepush_gate.py) for the agent and run_lint seams.
Normalised fields, exactly: the base/recorded/agent shas -> <BASE>/<RECORDED>/<AGENT>
and str(tmp_path) -> <TMP>; ts is pinned by now=lambda: 0.0.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from sqlmodel import Session

import loom.core.graph as G
from loom.bool_settings import unrecognized_bool_settings
from loom.config import config, reset_config
from loom.core import ship
from loom.core.contracts import PlanContract
from loom.core.events import (
    EventLedger,
    event_ship_ci_wait_pushed_head_diverged,
    event_ship_ci_wait_pushed_head_unresolved,
)
from loom.core.graph import GraphDeps
from loom.storage import Run, RunStatus, init_db, make_engine
from loom.workspace.git import GitError
from tests.fakes.github import FakeGitHub
from tests.fakes.prepush_gate import FakeRunLint, RecordingAgent

pytestmark = [pytest.mark.unit, pytest.mark.slow]

_REPO_URL = "https://github.com/o/r.git"
_A = "def f():\n    return 0\n\n\ndef g():\n    return 0\n"
_NEW_KINDS = (event_ship_ci_wait_pushed_head_diverged, event_ship_ci_wait_pushed_head_unresolved)

# Recorded from the switch-off wave path against the pre-change graph.py; never hand-edited.
_OFF_EVENTS: list[str] = []
_OFF_WAIT = [
    ("o/r", "<RECORDED>", ["emit", "monotonic", "sleep", "transport"]),
]
_OFF_GH = [
    ("POST", "/repos/o/r/pulls"),
    ("GET", "/repos/o/r/commits/<RECORDED>/check-runs"),
    ("PUT", "/repos/o/r/pulls/101/merge"),
]


@pytest.fixture
def env(monkeypatch, tmp_path):
    for name in ("SHIP_CI_WAIT_PUSHED_HEAD", "REPAIR_HEAD_GUARD",
                 "SHIP_PREPUSH_BATTERY_COMMANDS", "FROZEN_FILES_GUARD", "SHIP_ADOPT_OPEN_PR",
                 "SHIP_RETRY_REUSE_PR", "MERGE_POLICY", "SHIP_EVIDENCE_POPULATE",
                 "NAMED_DELIVERABLE_GUARD", "SHIP_ZERO_CHECKS_GRACE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SHIP_EVIDENCE_POPULATE", "false")
    for name in ("SHIP_RED_CHECK_LOG_TAIL", "SHIP_CI_WAIT_PUSHED_HEAD",
                 "SHIP_ADOPT_OPEN_PR", "SHIP_ZERO_CHECKS_GRACE"):
        monkeypatch.setenv(name, "false")
    monkeypatch.setenv("SHIP_PREPUSH_BATTERY_COMMANDS", "false")
    monkeypatch.setenv("CHECK_COMMANDS_WITHHELD_ENV", "false")
    # CI-wait scope: pin the default-on repair-head guard off.
    monkeypatch.setenv("REPAIR_HEAD_GUARD", "false")
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "ckpt.sqlite"))
    reset_config()
    yield monkeypatch
    reset_config()


# ── real-git repo harness (test-side only) ────────────────────────────

def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


def _write(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _commit_all(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _make_repo(root: Path) -> tuple[str, str]:
    """`main` at base; branch loom/p1 one build commit ahead (= recorded). Returns
    (base, recorded). Identity is repo-local so CI (no global identity) can commit."""
    root.mkdir(parents=True)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.name", "Test Person")
    _git(root, "config", "user.email", "test@example.com")
    _write(root, "a.py", _A)
    _write(root, "keep.py", "frozen = 1\n")
    _write(root, "pyproject.toml",
           "[tool.ruff]\n[tool.pytest.ini_options]\ntestpaths=['tests']\n")
    for name in ("ruff", "pytest"):
        _write(root, f".venv/bin/{name}", "#!/bin/sh\nexit 0\n")
        (root / ".venv" / "bin" / name).chmod(0o755)
    base = _commit_all(root, "base")
    _git(root, "checkout", "-q", "-b", "loom/p1")
    _write(root, "a.py", _A.replace("return 0", "return 1", 1))
    return base, _commit_all(root, "build")


def _run_wave(tmp_path: Path, env, *, resumed: bool, head_sha=None) -> dict:
    repo = tmp_path / "repo"
    base, recorded = _make_repo(repo)
    agent_sha = recorded
    if resumed:  # the agent's pre-pause prepush-repair commit, on the lease branch
        _write(repo, "a.py", _A.replace("return 0", "return 2", 1))
        agent_sha = _commit_all(repo, "repair")
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True,
                   capture_output=True)
    gh = FakeGitHub()
    gh.set_checks(agent_sha, ("completed", "success"))
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    with Session(engine) as session:
        session.add(Run(run_id="r1", user_id="u1", need="build", repo_url=_REPO_URL,
                        status=RunStatus.running))
        session.commit()
    env.setattr(G, "_issue_state_name", lambda deps, pid, iid: "Approved")
    transitions: list[tuple[str, str]] = []
    env.setattr(G, "_pl_transition",
                lambda deps, pid, iid, frm, to: transitions.append((frm, to)))
    pushes: list[str] = []

    def _push(lease, url, token, **kw):
        _git(repo, "push", "-q", str(bare), f"{lease['branch']}:refs/heads/{lease['branch']}")
        pushes.append(lease["branch"])

    waits: list[tuple[str, str, list[str]]] = []

    def _wait(repo_name, sha, token, **kw):
        waits.append((repo_name, sha, sorted(kw)))
        return ship.wait_ci_green(repo_name, sha, token, **kw)

    ledger_path = tmp_path / "events.jsonl"
    deps = GraphDeps(
        plane=None, engine=engine, ledger=EventLedger(ledger_path, now=lambda: 0.0),
        run_agent=RecordingAgent(), run_lint=FakeRunLint(),
        run_gate2=lambda w, c: (0, ""), push=_push,
        ship_token=lambda u: "", github_transport=gh.transport,
        head_sha=head_sha(pushes) if head_sha else G._default_head_sha,
        commit_workspace=G._default_commit_workspace,
        commit_author=G._default_commit_author, wait_ci_green=_wait,
        sleep=lambda s: None, monotonic=lambda: 0.0, now=lambda: 0.0,
    )
    state = {
        "waves": [["p1"]], "wave_index": 0, "failed_plans": [], "shipped": [],
        "plane_refs": {"p1": {"project_id": "P", "issue_id": "I"}},
        "plan_contracts": {"p1": PlanContract(
            slug="p1", title="t", objective="o", allowed_files=["a.py"],
            forbidden_files=["keep.py"]).model_dump()},
        "worktree_paths": {"p1": {"path": str(repo), "branch": "loom/p1",
                                  "mode": "worktree", "lease_id": "L1"}},
        "base_shas": {"p1": base}, "commit_shas": {"p1": recorded},
        "run_id": "r1", "user_id": "u1", "repo_url": _REPO_URL,
    }
    result = G._wave_ship(deps, state)
    return {"repo": repo, "bare": bare, "base": base, "recorded": recorded,
            "agent": agent_sha, "result": result, "gh": gh, "pushes": pushes,
            "waits": waits, "transitions": transitions, "ledger": deps.ledger,
            "event_lines": ledger_path.read_text().splitlines()
            if ledger_path.exists() else []}


def _normalise(run: dict, text: str, tmp_path: Path) -> str:
    for raw, token in ((run["base"], "<BASE>"), (run["recorded"], "<RECORDED>"),
                       (run["agent"], "<AGENT>"), (str(tmp_path), "<TMP>")):
        text = text.replace(raw, token)
    return text


def _rows(run: dict, kind: str) -> list[dict]:
    return [r for r in run["ledger"].read() if r["kind"] == kind]


def test_switch_on_resumed_agent_commit_waits_on_pushed_head(tmp_path, env):
    """S1-7 / S1 step 12: switch on, a resumed run whose agent committed before the pause
    pushes that commit; the CI wait polls the pushed head and one typed divergence row
    names both shas, and commit_shas names the pushed commit."""
    env.setenv("SHIP_CI_WAIT_PUSHED_HEAD", "true")
    reset_config()
    run = _run_wave(tmp_path, env, resumed=True)
    recorded, agent = run["recorded"], run["agent"]
    assert agent != recorded
    assert _git(run["bare"], "rev-parse", "refs/heads/loom/p1") == agent
    assert [sha for _, sha, _ in run["waits"]] == [agent]
    polled = [p for m, p in run["gh"].requests if m == "GET" and p.endswith("/check-runs")]
    assert polled == [f"/repos/o/r/commits/{agent}/check-runs"]
    diverged = _rows(run, event_ship_ci_wait_pushed_head_diverged)
    assert len(diverged) == 1
    assert diverged[0]["run_id"] == "r1" and diverged[0]["plan_slug"] == "p1"
    assert diverged[0]["detail"] == {"recorded_sha": recorded, "pushed_sha": agent}
    assert _rows(run, event_ship_ci_wait_pushed_head_unresolved) == []
    assert run["result"]["shipped"] == ["p1"]
    assert run["result"]["commit_shas"]["p1"] == agent


def test_switch_on_equal_head_same_args_no_event(tmp_path, env):
    """S1 step 12 / E14: switch on with HEAD == recorded commit; the CI wait gets the same
    sha and keyword names as the switch-off path, and no new event is written."""
    off = _run_wave(tmp_path / "off", env, resumed=False)
    env.setenv("SHIP_CI_WAIT_PUSHED_HEAD", "true")
    reset_config()
    on = _run_wave(tmp_path / "on", env, resumed=False)
    assert [(r, sha.replace(on["recorded"], "<R>"), kw) for r, sha, kw in on["waits"]] == [
        (r, sha.replace(off["recorded"], "<R>"), kw) for r, sha, kw in off["waits"]]
    assert [sha for _, sha, _ in on["waits"]] == [on["recorded"]]
    for kind in _NEW_KINDS:
        assert _rows(on, kind) == []
    assert on["result"]["shipped"] == ["p1"]


def test_switch_off_resumed_agent_commit_byte_identical(tmp_path, env):
    """E14 / S1-7: switch unset, the resumed scenario's serialised events, CI-wait
    arguments and GitHub dialogue equal the baselines recorded from the pre-change path;
    the recorded commit is still what the CI wait polls."""
    assert config().ship_ci_wait_pushed_head is False
    run = _run_wave(tmp_path, env, resumed=True)
    assert [_normalise(run, ln, tmp_path) for ln in run["event_lines"]] == _OFF_EVENTS
    assert [(r, _normalise(run, sha, tmp_path), kw) for r, sha, kw in run["waits"]] == _OFF_WAIT
    assert [(m, _normalise(run, p, tmp_path)) for m, p in run["gh"].requests] == _OFF_GH
    assert [sha for _, sha, _ in run["waits"]] == [run["recorded"]]
    for kind in _NEW_KINDS:
        assert _rows(run, kind) == []


def test_switch_on_unresolvable_head_falls_back_typed(tmp_path, env):
    """S1 step 12 / No-silent-seams: switch on, the head read after push fails; one typed
    unresolved row carries the reason and the CI wait falls back to the recorded commit."""
    env.setenv("SHIP_CI_WAIT_PUSHED_HEAD", "true")
    reset_config()

    def _failing_after_push(pushes):
        def _head(path):
            if pushes:
                raise GitError(["rev-parse", "HEAD"], 128, "boom")
            return G._default_head_sha(path)
        return _head

    run = _run_wave(tmp_path, env, resumed=True, head_sha=_failing_after_push)
    recorded = run["recorded"]
    assert [sha for _, sha, _ in run["waits"]] == [recorded]
    unresolved = _rows(run, event_ship_ci_wait_pushed_head_unresolved)
    assert len(unresolved) == 1
    assert unresolved[0]["detail"]["recorded_sha"] == recorded
    assert unresolved[0]["detail"]["reason"] == "head_sha_read_failed"
    assert _rows(run, event_ship_ci_wait_pushed_head_diverged) == []


def test_knob_default_on_and_any_non_off_word_reads_on(env):
    """E14: SHIP_CI_WAIT_PUSHED_HEAD unset reads on; a non-off word reads on, unreported."""
    env.delenv("SHIP_CI_WAIT_PUSHED_HEAD", raising=False)
    reset_config()
    assert config().ship_ci_wait_pushed_head is True
    assert unrecognized_bool_settings({"SHIP_CI_WAIT_PUSHED_HEAD": "maybe"}) == []
