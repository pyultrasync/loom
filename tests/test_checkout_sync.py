import subprocess
import tempfile
from pathlib import Path

import pytest

from loom.core.events import (
    event_checkout_sync_ff,
    event_checkout_sync_noop,
    event_checkout_sync_refused_dirty,
    event_checkout_sync_refused_diverged,
)
from loom.plan.checkout_sync import (
    ALREADY_CURRENT,
    REFUSED_DIRTY,
    REFUSED_DIVERGED,
    SYNCED,
    sync_checkout_ff,
)

pytestmark = pytest.mark.slow


def _git(cwd, *args):
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True)


def _make_repos(tmpdir: Path):
    """Init a bare origin and a clone with one commit on main; return (origin, clone)."""
    origin = tmpdir / "origin"
    scratch = tmpdir / "scratch"
    clone = tmpdir / "clone"

    # bare origin
    subprocess.run(["git", "init", "--bare", str(origin)], check=True, capture_output=True)

    # scratch repo to push the initial commit
    subprocess.run(["git", "init", str(scratch)], check=True, capture_output=True)
    _git(scratch, "config", "user.email", "test@loom.test")
    _git(scratch, "config", "user.name", "Loom Test")
    _git(scratch, "remote", "add", "origin", str(origin))
    (scratch / "init.txt").write_text("init")
    _git(scratch, "add", "init.txt")
    _git(scratch, "commit", "-m", "init")
    _git(scratch, "push", "origin", "HEAD:main")

    # clone from bare origin
    subprocess.run(
        ["git", "clone", str(origin), str(clone)], check=True, capture_output=True
    )
    _git(clone, "config", "user.email", "test@loom.test")
    _git(clone, "config", "user.name", "Loom Test")
    _git(clone, "checkout", "main")

    return origin, clone, scratch


@pytest.mark.unit
def test_sync_ff_behind():
    """SIMULATION: checkout-ff-sync-guard — clone is behind origin; expect SYNCED + ff event."""
    with tempfile.TemporaryDirectory() as td:
        tmpdir = Path(td)
        _origin, clone, scratch = _make_repos(tmpdir)

        # push a second commit to origin via scratch
        (scratch / "second.txt").write_text("second")
        _git(scratch, "add", "second.txt")
        _git(scratch, "commit", "-m", "second")
        _git(scratch, "push", "origin", "HEAD:main")

        events = []
        result = sync_checkout_ff(clone, "main", emit=lambda k, d: events.append((k, d)))

        assert result.outcome == SYNCED
        assert result.sha != ""
        head_sha = subprocess.run(
            ["git", "-C", str(clone), "rev-parse", "HEAD"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        assert result.sha == head_sha
        assert len(events) == 1
        assert events[0][0] == event_checkout_sync_ff


@pytest.mark.unit
def test_sync_noop_already_current():
    """SIMULATION: checkout-ff-sync-guard — clone is up-to-date; expect ALREADY_CURRENT + noop event."""
    with tempfile.TemporaryDirectory() as td:
        tmpdir = Path(td)
        _, clone, _ = _make_repos(tmpdir)

        events = []
        result = sync_checkout_ff(clone, "main", emit=lambda k, d: events.append((k, d)))

        assert result.outcome == ALREADY_CURRENT
        assert len(events) == 1
        assert events[0][0] == event_checkout_sync_noop


@pytest.mark.unit
def test_sync_refused_dirty():
    """SIMULATION: checkout-ff-sync-guard — clone has untracked file; expect REFUSED_DIRTY."""
    with tempfile.TemporaryDirectory() as td:
        tmpdir = Path(td)
        _, clone, _ = _make_repos(tmpdir)

        (clone / "dirty.txt").write_text("x")

        events = []
        result = sync_checkout_ff(clone, "main", emit=lambda k, d: events.append((k, d)))

        assert result.outcome == REFUSED_DIRTY
        assert len(events) == 1
        assert events[0][0] == event_checkout_sync_refused_dirty


@pytest.mark.unit
def test_sync_refused_diverged():
    """SIMULATION: checkout-ff-sync-guard — both sides have new commits; expect REFUSED_DIVERGED."""
    with tempfile.TemporaryDirectory() as td:
        tmpdir = Path(td)
        _origin, clone, scratch = _make_repos(tmpdir)

        # local commit in clone (not pushed)
        (clone / "local.txt").write_text("local")
        _git(clone, "add", "local.txt")
        _git(clone, "commit", "-m", "local only")

        # push a different commit to origin so behind > 0 as well
        (scratch / "remote.txt").write_text("remote")
        _git(scratch, "add", "remote.txt")
        _git(scratch, "commit", "-m", "remote only")
        _git(scratch, "push", "origin", "HEAD:main")

        events = []
        result = sync_checkout_ff(clone, "main", emit=lambda k, d: events.append((k, d)))

        assert result.outcome == REFUSED_DIVERGED
        assert len(events) == 1
        assert events[0][0] == event_checkout_sync_refused_diverged
