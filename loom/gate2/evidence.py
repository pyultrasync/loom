"""loom.gate2.evidence — machine-readable evidence bundle emitted at gate time.

Every gate2 invocation (loom.gate2.checks.run) writes ``evidence.json`` into the
run workspace: a self-contained, human-readable proof of what was checked and the
result, so a human — or a later consumer — can audit the gate decision without
re-running anything.

DEFERRED FOLLOW-UP (explicitly out of scope here): risk-tiered AUTO-MERGE
consumption of this bundle — no merge-decision code reads it in this slice. Also
deferred: threading run_id / repo / targeted-test / lint outcomes from the
adjacent Layer-1 stages through the ship seam; this module records those from the
caller-supplied ``facts`` dict when present, null otherwise.

Writes into the ``workspace`` (the run worktree) after the verdict is computed; the
file is untracked and never pushed. stdlib-only; imports nothing from loom.core or
loom.config (SECOND-GATE-SPEC §3, pinned by tests/test_gate2.py and
tests/test_second_gate_injection.py).
"""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

from loom.gate2 import (
    EXIT_BOUNDARY,
    EXIT_PASS,
    EXIT_PROMISED_TEST_MISSING,
    EXIT_RUNAWAY,
)

#: Filename written into the run workspace.
EVIDENCE_FILENAME = "evidence.json"

#: Bundle schema version — bump on any shape change (the golden fixture pins it).
SCHEMA_VERSION = 1

#: Gate2 checks in their fixed precedence (checks._evaluate) and the exit code
#: identifying each. First-fail-wins, so the single exit code deterministically
#: classifies every check as passed / failed / not_evaluated.
_CHECK_ORDER = ["boundary", "promised_tests", "runaway"]
_EXIT_TO_CHECK = {
    EXIT_BOUNDARY: "boundary",
    EXIT_PROMISED_TEST_MISSING: "promised_tests",
    EXIT_RUNAWAY: "runaway",
}


def _default_git(workspace: str, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", workspace, *args],
        capture_output=True, text=True, check=False)
    return proc.stdout.strip() if proc.returncode == 0 else ""


def _default_clock() -> str:
    return datetime.now(UTC).isoformat()


def _check_statuses(code: int) -> list[dict]:
    """Per-check pass/fail derived from the decisive exit code (first-fail-wins)."""
    failing = _EXIT_TO_CHECK.get(code)
    statuses = []
    seen_fail = False
    for name in _CHECK_ORDER:
        if code == EXIT_PASS:
            status = "passed"
        elif name == failing:
            status = "failed"
            seen_fail = True
        elif seen_fail:
            status = "not_evaluated"
        else:
            status = "passed"
        statuses.append({"id": name, "status": status})
    return statuses


def build_bundle(*, contract, code, report, head_sha, tool_versions,
                 timestamp, facts=None) -> dict:
    """Assemble the evidence bundle dict from already-gathered inputs (pure)."""
    facts = facts or {}
    contract = contract or {}
    return {
        "schema_version": SCHEMA_VERSION,
        "run_id": facts.get("run_id"),
        "repo": facts.get("repo"),
        "base_sha": contract.get("base_sha"),
        "head_sha": head_sha,
        "contract": {
            "allowed_files": list(contract.get("allowed_files", [])),
            "forbidden_files": list(contract.get("forbidden_files", [])),
            "criteria": list(contract.get("promised_tests", [])),
        },
        "gate2": {
            "exit_code": code,
            "passed": code == EXIT_PASS,
            "checks": _check_statuses(code),
            "report": report.splitlines(),
        },
        "targeted_tests": facts.get("targeted_tests"),
        "lint": facts.get("lint"),
        "timestamps": {"gated_at": timestamp},
        "tool_versions": tool_versions,
    }


def _git_exclude_file(workspace: Path) -> Path | None:
    """Resolve the git ``info/exclude`` file for ``workspace``. Honors a linked
    worktree (``.git`` is a gitfile whose ``info/exclude`` lives in the shared
    common dir — git reads it only there) and a plain repo (``.git`` is a
    directory). Returns None when ``workspace`` is not a git working tree —
    fail-safe: no working tree means no census to hide from."""
    dot_git = workspace / ".git"
    if dot_git.is_dir():
        return dot_git / "info" / "exclude"
    if dot_git.is_file():
        try:
            per_wt = Path(dot_git.read_text().strip().split(": ", 1)[1])
            commondir_rel = (per_wt / "commondir").read_text().strip()
            common = (per_wt / commondir_rel).resolve()
            return common / "info" / "exclude"
        except (OSError, IndexError):
            return None
    return None


def _exclude_from_census(workspace: Path, name: str) -> None:
    """Append ``name`` to the workspace git ``info/exclude`` so the boundary census
    (``git status --untracked-files=all`` honors info/exclude) never counts this
    run-machinery artifact as an out-of-scope edit. The exclusion rides the single
    write site, derived from the exact injected path — never a consumer-side
    denylist. Idempotent and fail-safe (stdlib-only)."""
    exclude = _git_exclude_file(workspace)
    if exclude is None:
        return
    try:
        existing = exclude.read_text().splitlines() if exclude.exists() else []
        if name in existing:
            return
        exclude.parent.mkdir(parents=True, exist_ok=True)
        with open(exclude, "a") as fh:
            fh.write(name + "\n")
    except OSError:
        return


