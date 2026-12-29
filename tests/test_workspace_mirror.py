"""Mirror discipline. Matrix: E3 (ensure-on-absent + self-heal), R3 (lock
timeout fails loud), C3 (no auto-gc; maintenance lock-held), plus the
red-review mandates: a mutual-exclusion proof that detects a no-op lock, a
cross-process conflict, and config-environment hygiene."""

import fcntl
import subprocess
import sys
import threading
import time

import pytest

from loom.workspace.git import GitError, run_git
from loom.workspace.mirrors import (
    MirrorLockTimeout,
    ensure_mirror,
    fetch,
    maintenance,
    mirror_lock,
    mirror_path,
    sweep_stale_mirror_locks,
)
from tests.conftest import IDENT, FakeClock

pytestmark = pytest.mark.unit


# ── path derivation is pure, per-user, strict ────────────────────────


def _stale_mirror_lock(home):
    """A bare mirror <dir>.git plus its unheld .lock file."""
    mdir = home / "mirrors" / "u" / "local" / "srv" / "catalogd.git"
    mdir.mkdir(parents=True)
    lock = mdir.parent / (mdir.name + ".lock")
    lock.write_text("")
    return lock


def test_sweep_removes_stale_mirror_lock(tmp_path):
    """B60/E3: a mirror lock with no live holder (crashed owner) is swept."""
    lock = _stale_mirror_lock(tmp_path)
    assert sweep_stale_mirror_locks(tmp_path) == [lock]
    assert not lock.exists()


def test_sweep_keeps_live_held_lock(tmp_path):
    """B60/E3: a lock whose flock is held by a live process is NOT swept."""
    lock = _stale_mirror_lock(tmp_path)
    with open(lock, "w") as fd:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            assert sweep_stale_mirror_locks(tmp_path) == []
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    assert lock.exists()


def test_sweep_scoped_to_mirror_layout(tmp_path):
    """B60/E3: git-internal locks, orphan .git.lock (no sibling dir), and paths
    outside the mirror store are untouched."""
    mdir = tmp_path / "mirrors" / "u" / "local" / "catalogd.git"
    mdir.mkdir(parents=True)
    internal = mdir / "config.lock"           # git-internal, not *.git.lock
    internal.write_text("")
    orphan = tmp_path / "mirrors" / "u" / "gone.git.lock"  # no sibling <name>.git dir
    orphan.write_text("")
    outside = tmp_path / "work" / "state" / "deploy.lock"  # outside the store
    outside.parent.mkdir(parents=True)
    outside.write_text("")
    assert sweep_stale_mirror_locks(tmp_path) == []
    assert internal.exists() and orphan.exists() and outside.exists()


def test_mirror_path_is_per_user(tmp_path):
    assert mirror_path("git@github.com:amiramir99/loom.git", "u1", tmp_path) == (
        tmp_path / "mirrors" / "u1" / "github.com" / "amiramir99" / "loom.git"
    )
    assert mirror_path("https://github.com/amiramir99/loom", "u2", tmp_path) == (
        tmp_path / "mirrors" / "u2" / "github.com" / "amiramir99" / "loom.git"
    )
    assert mirror_path("/srv/repos/thing.git", "u1", tmp_path) == (
        tmp_path / "mirrors" / "u1" / "local" / "srv/repos/thing.git"
    )
    # same repo, different users → different mirrors (tenancy principle 2)
    assert mirror_path("/r/x", "u1", tmp_path) != mirror_path("/r/x", "u2", tmp_path)


def test_mirror_path_rejects_bad_inputs(tmp_path):
    with pytest.raises(ValueError, match="unrecognized repo url"):
        mirror_path("ftp://weird/thing", "u1", tmp_path)
    with pytest.raises(ValueError, match="unsafe user id"):
        mirror_path("/r/x", "../escape", tmp_path)


# ── E3: ensure creates a safe bare mirror, and SELF-HEALS ────────────


@pytest.mark.slow
def test_ensure_creates_bare_with_guardrails(origin, home):
    mirror = ensure_mirror(str(origin), "u1", home)
    assert (mirror / "HEAD").exists()
    cfg = lambda k: run_git(["-C", str(mirror), "config", k]).stdout.strip()
    assert cfg("gc.auto") == "0"
    assert cfg("maintenance.auto") == "false"
    assert cfg("maintenance.strategy") == "none"
    assert cfg("push.default") == "nothing"
    assert "refs/remotes/origin" in cfg("remote.origin.fetch")
    with pytest.raises(GitError):
        run_git(["-C", str(mirror), "config", "remote.origin.mirror"])
    run_git(["-C", str(mirror), "rev-parse", "refs/remotes/origin/main"])


