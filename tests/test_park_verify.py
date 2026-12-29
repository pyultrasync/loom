"""Hermetic tests for loom/park_verify.py (park-claim-verifier-pure).

SIMULATION: B25 park-claim evidence -- makes a factually-false park (e.g. run
1787895a's 'loom/ui/routes.py is ABSENT at HEAD') mechanically detectable.
"""

from __future__ import annotations

import pytest

from loom.park_verify import (
    RepoClaim,
    Verdict,
    WorkspaceUnresolvedError,
    check_claim,
    extract_claim,
    verify,
)

pytestmark = pytest.mark.unit


def test_absent_claim_contradicted_when_file_exists(tmp_path):
    (tmp_path / "loom" / "ui").mkdir(parents=True)
    (tmp_path / "loom" / "ui" / "routes.py").write_text("x = 1\n")
    r = verify("loom/ui/routes.py is ABSENT at HEAD", tmp_path)
    assert r.verdict is Verdict.CONTRADICTED
    assert r.claim == RepoClaim(kind="file_absent", path="loom/ui/routes.py")
    assert "routes.py" in r.output
    assert r.command.startswith("ls -ld")


def test_absent_claim_confirmed_when_file_missing(tmp_path):
    r = verify("loom/ui/routes.py is ABSENT at HEAD", tmp_path)
    assert r.verdict is Verdict.CONFIRMED
    assert r.command  # command recorded even on confirm
    assert r.output  # ls 'No such file' stderr captured for the ledger


def test_present_claim_both_ways(tmp_path):
    (tmp_path / "a.py").write_text("1\n")
    assert verify("a.py exists at HEAD", tmp_path).verdict is Verdict.CONFIRMED
    assert verify("b.py exists at HEAD", tmp_path).verdict is Verdict.CONTRADICTED


def test_grep_present_claim_both_ways(tmp_path):
    (tmp_path / "mod.py").write_text("def run_agent():\n    pass\n")
    hit = verify("grep 'run_agent' mod.py matches", tmp_path)
    assert hit.verdict is Verdict.CONFIRMED
    assert hit.claim.kind == "grep_present"
    assert hit.claim.pattern == "run_agent"
    assert hit.command.startswith("grep -rn")
    miss = verify("grep 'run_agent' other.py matches", tmp_path)
    assert miss.verdict is Verdict.CONTRADICTED


def test_grep_absent_claim_both_ways(tmp_path):
    (tmp_path / "mod.py").write_text("clean = True\n")
    ok = verify("grep 'TODO' mod.py finds nothing", tmp_path)
    assert ok.claim.kind == "grep_absent"
    assert ok.verdict is Verdict.CONFIRMED
    (tmp_path / "bad.py").write_text("# TODO fix\n")
    bad = verify("grep 'TODO' bad.py finds nothing", tmp_path)
    assert bad.verdict is Verdict.CONTRADICTED


def test_free_text_reason_is_no_claim(tmp_path):
    r = verify("missing OAuth credentials for the staging tenant", tmp_path)
    assert r.verdict is Verdict.NO_CLAIM
    assert r.claim is None
    assert r.command == ""
    assert r.output == ""


def test_empty_reason_is_no_claim(tmp_path):
    assert extract_claim("") is None
    assert verify("", tmp_path).verdict is Verdict.NO_CLAIM


def test_missing_workspace_raises_environment_not_confirmed(tmp_path):
    """prereq-check-inside-provisioned-workspace: a file-absent claim against a
    NON-EXISTENT workspace is unverifiable -> WorkspaceUnresolvedError (environment),
    never a silent CONFIRMED that parks the issue Blocked. SIMULATION: E14."""
    missing = tmp_path / "no_such_clone"
    with pytest.raises(WorkspaceUnresolvedError):
        verify("loom/ui/routes.py is ABSENT at HEAD", missing)


def test_free_text_no_claim_unaffected_by_missing_workspace(tmp_path):
    """A free-text park (no repo-state claim) stays NO_CLAIM even with an absent
    workspace — the guard fires only for an extractable claim. SIMULATION: E14."""
    r = verify("missing OAuth credentials", tmp_path / "gone")
    assert r.verdict is Verdict.NO_CLAIM


def test_check_claim_direct_grep_present(tmp_path):
    (tmp_path / "m.py").write_text("marker\n")
    claim = RepoClaim(kind="grep_present", path="m.py", pattern="marker")
    assert check_claim(claim, tmp_path).verdict is Verdict.CONFIRMED
