"""repair-head-boundary-guard (DARK, REPAIR_HEAD_GUARD).

A repair step (prepush repair or ship red-check repair) that hands on a head different
from the prior head is re-checked before it can be pushed: the new head must descend
from the prior head (``git merge-base --is-ancestor``), and its base..worktree diff is
re-classified by ``mechcheck.check`` (exact set membership, the same boundary gate2
enforces). Precedence: ancestry, then an unreadable boundary, then forbidden, then
out-of-scope. Reason tokens are exact-equality constants, never substring-matched.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from loom.core import mechcheck
from loom.workspace.git import GitError

REFUSED_FORBIDDEN = "repair_head_forbidden_file"
REFUSED_OUT_OF_SCOPE = "repair_head_out_of_scope_file"
REFUSED_NOT_DESCENDANT = "repair_head_not_descendant"
REFUSED_ANCESTRY_UNVERIFIABLE = "repair_head_ancestry_unverifiable"
REFUSED_BOUNDARY_UNREADABLE = "repair_head_boundary_unreadable"


@dataclass(frozen=True)
class RepairHeadRefusal:
    """One typed refusal of a handed-on repair head."""

    reason: str
    prior_sha: str
    new_sha: str
    paths: tuple[str, ...]
    detail: str


def _refusal(reason: str, *, prior_sha: str, new_sha: str,
             paths: tuple[str, ...] = (), note: str = "") -> RepairHeadRefusal:
    tail = ", ".join(paths) if paths else note
    detail = " ".join(f"repair head {new_sha} refused ({reason}): {tail}".split())
    return RepairHeadRefusal(reason=reason, prior_sha=prior_sha, new_sha=new_sha,
                             paths=paths, detail=detail)


def check_repair_head(ws_path: str, *, base_sha: str, prior_sha: str, new_sha: str,
                      allowed_files: list[str], forbidden_files: list[str],
                      run_git: Callable[..., Any]) -> RepairHeadRefusal | None:
    """Return a RepairHeadRefusal when the handed-on head breaks ancestry or the
    boundary, else None (accept). Ancestry is decided first, solely by the
    ``merge-base --is-ancestor`` exit code: rc 1 is not-descendant, any other git
    failure is ancestry-unverifiable (fails loud, never passes)."""
    try:
        run_git(["-C", ws_path, "merge-base", "--is-ancestor", prior_sha, new_sha])
    except GitError as exc:
        if exc.returncode == 1:
            return _refusal(REFUSED_NOT_DESCENDANT, prior_sha=prior_sha, new_sha=new_sha,
                            note=f"does not descend from prior head {prior_sha}")
        return _refusal(REFUSED_ANCESTRY_UNVERIFIABLE, prior_sha=prior_sha,
                        new_sha=new_sha, note=str(exc))
    if not base_sha:
        return _refusal(REFUSED_BOUNDARY_UNREADABLE, prior_sha=prior_sha, new_sha=new_sha,
                        note="no base sha recorded for the boundary diff")
    try:
        report = mechcheck.check(ws_path, base_sha, allowed_files, forbidden_files, [],
                                 run_git)
    except GitError as exc:
        return _refusal(REFUSED_BOUNDARY_UNREADABLE, prior_sha=prior_sha, new_sha=new_sha,
                        note=str(exc))
    if report.forbidden_hits:
        return _refusal(REFUSED_FORBIDDEN, prior_sha=prior_sha, new_sha=new_sha,
                        paths=tuple(report.forbidden_hits))
    if report.out_of_scope:
        return _refusal(REFUSED_OUT_OF_SCOPE, prior_sha=prior_sha, new_sha=new_sha,
                        paths=tuple(report.out_of_scope))
    return None
