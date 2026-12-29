"""Worktree lifecycle + concurrency + doctor. Matrix: S1-6/13 (lifecycle),
E4 (doctor both directions, grace, quarantine), C1 (two users, one repo —
now two mirrors: tenancy isolation), C5 (adds racing ref-moving fetches)."""

import shutil
import threading
from pathlib import Path

import pytest

from loom.workspace.git import GitError, run_git
from loom.workspace.isolation import provision, teardown
from loom.workspace.mirrors import ensure_mirror, fetch
from loom.workspace.worktrees import (
    add_worktree,
    doctor,
    load_leases,
    push_branch,
    remove_workspace,
)
from tests.conftest import IDENT, commit_all

pytestmark = [pytest.mark.unit, pytest.mark.slow]

NO_GRACE = {"grace_sec": 0.0}


def _add(mirror, origin, home, user="u1", run="r1", slug="alpha"):
    return add_worktree(mirror, str(origin), home=home, user_id=user, run_id=run, slug=slug)


def _push_new_commit(origin, tmp_path, name):
    clone = tmp_path / f"pusher-{name}"
    run_git(["clone", str(origin), str(clone)])
    (clone / f"{name}.txt").write_text(name)
    run_git(["-C", str(clone), "add", f"{name}.txt"])
    run_git(["-C", str(clone), *IDENT, "commit", "-m", name])
    run_git(["-C", str(clone), "push", "origin", "main"])


# ── S1-6/13: full lifecycle ──────────────────────────────────────────


def test_add_commit_push_remove_lifecycle(origin, home):
    mirror = ensure_mirror(str(origin), "u1", home)
    lease = _add(mirror, origin, home)
    wt = lease.path
    (Path(wt) / "work.txt").write_text("done\n")
    run_git(["-C", wt, "add", "work.txt"])
    run_git(["-C", wt, *IDENT, "commit", "-m", "agent work"])
    run_git(["-C", str(mirror), "rev-parse", f"refs/heads/{lease.branch}"])
    push_branch(lease)
    run_git(["-C", str(origin), "rev-parse", f"refs/heads/{lease.branch}"])
    remove_workspace(lease, home=home)
    assert not Path(wt).exists()
    assert [le.state for le in load_leases(home)] == ["closed"]


def test_duplicate_worktree_path_rejected(origin, home):
    mirror = ensure_mirror(str(origin), "u1", home)
    _add(mirror, origin, home)
    with pytest.raises(FileExistsError):
        _add(mirror, origin, home)


# ── E4 + red-review #4: the doctor ───────────────────────────────────


def test_doctor_prunes_dead_keeps_live(origin, home):
    mirror = ensure_mirror(str(origin), "u1", home)
    dead = _add(mirror, origin, home, run="dead-run", slug="a")
    live = _add(mirror, origin, home, run="live-run", slug="b")
    report = doctor(home, is_run_alive=lambda rid: rid == "live-run", **NO_GRACE)
    assert report["pruned"] == [dead.id]
    assert report["kept"] == [live.id]
    assert report["failed"] == [] and report["quarantined"] == []
    assert not Path(dead.path).exists()
    assert Path(live.path).exists()


def test_doctor_grace_window_protects_fresh_leases(origin, home):
    """#4a: a just-provisioned worktree is NEVER reaped, even with its run
    not yet registered as alive."""
    mirror = ensure_mirror(str(origin), "u1", home)
    lease = _add(mirror, origin, home, run="not-yet-registered", slug="fresh")
    report = doctor(home, is_run_alive=lambda _: False, grace_sec=300.0)
    assert report["kept"] == [lease.id] and report["pruned"] == []
    assert Path(lease.path).exists()


def test_doctor_orphan_sweep_finds_leaseless_worktrees(origin, home):
    """#4b: reality→lease direction — a worktree with no lease (add/lease
    crash window) is found and removed."""
    mirror = ensure_mirror(str(origin), "u1", home)
    lease = _add(mirror, origin, home, run="r", slug="orphan")
    (Path(home) / "leases" / f"{lease.id}.json").unlink()  # simulate the crash window
    report = doctor(home, is_run_alive=lambda _: False, **NO_GRACE)
    assert report["orphans_removed"] == [lease.path]
    assert not Path(lease.path).exists()
    assert run_git(["-C", str(mirror), "fsck", "--strict"]).returncode == 0


