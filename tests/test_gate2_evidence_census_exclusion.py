"""loom-evidence-artifact-census-exclusion — the run machinery's own evidence
artifact (evidence.json, written by loom.gate2.evidence.write_bundle) is made
diff-invisible to the boundary census AT ITS WRITE SITE, so a clean run passes
its own gate while genuine out-of-scope edits are still flagged.
SIMULATION: B22 (§3 boundary census; run-machinery artifact exclusion at write site).
"""
from __future__ import annotations

import subprocess

import pytest

from loom.gate2 import checks
from loom.gate2.evidence import EVIDENCE_FILENAME, write_bundle

pytestmark = pytest.mark.unit


def _git(path, *args):
    return subprocess.run(["git", "-C", str(path), *args],
                          capture_output=True, text=True, check=True)


def _init_repo(path):
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q")
    _git(path, "config", "user.email", "t@t")
    _git(path, "config", "user.name", "t")


def _commit(path, msg):
    _git(path, "add", "-A")
    _git(path, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", msg)
    return _git(path, "rev-parse", "HEAD").stdout.strip()


def _write_evidence(wt):
    return write_bundle(str(wt),
                        contract={"base_sha": "x", "allowed_files": [], "forbidden_files": []},
                        code=0, report="", clock=lambda: "2026-01-01T00:00:00Z",
                        tool_versions={"git": "g", "python": "p"})


@pytest.mark.slow
def test_self_written_evidence_absent_from_census(tmp_path):
    """Regression: a run that writes ONLY its own evidence.json passes the boundary
    census — the artifact is not reported as a changed/untracked path."""
    wt = tmp_path / "wt"
    _init_repo(wt)
    (wt / "a.py").write_text("x = 1\n")
    base = _commit(wt, "base")
    _write_evidence(wt)
    assert (wt / EVIDENCE_FILENAME).is_file()
    assert EVIDENCE_FILENAME not in checks._changed_set(str(wt), base)


@pytest.mark.slow
def test_genuine_out_of_scope_edit_still_flagged(tmp_path):
    """Narrowness: a genuine untracked non-artifact file in the SAME run is still
    seen by the census — the fix does not blanket-suppress untracked files."""
    wt = tmp_path / "wt"
    _init_repo(wt)
    (wt / "a.py").write_text("x = 1\n")
    base = _commit(wt, "base")
    _write_evidence(wt)
    (wt / "sneaky.py").write_text("y = 2\n")
    changed = checks._changed_set(str(wt), base)
    assert "sneaky.py" in changed
    assert EVIDENCE_FILENAME not in changed


def test_exclusion_rides_the_write_site_idempotently(tmp_path):
    """The exclusion is registered at the single write route (write_bundle), not by a
    consumer-side denylist: after the write EVIDENCE_FILENAME is in the repo's
    .git/info/exclude, and a second write does not duplicate the line."""
    wt = tmp_path / "wt"
    _init_repo(wt)
    _write_evidence(wt)
    exclude = wt / ".git" / "info" / "exclude"
    assert exclude.read_text().splitlines().count(EVIDENCE_FILENAME) == 1
    _write_evidence(wt)
    assert exclude.read_text().splitlines().count(EVIDENCE_FILENAME) == 1


@pytest.mark.slow
def test_exclusion_resolves_linked_worktree_common_dir(tmp_path):
    """Production isolation is a linked worktree (.git is a gitfile); git reads
    info/exclude only from the shared common dir. write_bundle must resolve there,
    so the artifact is invisible to `git status --untracked-files=all` in the wt."""
    mirror = tmp_path / "mirror"
    _init_repo(mirror)
    (mirror / "a.py").write_text("x = 1\n")
    _commit(mirror, "base")
    wt = tmp_path / "wt"
    _git(mirror, "worktree", "add", "-q", str(wt))
    _write_evidence(wt)
    common_exclude = mirror / ".git" / "info" / "exclude"
    assert EVIDENCE_FILENAME in common_exclude.read_text().splitlines()
    status = _git(wt, "status", "--porcelain", "--untracked-files=all").stdout
    assert EVIDENCE_FILENAME not in status
