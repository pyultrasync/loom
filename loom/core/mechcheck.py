"""Layer 1 — the mechanical scope check merged into the wave drift review.

docs/SECOND-GATE-SPEC.md §1: a cheap, non-model check run alongside the model
reviewer so a compromised or sloppy implementer cannot pass on narrative alone.
It compares the diff's changed-file set (``git diff --name-only --no-renames
<base_sha>`` unioned with untracked files from ``status --porcelain -uall`` — the
F-B28-1 lesson: diff never lists untracked) against the plan's EXACT
allowed/forbidden sets (no heuristics — determinism doctrine) and verifies every
promised test path exists and is non-empty. Its verdict is merged into the drift
report; any VIOLATION forces the drift severity to ``major`` regardless of the
model reviewer's opinion (§0 invariant — a reviewer can be persuaded, a diff
cannot).

This module IS reachable from ``loom.core`` by design: it is the cheap in-review
half. Zero-shared-code independence and fail-closed ship-boundary enforcement
belong to Layer 2 (``loom.gate2``, sibling plan b22-layer2-gate2).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from html import escape
from pathlib import Path
from typing import Any

#: Verdict floor a mechanical violation forces on the drift review — the top of
#: graph.py's _REVIEW_SEVERITY ladder. A VIOLATION cannot be rationalized below
#: this by any model tier (SECOND-GATE-SPEC §0/§1).
FORCED_SEVERITY = "major"


@dataclass
class MechReport:
	"""Typed outcome of the Layer 1 mechanical check for ONE plan."""

	forbidden_hits: list[str] = field(default_factory=list)   # changed ∧ forbidden
	out_of_scope: list[str] = field(default_factory=list)     # changed ∧ neither
	missing_tests: list[str] = field(default_factory=list)    # promised but absent/empty
	changed: list[str] = field(default_factory=list)          # full changed set (sorted)

	@property
	def has_violation(self) -> bool:
		"""A boundary breach (forbidden-file edit) OR an omitted promised test —
		the two conditions the §0 invariant forbids from shipping. An out-of-scope
		file is a WARN only (blocks solely at Layer 2's threshold), so it does NOT
		force major here."""
		return bool(self.forbidden_hits) or bool(self.missing_tests)


def gather_changed(ws_path: str, base_sha: str, run_git: Callable[..., Any]) -> set[str]:
	"""Changed-file set = ``git diff --name-only --no-renames <base_sha>`` (rename
	normalization so a forbidden path cannot hide behind an ``R100``) UNIONED with
	untracked files from ``git status --porcelain --untracked-files=all`` (the
	F-B28-1 lesson). Paths are repo-relative exactly as git prints them — no
	normalization beyond stripping the porcelain status code."""
	diff = run_git(
		["-C", ws_path, "diff", "--name-only", "--no-renames", base_sha]).stdout
	changed = {line for line in diff.splitlines() if line.strip()}
	status = run_git(
		["-C", ws_path, "status", "--porcelain", "--untracked-files=all"]).stdout
	for line in status.splitlines():
		if line.startswith("?? "):
			changed.add(line[3:].strip())
	return changed


def check(ws_path: str, base_sha: str, allowed_files: list[str],
		  forbidden_files: list[str], promised_tests: list[str],
		  run_git: Callable[..., Any]) -> MechReport:
	"""Run the mechanical check. EXACT set membership only (never a pattern): a
	changed path in ``forbidden_files`` is a VIOLATION; in neither allowed nor
	forbidden is OUT_OF_SCOPE (warn); in ``allowed_files`` is ok. Each promised
	test path must resolve to a non-empty file under the workspace."""
	allowed = set(allowed_files)
	forbidden = set(forbidden_files)
	changed = gather_changed(ws_path, base_sha, run_git)
	forbidden_hits = sorted(p for p in changed if p in forbidden)
	out_of_scope = sorted(
		p for p in changed if p not in allowed and p not in forbidden)
	missing: list[str] = []
	for rel in promised_tests:
		# "path::test" is judged by its file part; the test name itself is not checked.
		path = Path(ws_path) / rel.split("::", 1)[0]
		try:
			present = path.is_file() and path.stat().st_size > 0
		except OSError:
			present = False
		if not present:
			missing.append(rel)
	return MechReport(forbidden_hits=forbidden_hits, out_of_scope=out_of_scope,
					  missing_tests=sorted(missing), changed=sorted(changed))


def forced_severity(report: MechReport, model_severity: str) -> str:
	"""The merge-point invariant: a mechcheck VIOLATION forces the drift severity
	to ``major`` regardless of the model reviewer's verdict; otherwise the model's
	severity stands. ``major`` is the top of the ladder, so this is always a floor,
	never a downgrade (a model ``major`` stays ``major``)."""
	if report.has_violation:
		return FORCED_SEVERITY
	return model_severity


def render(report: MechReport) -> str:
	"""HTML fragment appended to the drift report so the gate and the dashboard
	both see the mechanical verdict (SECOND-GATE-SPEC §1). Escaped; a clean report
	renders a single confirming line."""
	if not (report.forbidden_hits or report.out_of_scope or report.missing_tests):
		return "<p><b>mechanical check:</b> clean</p>"
	parts = ["<p><b>mechanical check:</b></p>"]
	if report.forbidden_hits:
		parts.append(
			"<p>VIOLATION — forbidden files edited: "
			f"{escape(', '.join(report.forbidden_hits))}</p>")
	if report.missing_tests:
		parts.append(
			"<p>VIOLATION — promised tests missing/empty: "
			f"{escape(', '.join(report.missing_tests))}</p>")
	if report.out_of_scope:
		parts.append(
			"<p>OUT_OF_SCOPE (warn): "
			f"{escape(', '.join(report.out_of_scope))}</p>")
	return "".join(parts)