def test_orphan_sweep_never_touches_live_run_even_with_torn_lease(origin, home):
    """Red-review finding A: a torn lease file must NOT turn a LIVE agent's
    worktree into an 'orphan' — liveness gates the sweep via the run id in the
    path, independent of lease readability."""
    mirror = ensure_mirror(str(origin), "u1", home)
    lease = _add(mirror, origin, home, run="LIVE", slug="a")
    (Path(home) / "leases" / f"{lease.id}.json").write_text("")  # power-loss torn lease
    report = doctor(home, is_run_alive=lambda rid: rid == "LIVE", **NO_GRACE)
    assert report["quarantined"] == [f"{lease.id}.json"]
    assert report["orphans_removed"] == []  # the live run's work was NOT deleted
    assert Path(lease.path).exists()


def test_doctor_quarantines_torn_lease_and_continues(origin, home):
    """#4d: one unreadable lease file must not poison the sweep."""
    mirror = ensure_mirror(str(origin), "u1", home)
    dead = _add(mirror, origin, home, run="dead", slug="a")
    (Path(home) / "leases" / "torn.json").write_text("")  # zero-length crash artifact
    report = doctor(home, is_run_alive=lambda _: False, **NO_GRACE)
    assert report["quarantined"] == ["torn.json"]
    assert report["pruned"] == [dead.id]  # sweep still did its job


def test_doctor_handles_vanished_dir(origin, home):
    mirror = ensure_mirror(str(origin), "u1", home)
    lease = _add(mirror, origin, home, run="dead", slug="gone")
    shutil.rmtree(lease.path)
    report = doctor(home, is_run_alive=lambda _: False, **NO_GRACE)
    assert report["pruned"] == [lease.id]
    assert run_git(["-C", str(mirror), "fsck", "--strict"]).returncode == 0


# ── C1: two users, one repo — tenancy isolation ──────────────────────


def test_two_users_same_repo_are_isolated(origin, home):
    """Per-user mirrors: users share NOTHING — no refs visibility, no common
    hooks dir (the red-review #6 cross-tenant channel is structurally gone)."""
    m1 = ensure_mirror(str(origin), "u1", home)
    m2 = ensure_mirror(str(origin), "u2", home)
    assert m1 != m2
    errors: list[Exception] = []

    def work(mirror, user, slug):
        try:
            lease = _add(mirror, origin, home, user=user, run=f"run-{user}", slug=slug)
            (Path(lease.path) / f"{user}.txt").write_text(user)
            run_git(["-C", lease.path, "add", f"{user}.txt"])
            run_git(["-C", lease.path, *IDENT, "commit", "-m", f"by {user}"])
        except Exception as e:  # noqa: BLE001 — collected for the assertion
            errors.append(e)

    threads = [
        threading.Thread(target=work, args=(m, u, s))
        for m, u, s in [(m1, "u1", "a"), (m2, "u2", "b")]
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert errors == []
    run_git(["-C", str(m1), "rev-parse", "refs/heads/impl/a-run-u1"])
    # u1's branch is INVISIBLE in u2's mirror — the isolation assertion
    with pytest.raises(GitError):
        run_git(["-C", str(m2), "rev-parse", "refs/heads/impl/a-run-u1"])
    for m in (m1, m2):
        assert run_git(["-C", str(m), "fsck", "--strict"]).returncode == 0


# ── C5: adds racing fetches that actually move refs ──────────────────


def test_adds_racing_refmoving_fetches_stress(origin, home, tmp_path):
    mirror = ensure_mirror(str(origin), "u1", home)
    for i in range(3):  # every fetch below has real ref updates to apply
        _push_new_commit(origin, tmp_path, f"c{i}")
    errors: list[Exception] = []

    def add_one(i: int):
        try:
            _add(mirror, origin, home, user="u1", run=f"r{i}", slug=f"s{i}")
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    def fetch_one():
        try:
            fetch(mirror)
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=add_one, args=(i,)) for i in range(6)]
    threads += [threading.Thread(target=fetch_one) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=120)
    assert errors == []
    assert len([le for le in load_leases(home) if le.state == "leased"]) == 6
    assert run_git(["-C", str(mirror), "fsck", "--strict"]).returncode == 0


# ── isolation dispatch: both modes, same shape AND same lifecycle ────


def test_provision_worktree_and_clone_same_shape(origin, home):
    ws_w = provision(str(origin), home=home, user_id="u1", run_id="r1", slug="wt", isolation="worktree")
    ws_c = provision(str(origin), home=home, user_id="u1", run_id="r1", slug="cl", isolation="clone")
    for ws in (ws_w, ws_c):
        assert ws.path.exists() and ws.branch.startswith("impl/")
        head = run_git(["-C", str(ws.path), "branch", "--show-current"]).stdout.strip()
        assert head == ws.branch
        assert ws.lease_id  # red-review #5: clone mode is leased too
    teardown(ws_w, home=home)
    teardown(ws_c, home=home)
    assert not ws_w.path.exists() and not ws_c.path.exists()
    assert all(le.state == "closed" for le in load_leases(home))


