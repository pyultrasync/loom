"""Private-origin READ auth — the battle-test-829b1548 lesson.

The ship-token seam authenticated only the push; mirror clone/fetch hit a
private https origin anonymously and died at first provision ('could not read
Username'). The fix threads the SAME askpass env (never argv, never URL) into
the read path: graph builds it from deps.ship_token, provision/ensure_mirror/
fetch pass it to the git seam. Hermetic: recording fake run_git, no network.
"""

from __future__ import annotations

import pytest

import loom.workspace.mirrors as M
from loom.workspace.mirrors import ensure_mirror

pytestmark = pytest.mark.unit


class RecordingGit:
    def __init__(self) -> None:
        self.calls: list[tuple[list[str], dict | None]] = []

    def __call__(self, args, *, extra_env=None, **kw):
        self.calls.append((list(args), extra_env))
        from types import SimpleNamespace

        return SimpleNamespace(stdout="", returncode=0)


def test_ensure_mirror_fetch_carries_auth_env(tmp_path, monkeypatch):
    fake = RecordingGit()
    monkeypatch.setattr(M, "run_git", fake)
    monkeypatch.setattr(M, "apply_safety_config", lambda p: None)
    env = {"GIT_ASKPASS": "/x/askpass", "LOOM_SHIP_TOKEN": "tok"}
    ensure_mirror("https://github.com/o/r", "u1", tmp_path, auth_env=env)
    fetches = [(a, e) for a, e in fake.calls if "fetch" in a]
    assert fetches, "ensure_mirror must fetch"
    assert all(e == env for _, e in fetches)  # the credential rides EVERY fetch
    non_fetch = [(a, e) for a, e in fake.calls if "fetch" not in a]
    assert all(e is None for _, e in non_fetch)  # local ops stay env-clean


def test_ensure_mirror_anonymous_without_auth(tmp_path, monkeypatch):
    fake = RecordingGit()
    monkeypatch.setattr(M, "run_git", fake)
    monkeypatch.setattr(M, "apply_safety_config", lambda p: None)
    ensure_mirror("https://github.com/o/public", "u1", tmp_path)
    assert all(e is None for _, e in fake.calls)  # public: no env at all


def test_graph_builds_askpass_env_from_ship_token(tmp_path, monkeypatch):
    """_provision_ws: https + stored token -> askpass env reaches provision;
    local path -> no token lookup at all."""
    import loom.core.graph as G

    seen: dict = {}

    def fake_provision(repo_url, *, auth_env=None, **kw):
        seen["auth_env"] = auth_env
        from loom.workspace.isolation import Workspace

        wt = tmp_path / "wt"
        wt.mkdir(exist_ok=True)
        return Workspace(path=wt, branch="b", mode="worktree", lease_id="L")

    monkeypatch.setattr(G, "_real_provision", fake_provision)
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "c.sqlite"))
    from loom.config import reset_config

    reset_config()
    deps = G.GraphDeps(plane=None, engine=None, run_agent=lambda *a, **k: None,
                       ship_token=lambda user_id: "tok-9",
                       run_gate2=lambda workspace, contract: (0, ""),
                       sleep=lambda s: None, monotonic=lambda: 0.0, now=lambda: 0.0)
    state = {"repo_url": "https://github.com/o/r", "user_id": "u1", "run_id": "r1"}
    G._provision_ws(deps, state, "p1")
    assert seen["auth_env"] is not None
    assert seen["auth_env"]["LOOM_SHIP_TOKEN"] == "tok-9"
    assert "GIT_ASKPASS" in seen["auth_env"]

    deps2 = G.GraphDeps(plane=None, engine=None, run_agent=lambda *a, **k: None,
                        ship_token=lambda user_id: pytest.fail("local path must not read token"),
                        run_gate2=lambda workspace, contract: (0, ""),
                        sleep=lambda s: None, monotonic=lambda: 0.0, now=lambda: 0.0)
    G._provision_ws(deps2, {"repo_url": str(tmp_path), "user_id": "u", "run_id": "r"}, "p1")
    assert seen["auth_env"] is None
    reset_config()
