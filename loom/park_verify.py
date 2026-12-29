"""Pure park-claim extractor + repo-state check runner (park-claim-verifier-pure).

Parses a ParkedPlan.blocked_reason (free text; field defined in
loom/core/contracts.py:131) for a deterministic repo-state claim -- a
file-absent/file-present expectation or a grep expectation -- and executes that
cited check against an explicit local clone directory, returning a typed
CheckResult carrying the raw command + captured output for the park ledger. No
orchestrator imports, no network, no git-remote access: the only side effect is
running ``ls``/``grep`` against the given directory. Anything the deterministic
patterns do not recognise is NO_CLAIM (unverifiable free text).
"""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

_PATH = r"[A-Za-z0-9_][A-Za-z0-9_./-]*\.[A-Za-z0-9_]+"

_FILE_ABSENT_RE = re.compile(
    rf"(?P<path>{_PATH})\s+(?:is\s+)?"
    r"(?:ABSENT|absent|missing|not\s+present|does\s+not\s+exist|does\s+NOT\s+exist|not\s+exist)"
)
_FILE_PRESENT_RE = re.compile(
    rf"(?P<path>{_PATH})\s+(?:already\s+)?(?:exists|is\s+present|present)"
)
_GREP_RE = re.compile(
    rf"grep\s+(?P<pat>'[^']+'|\"[^\"]+\"|\S+)\s+(?:in\s+)?(?P<path>{_PATH})"
)
_GREP_ABSENT_WORDS = ("no match", "not present", "should not match", "finds nothing", "absent")


class Verdict(str, Enum):
    NO_CLAIM = "no_claim"
    CONFIRMED = "confirmed"
    CONTRADICTED = "contradicted"


class WorkspaceUnresolvedError(Exception):
    """prereq-check-inside-provisioned-workspace: raised by verify() when a park
    check carries an extractable repo-state claim but the workspace does NOT exist
    (clone_dir absent). An unresolvable workspace is an ENVIRONMENT condition the
    orchestrator routes to its environment disposition — never a silent
    CONFIRMED-absent verdict that would park the issue Blocked."""


@dataclass(frozen=True)
class RepoClaim:
    """A checkable repo-state expectation extracted from a blocked_reason."""

    kind: str  # file_absent | file_present | grep_absent | grep_present
    path: str
    pattern: str | None = None


@dataclass(frozen=True)
class CheckResult:
    """Outcome of running a RepoClaim against a clone directory."""

    verdict: Verdict
    command: str
    output: str
    claim: RepoClaim | None


def extract_claim(blocked_reason: str) -> RepoClaim | None:
    """Return the deterministic repo-state claim cited in ``blocked_reason``, or
    None when the text carries no recognised file/grep expectation."""
    text = blocked_reason or ""
    m = _GREP_RE.search(text)
    if m:
        pat = m.group("pat").strip("'\"")
        absent = any(w in text.lower() for w in _GREP_ABSENT_WORDS)
        kind = "grep_absent" if absent else "grep_present"
        return RepoClaim(kind=kind, path=m.group("path"), pattern=pat)
    m = _FILE_ABSENT_RE.search(text)
    if m:
        return RepoClaim(kind="file_absent", path=m.group("path"))
    m = _FILE_PRESENT_RE.search(text)
    if m:
        return RepoClaim(kind="file_present", path=m.group("path"))
    return None


def check_claim(claim: RepoClaim, clone_dir: str | Path) -> CheckResult:
    """Execute ``claim`` against ``clone_dir`` and classify it. Never raises for a
    missing target or missing clone dir -- an absent target is a legitimate
    'not found', not an error."""
    target = Path(clone_dir) / claim.path
    if claim.kind in ("file_absent", "file_present"):
        argv = ["ls", "-ld", str(target)]
        proc = subprocess.run(argv, capture_output=True, text=True, check=False)
        present = proc.returncode == 0
        want_present = claim.kind == "file_present"
        claim_true = present if want_present else not present
    else:
        argv = ["grep", "-rn", claim.pattern or "", str(target)]
        proc = subprocess.run(argv, capture_output=True, text=True, check=False)
        found = proc.returncode == 0
        want_found = claim.kind == "grep_present"
        claim_true = found if want_found else not found
    verdict = Verdict.CONFIRMED if claim_true else Verdict.CONTRADICTED
    output = (proc.stdout + proc.stderr).strip()
    return CheckResult(verdict=verdict, command=" ".join(argv), output=output, claim=claim)


def verify(blocked_reason: str, clone_dir: str | Path) -> CheckResult:
    """Extract then check in one call. NO_CLAIM (empty command/output) when the
    reason carries no deterministic repo-state claim."""
    claim = extract_claim(blocked_reason)
    if claim is None:
        return CheckResult(verdict=Verdict.NO_CLAIM, command="", output="", claim=None)
    if not Path(clone_dir).is_dir():
        raise WorkspaceUnresolvedError(str(clone_dir))
    return check_claim(claim, clone_dir)
