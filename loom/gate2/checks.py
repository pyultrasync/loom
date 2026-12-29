"""Layer 2 checks — independently reimplemented, stdlib-only (SECOND-GATE-SPEC §2).

The contract JSON on disk (written by the orchestrator's ship stage — sibling plan
loom-gate2-wave-ship-wiring) is an object with:

    {
      "slug":            "<plan slug>",      # optional, report-only
      "base_sha":        "<git sha>",        # REQUIRED — the diff base
      "allowed_files":   ["path", ...],      # REQUIRED — repo-relative
      "forbidden_files": ["path", ...],      # REQUIRED — repo-relative
      "promised_tests":  ["tests/...", ...]  # optional (default [])
    }

Paths are repo-relative exactly as git prints them. base_sha is the same base the
runner records in state.base_shas (see loom.core.mechcheck usage). Any missing or
mistyped REQUIRED key, an unreadable file, or non-JSON is a fail-closed condition
(EXIT_BOUNDARY): a gate that cannot see its contract blocks.

This module deliberately does NOT import loom.core.mechcheck — the diff/untracked
and promised-test logic is re-derived here so one bug cannot disable both layers.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from loom.gate2 import (
    EXIT_BOUNDARY,
    EXIT_PASS,
    EXIT_PROMISED_TEST_MISSING,
    EXIT_RUNAWAY,
    evidence,
)

#: Runaway ceiling / warn-band defaults (SECOND-GATE-SPEC §2). Overridable via
#: os.environ — GATE2_CEILING_LINES blocks (EXIT_RUNAWAY); GATE2_WARN_LINES only
#: logs (size is not drift). Read directly: loom.gate2 never imports loom.config.
DEFAULT_WARN_LINES = 2000
DEFAULT_CEILING_LINES = 10000


class Gate2Error(Exception):
    """A fail-closed condition (unreadable/invalid contract, git failure,
    unparseable diff). The caller maps every Gate2Error to EXIT_BOUNDARY."""


def _git(workspace: str, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", workspace, *args],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise Gate2Error(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout


def _load_contract(contract_path: str) -> dict:
    try:
        raw = Path(contract_path).read_text()
    except OSError as e:
        raise Gate2Error(f"contract unreadable: {e}") from e
    try:
        data = json.loads(raw)
    except ValueError as e:
        raise Gate2Error(f"contract is not valid JSON: {e}") from e
    if not isinstance(data, dict):
        raise Gate2Error("contract JSON must be an object")
    if not isinstance(data.get("base_sha"), str) or not data.get("base_sha"):
        raise Gate2Error("contract 'base_sha' must be a non-empty string")
    for key in ("allowed_files", "forbidden_files"):
        val = data.get(key)
        if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
            raise Gate2Error(f"contract '{key}' must be a list of strings")
    promised = data.get("promised_tests", [])
    if not isinstance(promised, list) or not all(isinstance(x, str) for x in promised):
        raise Gate2Error("contract 'promised_tests' must be a list of strings")
    return data


def _changed_set(workspace: str, base_sha: str) -> set[str]:
    """git diff --name-only --no-renames <base> UNIONED with porcelain untracked
    files (the F-B28-1 lesson: diff never lists untracked). Reimplemented here —
    NOT imported from loom.core.mechcheck — by design."""
    diff = _git(workspace, "diff", "--name-only", "--no-renames", base_sha)
    changed = {ln for ln in diff.splitlines() if ln.strip()}
    status = _git(workspace, "status", "--porcelain", "--untracked-files=all")
    for ln in status.splitlines():
        if ln.startswith("?? "):
            changed.add(ln[3:].strip())
    return changed


def _numstat_total(workspace: str, base_sha: str) -> int:
    """Sum of added+deleted counts from ``git diff --numstat <base>``. Binary files
    (numstat prints ``-`` for both columns) contribute nothing; a malformed line
    or a non-digit count fails closed."""
    out = _git(workspace, "diff", "--numstat", base_sha)
    total = 0
    for ln in out.splitlines():
        if not ln.strip():
            continue
        parts = ln.split("\t")
        if len(parts) < 3:
            raise Gate2Error(f"unparseable numstat line: {ln!r}")
        for token in (parts[0], parts[1]):
            if token == "-":
                continue
            if not token.isdigit():
                raise Gate2Error(f"unparseable numstat count: {token!r}")
            total += int(token)
    return total


def _env_int(environ, name: str, default: int) -> int:
    raw = environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError as e:
        raise Gate2Error(f"{name} must be an integer, got {raw!r}") from e


def _evaluate(workspace: str, contract: dict, environ) -> tuple[int, str]:
    """Run the three checks in fixed precedence; return the first failing result
    (or EXIT_PASS). Any Gate2Error propagates to run() -> EXIT_BOUNDARY."""
    base_sha = contract["base_sha"]
    allowed = set(contract["allowed_files"])
    forbidden = set(contract["forbidden_files"])
    promised = contract.get("promised_tests", [])

    # 1. Boundary: every changed/untracked path must be in allowed_files.
    #    Forbidden AND out-of-scope both block at the ship boundary (§0).
    changed = _changed_set(workspace, base_sha)
    forbidden_hits = sorted(p for p in changed if p in forbidden)
    out_of_scope = sorted(
        p for p in changed if p not in allowed and p not in forbidden)
    if forbidden_hits or out_of_scope:
        lines = ["gate2: BOUNDARY violation"]
        if forbidden_hits:
            lines.append(f"  forbidden files edited: {', '.join(forbidden_hits)}")
        if out_of_scope:
            lines.append(f"  out-of-scope files edited: {', '.join(out_of_scope)}")
        return (EXIT_BOUNDARY, "\n".join(lines))

    # 2. Promised tests present and non-empty.
    missing = []
    for rel in promised:
        # "path::test" is judged by its file part; the test name itself is not checked.
        path = Path(workspace) / rel.split("::", 1)[0]
        try:
            present = path.is_file() and path.stat().st_size > 0
        except OSError:
            present = False
        if not present:
            missing.append(rel)
    if missing:
        return (EXIT_PROMISED_TEST_MISSING,
                "gate2: PROMISED_TEST missing/empty: " + ", ".join(sorted(missing)))

    # 3. Runaway ceiling (warn band logged, non-blocking — size is not drift).
    warn = _env_int(environ, "GATE2_WARN_LINES", DEFAULT_WARN_LINES)
    ceiling = _env_int(environ, "GATE2_CEILING_LINES", DEFAULT_CEILING_LINES)
    total = _numstat_total(workspace, base_sha)
    if total > ceiling:
        return (EXIT_RUNAWAY,
                f"gate2: RUNAWAY — {total} changed lines > GATE2_CEILING_LINES {ceiling}")
    note = ""
    if total > warn:
        note = f" (warn: {total} lines > GATE2_WARN_LINES {warn}, non-blocking)"
    return (EXIT_PASS, f"gate2: pass — {total} changed lines{note}")


def run(workspace: str, contract_path: str, environ, *, facts=None,
        clock=None, tool_versions=None, run_git=None,
        emit_evidence: bool = True) -> tuple[int, str]:
    """Return ``(exit_code, report)``. Checks run in a fixed precedence — boundary
    (EXIT_BOUNDARY) then promised tests (EXIT_PROMISED_TEST_MISSING) then runaway
    (EXIT_RUNAWAY); the first failing check wins. Every Gate2Error -> EXIT_BOUNDARY,
    never a pass — fail closed.

    As a SIDE ARTIFACT of gating (never a new gate), every invocation also writes a
    machine-readable evidence bundle into ``workspace`` via loom.gate2.evidence. The
    write is best-effort: any failure is swallowed and can NEVER flip the verdict
    (the (code, report) is computed first and returned unchanged). ``facts`` carries
    adjacent-stage outcomes (run_id, repo, targeted_tests, lint) not in scope at
    this choke point; absent -> recorded null. ``clock`` / ``tool_versions`` /
    ``run_git`` are injectable for determinism."""
    contract = None
    try:
        contract = _load_contract(contract_path)
        code, report = _evaluate(workspace, contract, environ)
    except Gate2Error as e:
        code, report = (EXIT_BOUNDARY, f"gate2: FAIL-CLOSED — {e}")
    if emit_evidence:
        try:
            evidence.write_bundle(
                workspace, contract=contract, code=code, report=report,
                facts=facts, clock=clock, tool_versions=tool_versions,
                run_git=run_git)
        except Exception:  # noqa: BLE001, S110 — artifact write; never flips a verdict
            pass
    return (code, report)