@pytest.mark.slow
def test_ensure_self_heals_lost_config(origin, home):
    """Red-review #2b: a crash window must not leave a mirror unguarded forever."""
    mirror = ensure_mirror(str(origin), "u1", home)
    run_git(["-C", str(mirror), "config", "--unset", "gc.auto"])
    run_git(["-C", str(mirror), "config", "--unset", "remote.origin.url"])
    assert ensure_mirror(str(origin), "u1", home) == mirror  # idempotent
    assert run_git(["-C", str(mirror), "config", "gc.auto"]).stdout.strip() == "0"
    assert run_git(["-C", str(mirror), "config", "remote.origin.url"]).stdout.strip() == str(origin)


@pytest.mark.slow
def test_fetch_picks_up_new_commits(origin, home, tmp_path):
    mirror = ensure_mirror(str(origin), "u1", home)
    before = run_git(["-C", str(mirror), "rev-parse", "refs/remotes/origin/main"]).stdout.strip()
    pusher = tmp_path / "pusher"
    run_git(["clone", str(origin), str(pusher)])
    (pusher / "new.txt").write_text("x\n")
    run_git(["-C", str(pusher), "add", "new.txt"])
    run_git(["-C", str(pusher), *IDENT, "commit", "-m", "new"])
    run_git(["-C", str(pusher), "push", "origin", "main"])
    fetch(mirror)
    after = run_git(["-C", str(mirror), "rev-parse", "refs/remotes/origin/main"]).stdout.strip()
    assert after != before


# ── the lock is a real lock (red-review #7) ──────────────────────────


@pytest.mark.slow
def test_lock_mutual_exclusion_detects_noop(origin, home):
    """A no-op lock fails this instantly: N threads race a critical section
    and we assert at most ONE is ever inside it."""
    mirror = ensure_mirror(str(origin), "u1", home)
    inside = 0
    max_inside = 0
    guard = threading.Lock()

    def critical():
        nonlocal inside, max_inside
        with mirror_lock(mirror, timeout_sec=30):
            with guard:
                inside += 1
                max_inside = max(max_inside, inside)
            time.sleep(0.02)  # force overlap if exclusion is broken
            with guard:
                inside -= 1

    threads = [threading.Thread(target=critical) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert max_inside == 1


@pytest.mark.slow
def test_lock_conflicts_across_processes(origin, home):
    """flock must exclude other PROCESSES, not just threads."""
    mirror = ensure_mirror(str(origin), "u1", home)
    lock_file = mirror.parent / (mirror.name + ".lock")
    holder_src = (
        "import fcntl,sys,time; f=open(sys.argv[1],'w'); "
        "fcntl.flock(f,fcntl.LOCK_EX); print('held',flush=True); time.sleep(5)"
    )
    holder = subprocess.Popen(
        [sys.executable, "-c", holder_src, str(lock_file)],
        stdout=subprocess.PIPE, text=True,
    )
    try:
        assert holder.stdout.readline().strip() == "held"
        with (
            pytest.raises(MirrorLockTimeout),
            mirror_lock(mirror, timeout_sec=0.4, poll_sec=0.05),
        ):
            raise AssertionError("other process holds the lock")
    finally:
        holder.kill()
        holder.wait()


@pytest.mark.slow
def test_lock_timeout_fails_loud_on_fake_clock(origin, home):
    mirror = ensure_mirror(str(origin), "u1", home)
    lock_file = mirror.parent / (mirror.name + ".lock")
    clock = FakeClock()
    with open(lock_file, "w") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX)
        with (
            pytest.raises(MirrorLockTimeout, match="not acquired within"),
            mirror_lock(mirror, timeout_sec=2.0, sleep=clock.sleep, monotonic=clock.monotonic),
        ):
            raise AssertionError("must never enter the locked section")
        assert clock.t >= 2.0


# ── C3: maintenance is explicit and lock-held ────────────────────────


@pytest.mark.slow
def test_maintenance_respects_lock(origin, home):
    mirror = ensure_mirror(str(origin), "u1", home)
    lock_file = mirror.parent / (mirror.name + ".lock")
    clock = FakeClock()
    with open(lock_file, "w") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX)
        with pytest.raises(MirrorLockTimeout):
            maintenance(mirror, sleep=clock.sleep, monotonic=clock.monotonic)
    maintenance(mirror)  # lock free now — succeeds
    assert run_git(["-C", str(mirror), "fsck", "--strict"]).returncode == 0


# ── config-environment hygiene (red-review #6) ───────────────────────


