"""B44: resume-idempotent workspace provisioning. A resumed graph that replays
the provision step for the same run_id+slug must never die on its own dead
incarnation's leftover worktree (R1 resume-at-last-node; E4 dangling worktree).
Reuse on lease match, heal on mismatch, and any residual leftover-workspace
failure is ENVIRONMENT-class (E14 family), never work."""

import pytest

from loom.core.graph import _classify_ship_failure
from loom.workspace.git import GitError, run_git
from loom.workspace.isolation import provision
from loom.workspace.worktrees import load_leases, worktree_path

pytestmark = pytest.mark.unit


def _leased_at(home, path):
    return [le for le in load_leases(home) if le.state == "leased" and le.path == str(path)]


@pytest.mark.slow
def test_replay_same_run_reuses_worktree(origin, home):
    """R1: a second provision for the same run_id+slug returns the EXACT same
    path/branch/lease — no error, no second worktree."""
    ws1 = provision(str(origin), home=home, user_id="u1", run_id="r1", slug="alpha",
                    isolation="worktree")
    ws2 = provision(str(origin), home=home, user_id="u1", run_id="r1", slug="alpha",
                    isolation="worktree")
    assert ws2.path == ws1.path
    assert ws2.branch == ws1.branch
    assert ws2.lease_id == ws1.lease_id  # reused the SAME lease, no new one
    assert len(_leased_at(home, ws1.path)) == 1


@pytest.mark.slow
def test_stale_leftover_is_healed(origin, home):
    """E4: a leftover worktree + branch whose lease no longer matches (dead
    incarnation, add/lease crash window) is healed — removed and recreated —
    and provision succeeds instead of raising 'worktree path already exists'."""
    ws1 = provision(str(origin), home=home, user_id="u1", run_id="r1", slug="alpha",
                    isolation="worktree")
    (home / "leases" / f"{ws1.lease_id}.json").unlink()  # dead incarnation: lease gone
    ws2 = provision(str(origin), home=home, user_id="u1", run_id="r1", slug="alpha",
                    isolation="worktree")
    assert ws2.path == ws1.path
    assert ws2.path.exists()
    head = run_git(["-C", str(ws2.path), "branch", "--show-current"]).stdout.strip()
    assert head == ws2.branch  # recreated cleanly on its own branch
    assert len(_leased_at(home, ws2.path)) == 1


def test_fresh_provision_unchanged(origin, home):
    """R1 baseline: a provision with no pre-existing worktree behaves exactly as
    before — a checked-out dir on its deterministic impl/<slug>-<run> branch."""
    ws = provision(str(origin), home=home, user_id="u1", run_id="fresh", slug="beta",
                   isolation="worktree")
    assert ws.path.exists()
    assert ws.branch == "impl/beta-fresh"
    head = run_git(["-C", str(ws.path), "branch", "--show-current"]).stdout.strip()
    assert head == ws.branch
    assert len(_leased_at(home, ws.path)) == 1


@pytest.mark.slow
def test_unclearable_leftover_is_environment_class(origin, home):
    """E14 family: a leftover the heal cannot clear (a plain-file remnant at the
    target path, unremovable as a worktree) fails as ENVIRONMENT, never work —
    the exact taxonomy the classifier assigns to GitError. FileExistsError, the
    old 'already exists' failure, classified as work (None): the defect B44
    eliminates."""
    path = worktree_path(home, "u1", "r1", "gamma")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("half-created remnant")  # a FILE, not a worktree dir
    with pytest.raises(GitError) as excinfo:
        provision(str(origin), home=home, user_id="u1", run_id="r1", slug="gamma",
                  isolation="worktree")
    assert _classify_ship_failure(excinfo.value) == "environment"
    assert _classify_ship_failure(FileExistsError("x")) is None
