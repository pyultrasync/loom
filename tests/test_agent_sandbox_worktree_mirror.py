"""agent-sandbox-worktree-mirror-mount: a linked worktree's container also mounts the run's
own per-user mirror at its identical path. Matrix: S1-4 (run_agent spawn shape); E14
(environment-class refusal for an unsafe or unresolvable mirror)."""
from pathlib import Path

import pytest

from loom.config import Config
from loom.core import transports
from loom.core.agent_sandbox import AgentSandboxConfigError, build_sandbox_command
from loom.core.transports import run_agent
from loom.workspace.git import run_git
from loom.workspace.isolation import Workspace
from loom.workspace.mirrors import ensure_mirror
from loom.workspace.worktrees import add_worktree
from tests.test_transports import SAMPLE, FakeProc, FakeRun

pytestmark = [pytest.mark.unit, pytest.mark.slow]

TOKEN = "tok-SECRET-123"
CMD = ["/h/claude", "-p", "hi", "--model", "m"]


@pytest.fixture
def cfg(monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", TOKEN)
    return Config()


def _mounts(argv):
    out = []
    for i, a in enumerate(argv):
        if a == "--mount":
            out.append(dict(kv.split("=", 1) for kv in argv[i + 1].split(",")))
    return out


def test_worktree_mounts_own_mirror_identical_path(origin, home, cfg):
    """Matrix: S1-4 — worktree: checkout mount + ONE read-write mount of its own mirror."""
    mirror = ensure_mirror(str(origin), "u1", home)
    other = ensure_mirror(str(origin), "u2", home)
    lease = add_worktree(mirror, str(origin), home=home, user_id="u1", run_id="r1", slug="s")
    sc = build_sandbox_command(CMD, lease.path, cfg, base_env={})
    m = _mounts(sc.argv)
    assert len(m) == 2 and sc.argv.count("--mount") == 2
    assert m[0]["src"] == m[0]["dst"] == lease.path
    assert m[1]["src"] == m[1]["dst"]
    assert Path(m[1]["src"]).resolve() == mirror.resolve()
    common = Path(run_git(
        ["-C", lease.path, "rev-parse", "--path-format=absolute", "--git-common-dir"]
    ).stdout.strip()).resolve()
    assert common.is_relative_to(Path(m[1]["src"]).resolve())
    assert "readonly" not in m[1] and "ro" not in m[1]
    assert not any(str(other) in a or str(other.resolve()) in a for a in sc.argv)
    assert "-v" not in sc.argv and "--volume" not in sc.argv


def test_clone_workspace_one_mount(origin, tmp_path, cfg):
    """Matrix: S1-4 — a clone (.git directory) keeps exactly one mount."""
    clone = tmp_path / "clone"
    run_git(["clone", str(origin), str(clone)])
    m = _mounts(build_sandbox_command(CMD, clone, cfg, base_env={}).argv)
    assert m == [{"type": "bind", "src": str(clone), "dst": str(clone)}]


def test_scratch_workspace_one_mount(tmp_path, cfg):
    """Matrix: S1-4 — a non-git scratch dir keeps exactly one mount."""
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    m = _mounts(build_sandbox_command(CMD, scratch, cfg, base_env={}).argv)
    assert m == [{"type": "bind", "src": str(scratch), "dst": str(scratch)}]


def test_comma_mirror_refuses_like_checkout(origin, tmp_path, cfg):
    """Matrix: S1-4, E14 — a ',' in the mirror path refuses exactly like one in the checkout."""
    bare = tmp_path / "mir,ror.git"
    run_git(["clone", "--bare", str(origin), str(bare)])
    run_git(["-C", str(bare), "worktree", "add", "-b", "b", str(tmp_path / "wt"), "main"])
    with pytest.raises(AgentSandboxConfigError) as got:
        build_sandbox_command(CMD, tmp_path / "wt", cfg, base_env={})
    assert got.value.setting == "mirror_path"
    with pytest.raises(AgentSandboxConfigError) as ref:
        build_sandbox_command(CMD, tmp_path / "a,b", cfg, base_env={})
    prefix = "',' is unsafe in --mount: "
    assert got.value.detail.startswith(prefix)
    assert ref.value.detail.startswith(prefix)
    assert type(got.value) is type(ref.value)


def test_unresolvable_pointer_refuses(tmp_path, cfg):
    """Matrix: S1-4, E14 — a .git pointer that resolves nowhere refuses typed, no fallback."""
    w = tmp_path / "w"
    w.mkdir()
    (w / ".git").write_text("gitdir: " + str(tmp_path / "missing"))
    with pytest.raises(AgentSandboxConfigError) as exc:
        build_sandbox_command(CMD, w, cfg, base_env={})
    assert exc.value.setting == "mirror_path"


def _workspace_path(case, origin, home, tmp_path):
    if case == "worktree":
        mirror = ensure_mirror(str(origin), "u1", home)
        return Path(add_worktree(
            mirror, str(origin), home=home, user_id="u1", run_id="r1", slug="s"
        ).path)
    if case == "clone":
        p = tmp_path / "clone"
        run_git(["clone", str(origin), str(p)])
        return p
    p = tmp_path / "scratch"
    p.mkdir()
    return p


@pytest.mark.parametrize("case", ["worktree", "clone", "scratch"])
def test_sandbox_off_byte_identical(case, origin, home, tmp_path, monkeypatch):
    """Matrix: S1-4 — switch off: the builder is never reached; seam args are golden."""
    p = _workspace_path(case, origin, home, tmp_path)
    for key in transports._ENV_ALLOWLIST:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.delenv("AGENT_SANDBOX", raising=False)
    monkeypatch.setenv("PATH", "/usr/bin")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CLAUDE_BIN", "/opt/claude")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", TOKEN)

    def _never(*_a, **_k):
        raise AssertionError("builder reached with the sandbox off")

    monkeypatch.setattr(transports, "build_sandbox_command", _never)
    fake = FakeRun(FakeProc(0, SAMPLE))
    run_agent(Workspace(path=p, branch="b", mode=case, lease_id="L"), "hi", model="m",
              run=fake, cfg=Config())
    assert len(fake.calls) == 1
    assert fake.calls[0][0] == ["/opt/claude", "-p", "hi", "--output-format", "json", "--model", "m"]
    assert fake.calls[0][1] == {
        "cwd": str(p),
        "env": {"PATH": "/usr/bin", "HOME": str(tmp_path), "MODEL_GATE_EXEMPT": "1"},
        "capture_output": True,
        "text": True,
        "timeout": 1800,
    }
