"""Provisioned workspaces bind agent-issued git to loom's commit identity.

Matrix: S1-6/13 (isolation dispatch, both modes)
"""

import os
import subprocess
from pathlib import Path

import pytest

from loom.workspace.git import LOOM_COMMIT_EMAIL, LOOM_COMMIT_NAME, GitError
from loom.workspace.isolation import apply_commit_identity, provision, teardown

pytestmark = [pytest.mark.unit, pytest.mark.slow]


def _hostile_env(tmp_path: Path) -> dict[str, str]:
    owner_cfg = tmp_path / "owner-gitconfig"
    owner_cfg.write_text("[user]\n\tname = Owner Person\n\temail = owner@example.com\n")
    iso_home = tmp_path / "iso-home"
    iso_home.mkdir()
    env = {
        k: v for k, v in os.environ.items() if not k.startswith(("GIT_AUTHOR_", "GIT_COMMITTER_"))
    }
    env.update(HOME=str(iso_home), GIT_CONFIG_GLOBAL=str(owner_cfg), GIT_CONFIG_NOSYSTEM="1")
    env.pop("EMAIL", None)
    return env


@pytest.mark.parametrize("mode", ["worktree", "clone"])
def test_agent_commit_in_provisioned_workspace_is_loom(origin, home, tmp_path, mode):
    """S1-6/13: a plain agent `git commit` in a provisioned workspace is authored+committed as loom despite a global config naming the owner; regression lock for the provisioning-time identity write."""
    ws = provision(
        str(origin), home=home, user_id="u1", run_id="r1", slug=f"id-{mode}", isolation=mode
    )
    env = _hostile_env(tmp_path)
    (ws.path / "agent.txt").write_text("x\n")
    subprocess.run(["git", "-C", str(ws.path), "add", "agent.txt"], env=env, check=True)
    subprocess.run(
        ["git", "-C", str(ws.path), "commit", "-q", "-m", "agent work"], env=env, check=True
    )
    out = subprocess.run(
        ["git", "-C", str(ws.path), "log", "-1", "--format=%an <%ae>|%cn <%ce>"],
        env=env,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    ident = f"{LOOM_COMMIT_NAME} <{LOOM_COMMIT_EMAIL}>"
    assert out == f"{ident}|{ident}"
    teardown(ws, home=home, force=True)


def test_identity_never_written_to_origin(origin, home):
    """S1-6/13: the identity write lands in the loom-owned workspace repo, never the origin (stand-in for a human checkout)."""
    provision(
        str(origin), home=home, user_id="u1", run_id="r-wt", slug="o-wt", isolation="worktree"
    )
    provision(str(origin), home=home, user_id="u1", run_id="r-cl", slug="o-cl", isolation="clone")
    got = subprocess.run(
        ["git", "config", "--file", str(origin / "config"), "--get", "user.name"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert got.returncode == 1


def test_identity_write_failure_is_loud(tmp_path, monkeypatch):
    """S1-6/13: a failed identity write raises GitError (environment via _provision_ws), never a silent skip."""
    d = tmp_path / "not-a-repo"
    d.mkdir()
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    with pytest.raises(GitError):
        apply_commit_identity(d)