@pytest.mark.slow
def test_host_gitconfig_cannot_alter_behavior(origin, home, tmp_path, monkeypatch):
    """A hostile/hapless global gitconfig (gpgsign on, push.default=matching,
    custom hooks) must be invisible to orchestrator-issued git."""
    evil = tmp_path / "evil-gitconfig"
    evil.write_text(
        "[commit]\n\tgpgsign = true\n[push]\n\tdefault = matching\n"
        "[core]\n\thooksPath = /nonexistent-hooks\n"
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(evil))
    monkeypatch.setenv("HOME", str(tmp_path))
    mirror = ensure_mirror(str(origin), "u1", home)
    # a commit via the seam succeeds — gpgsign/hooksPath were pinned out
    from pathlib import Path

    from loom.workspace.worktrees import add_worktree

    lease = add_worktree(mirror, str(origin), home=home, user_id="u1", run_id="r", slug="hyg")
    Path(lease.path, "f.txt").write_text("x\n")
    run_git(["-C", lease.path, "add", "f.txt"])
    run_git(["-C", lease.path, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "ok"])


@pytest.mark.slow
@pytest.mark.unit
def test_ensure_mirror_refreshes_existing_mirror(tmp_path):
    """A pre-existing mirror must fetch on EVERY ensure so worktrees fork
    from origin's live tip — soak run 30f9504 forked at a stale base."""
    from loom.workspace.git import run_git
    from loom.workspace.mirrors import ensure_mirror
    origin = tmp_path / "origin.git"
    run_git(["init", "-q", "--bare", "--initial-branch=main", str(origin)])
    seed = tmp_path / "seed"
    seed.mkdir()
    run_git(["init", "-q", "-b", "main"], cwd=seed)
    (seed / "a.txt").write_text("x")
    run_git(["-C", str(seed), "add", "a.txt"])
    run_git(["-C", str(seed), "-c", "user.email=t@t", "-c", "user.name=t",
             "commit", "-qm", "seed"])
    run_git(["-C", str(seed), "push", "-q", str(origin), "main:main"])
    home = tmp_path / "home"
    mirror = ensure_mirror(str(origin), "u1", home)
    # origin advances after the mirror exists
    (seed / "b.txt").write_text("y")
    run_git(["-C", str(seed), "add", "b.txt"])
    run_git(["-C", str(seed), "-c", "user.email=t@t", "-c", "user.name=t",
             "commit", "-qm", "advanced"])
    run_git(["-C", str(seed), "push", "-q", str(origin), "main:main"])
    ensure_mirror(str(origin), "u1", home)
    tip = run_git(["-C", str(mirror), "log", "--oneline",
                   "refs/remotes/origin/main"]).stdout
    assert "advanced" in tip


# ── loom-57e75fd6 second hole: a failed base fetch pauses loud, never stale ──


@pytest.mark.slow
def test_failed_origin_fetch_pauses_loud_never_stale_base(origin, home, monkeypatch):
    """loom-57e75fd6 / soak run 30f9504 second hole (SIMULATION E14): a failed
    origin fetch during provisioning must raise LOUD — a GitError the classifier
    maps to `environment` — and NEVER silently return a mirror forked at a stale
    local base. Git failure injected through the run_git seam: no network, no
    clock."""
    import loom.workspace.mirrors as mirrors_mod
    from loom.core.failures import classify_failure

    ensure_mirror(str(origin), "u1", home)  # first ensure: mirror exists + fetched
    real_run_git = mirrors_mod.run_git

    def failing_run_git(args, **kwargs):
        if "fetch" in args:
            raise GitError(
                args, 128,
                "fatal: unable to access origin: Could not resolve host github.com")
        return real_run_git(args, **kwargs)

    monkeypatch.setattr(mirrors_mod, "run_git", failing_run_git)
    # No silent stale-base fallback swallows the failure — it propagates loud.
    with pytest.raises(GitError) as excinfo:
        ensure_mirror(str(origin), "u1", home)
    assert "fetch" in excinfo.value.argv  # the failure names the fetch that failed
    assert classify_failure(excinfo.value) == "environment"


@pytest.mark.slow
def test_clone_mode_failed_base_clone_pauses_loud(origin, home, monkeypatch):
    """Clone-mode parity (#5): a failed base clone during provision raises the
    same loud `environment` GitError — whose argv names the base ref (--branch)
    — never a silent proceed. Seam-injected failure, no network."""
    import loom.workspace.isolation as iso
    from loom.core.failures import classify_failure

    def failing_run_git(args, **kwargs):
        raise GitError(
            args, 128,
            "fatal: unable to access origin: Could not resolve host github.com")

    monkeypatch.setattr(iso, "run_git", failing_run_git)
    with pytest.raises(GitError) as excinfo:
        iso.provision(
            str(origin), home=home, user_id="u1", run_id="r", slug="s",
            isolation="clone", base_branch="main")
    assert "--branch" in excinfo.value.argv and "main" in excinfo.value.argv
    assert classify_failure(excinfo.value) == "environment"