def test_clone_mode_can_push_and_is_doctored(origin, home):
    """Red-review #5: the fallback mode has full parity — push works, and the
    doctor reaps a dead clone."""
    ws = provision(str(origin), home=home, user_id="u1", run_id="dead", slug="cl", isolation="clone")
    (ws.path / "c.txt").write_text("x\n")
    run_git(["-C", str(ws.path), "add", "c.txt"])
    commit_all(ws.path, "clone work")
    lease = next(le for le in load_leases(home) if le.id == ws.lease_id)
    push_branch(lease)
    run_git(["-C", str(origin), "rev-parse", f"refs/heads/{ws.branch}"])
    report = doctor(home, is_run_alive=lambda _: False, **NO_GRACE)
    assert lease.id in report["pruned"]
    assert not ws.path.exists()


def test_clone_bare_push_blocked_for_agent_issued_git(origin, home, tmp_path):
    """Red-review finding C: repo-level push.default=nothing must reach clone
    mode too, and it must bind AGENT-issued git (raw subprocess, hostile
    global config, none of loom's env pins)."""
    import os
    import subprocess

    ws = provision(str(origin), home=home, user_id="u1", run_id="r1", slug="cl", isolation="clone")
    evil = tmp_path / "evil-gitconfig"
    evil.write_text("[push]\n\tdefault = matching\n")
    env = {**os.environ, "GIT_CONFIG_GLOBAL": str(evil)}
    (ws.path / "w.txt").write_text("x\n")
    subprocess.run(["git", "-C", str(ws.path), "add", "w.txt"], env=env, check=True)
    subprocess.run(
        ["git", "-C", str(ws.path), "-c", "user.name=t", "-c", "user.email=t@t",
         "-c", "commit.gpgsign=false", "commit", "-m", "agent work"],
        env=env, check=True,
    )
    bare_push = subprocess.run(
        ["git", "-C", str(ws.path), "push"], env=env, capture_output=True, text=True, check=False
    )
    assert bare_push.returncode != 0
    assert "nothing" in bare_push.stderr  # push.default=nothing engaged
    # origin's main did not move
    run_git(["-C", str(origin), "rev-parse", "refs/heads/main"])
    with pytest.raises(GitError):
        run_git(["-C", str(origin), "rev-parse", f"refs/heads/{ws.branch}"])


def test_unknown_isolation_rejected(origin, home):
    with pytest.raises(ValueError, match="unknown ISOLATION"):
        provision(str(origin), home=home, user_id="u", run_id="r", slug="s", isolation="chroot")


@pytest.mark.unit
def test_injected_files_excluded_from_diff(origin, home):
    """Verify exclude-by-construction: injected paths are invisible to git status.
    Simulation ID: loom-inject-exclude-by-construction / T5"""
    import subprocess

    mirror = ensure_mirror(str(origin), "u1", home)
    lease = _add(mirror, origin, home)
    wt = Path(lease.path)

    # In a linked worktree, .git is a gitfile; git reads info/exclude from the
    # common dir (mirror/.git), not the per-worktree gitdir.
    gitfile = wt / ".git"
    per_wt_gitdir = Path(gitfile.read_text().strip().split(": ", 1)[1])
    commondir_rel = (per_wt_gitdir / "commondir").read_text().strip()
    common_gitdir = (per_wt_gitdir / commondir_rel).resolve()
    exclude_file = common_gitdir / "info" / "exclude"
    exclude_text = exclude_file.read_text()

    assert "loom_injected_credentials.env" in exclude_text.splitlines()
    assert "loom_injected_material/" in exclude_text.splitlines()

    # Write injected files into the worktree
    (wt / "loom_injected_credentials.env").write_text("secret=x")
    mat_dir = wt / "loom_injected_material"
    mat_dir.mkdir()
    (mat_dir / "token.txt").write_text("tok")

    status1 = subprocess.run(
        ["git", "-C", str(wt), "status", "--porcelain"],
        capture_output=True, text=True, check=True,
    )
    assert "loom_injected_credentials.env" not in status1.stdout
    assert "loom_injected_material/" not in status1.stdout
    assert "loom_injected_material" not in status1.stdout

    # A non-matching file must be visible — prove the exclude is path-exact
    (wt / "stray.env").write_text("other=1")
    status2 = subprocess.run(
        ["git", "-C", str(wt), "status", "--porcelain"],
        capture_output=True, text=True, check=True,
    )
    assert "stray.env" in status2.stdout