def write_bundle(workspace, *, contract, code, report, facts=None,
                 clock=None, tool_versions=None, run_git=None) -> Path:
    """Build and write ``evidence.json`` into ``workspace`` (indent=2, sort_keys,
    ensure_ascii=False) and return its path. Volatile inputs are injectable for
    determinism: ``clock`` (()->iso str), ``tool_versions`` (dict), ``run_git``
    ((workspace, *args)->str, used for head_sha and the git version)."""
    git = run_git or _default_git
    now = clock or _default_clock
    head_sha = git(str(workspace), "rev-parse", "HEAD") or None
    versions = tool_versions if tool_versions is not None else {
        "git": git(str(workspace), "--version"),
        "python": sys.version.split()[0],
    }
    bundle = build_bundle(
        contract=contract, code=code, report=report, head_sha=head_sha,
        tool_versions=versions, timestamp=now(), facts=facts)
    out = Path(workspace) / EVIDENCE_FILENAME
    out.write_text(
        json.dumps(bundle, indent=2, sort_keys=True, ensure_ascii=False) + "\n")
    _exclude_from_census(Path(workspace), EVIDENCE_FILENAME)
    return out


def read_bundle(workspace) -> dict | None:
    """Read+parse evidence.json from workspace. Fail-safe: missing file or malformed
    JSON -> None (caller treats as 'no bundle', never a crash)."""
    path = Path(workspace) / EVIDENCE_FILENAME
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def append_merge_decision(workspace, decision: dict) -> Path | None:
    """Append decision under the 'merge_decision' key of an existing evidence.json and
    rewrite it through the SAME writer settings write_bundle uses (one bundle writer).
    Returns the path, or None if the bundle is absent/unreadable (fail-safe)."""
    path = Path(workspace) / EVIDENCE_FILENAME
    try:
        bundle = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    bundle["merge_decision"] = decision
    path.write_text(
        json.dumps(bundle, indent=2, sort_keys=True, ensure_ascii=False) + "\n")
    return path


def _is_docs_or_test(path: str) -> bool:
    """True when a repo-relative path is documentation or a test (deterministic
    suffix/prefix rules, never a heuristic scan)."""
    base = path.rsplit("/", 1)[-1]
    return (path.endswith(".md") or path.startswith(("docs/", "tests/"))
            or "/tests/" in path
            or base.startswith("test_") or base.endswith("_test.py"))


def _diff_facts(changed_files, diff_text) -> dict:
    """diff.delta_lines (added+removed) and diff.docs_test_only from the ship path's
    already-computed changed files + unified diff. diff_text None (git unavailable)
    -> delta_lines None + docs_test_only False (the honest operator_gate resolution,
    never a fabricated eligible default)."""
    files = list(changed_files or [])
    if diff_text is None:
        return {"delta_lines": None, "docs_test_only": False, "changed_files": files}
    added = sum(1 for ln in diff_text.splitlines()
                if ln.startswith("+") and not ln.startswith("+++"))
    removed = sum(1 for ln in diff_text.splitlines()
                  if ln.startswith("-") and not ln.startswith("---"))
    return {"delta_lines": added + removed,
            "docs_test_only": bool(files) and all(_is_docs_or_test(f) for f in files),
            "changed_files": files}


def append_ship_facts(workspace, *, review_notes=None, changed_files=None,
                      diff_text=None, battery=None, targeted_tests=None,
                      lint=None) -> Path | None:
    """Merge the ship-stage facts the merge-tier decision reads (loom.ship.merge_policy.decide:
    review.findings[].severity, diff.delta_lines, diff.docs_test_only, battery.regressed) into an
    existing evidence.json, through the SAME writer append_merge_decision uses. Facts are honestly-
    available ship-time state ONLY: review_notes are MEDIUM pr-body notes (a HIGH finding cannot reach
    ship by construction) -> review.findings each severity MEDIUM; diff facts from _diff_facts (no git
    call); battery/targeted_tests/lint from the caller's forward-wired typed carriers, None when absent
    -> the honest operator_gate. Returns the path, or None if the bundle is absent/unreadable (fail-safe)."""
    path = Path(workspace) / EVIDENCE_FILENAME
    try:
        bundle = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    bundle["review"] = {"findings": [
        {"severity": "MEDIUM", "note": n} for n in (review_notes or [])]}
    bundle["diff"] = _diff_facts(changed_files, diff_text)
    bundle["battery"] = battery
    bundle["targeted_tests"] = targeted_tests
    bundle["lint"] = lint
    path.write_text(
        json.dumps(bundle, indent=2, sort_keys=True, ensure_ascii=False) + "\n")
    return path


def append_battery_outcome(workspace, battery) -> Path | None:
    """Record this change's OWN ship-time battery outcome under the 'battery' key the merge tier reads
    (loom.ship.merge_policy._battery_non_regression: battery.regressed). ``battery`` is
    {"ran": True, "regressed": bool, "exit_code": int} when the battery ran this round, or None when it
    did not run (None -> null -> the reader's operator_gate). Rewrites through the SAME writer settings
    as append_merge_decision. Returns the path, or None if the bundle is absent/unreadable (fail-safe)."""
    path = Path(workspace) / EVIDENCE_FILENAME
    try:
        bundle = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    bundle["battery"] = battery
    path.write_text(
        json.dumps(bundle, indent=2, sort_keys=True, ensure_ascii=False) + "\n")
    return path
