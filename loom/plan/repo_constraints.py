"""planner-standing-repo-constraints (DARK, PLANNER_REPO_CONSTRAINTS).

The owner hand-edits <state dir>/repo_constraints.json: a JSON object keyed by the registered
repo id (the brief's config_answers['repo'], exact string equality) whose value is a list of
constraint strings. run_planning appends the brief repo's list to the planner prompt as a
BINDING guidance block. No list on record is silent; every unusable read carries a typed reason.
"""

from __future__ import annotations

import json
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from loom.config import config
from loom.plan.contracts import ProgramBrief

REPO_CONSTRAINTS_FILE = "repo_constraints.json"


class RepoConstraintsRead(BaseModel):
	"""Typed read: the repo's constraints, or a skip_reason. Empty constraints with no
	skip_reason == no list on record (silent)."""

	model_config = ConfigDict(extra="forbid")

	repo: str = ""
	constraints: list[str] = Field(default_factory=list)
	skip_reason: str | None = None


def read_repo_constraints(repo: str, path: Path) -> RepoConstraintsRead:
	"""The list recorded for `repo` in the JSON object at `path`."""
	if not path.exists():
		return RepoConstraintsRead(repo=repo)
	try:
		raw = json.loads(path.read_text(encoding="utf-8"))
	except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
		return RepoConstraintsRead(
			repo=repo, skip_reason=f"repo_constraints_file_unreadable: {type(exc).__name__}")
	if not isinstance(raw, dict):
		return RepoConstraintsRead(repo=repo, skip_reason="repo_constraints_file_not_object")
	if repo not in raw:
		return RepoConstraintsRead(repo=repo)
	entry = raw[repo]
	if not (isinstance(entry, list)
			and all(isinstance(c, str) and c.strip() for c in entry)):
		return RepoConstraintsRead(repo=repo, skip_reason="repo_constraints_entry_malformed")
	return RepoConstraintsRead(repo=repo, constraints=list(entry))


def default_repo_constraints(brief: ProgramBrief) -> RepoConstraintsRead:
	"""Production reader seam: the brief's registered repo id against loom's state dir
	(the same dir the events ledger lives in)."""
	repo = brief.config_answers.get("repo")
	if not isinstance(repo, str) or not repo.strip():
		return RepoConstraintsRead(skip_reason="brief_has_no_repo")
	return read_repo_constraints(
		repo.strip(), Path(config().graph_checkpoint_path).parent / REPO_CONSTRAINTS_FILE)


def constraints_block(repo: str, constraints: list[str], *,
		subject: str = "every issue in the ProgramPlan") -> str:
	"""Planner-payload block carrying the repo's standing constraints ('' when empty)."""
	if not constraints:
		return ""
	return (
		f"\n\nSTANDING REPOSITORY CONSTRAINTS (BINDING guidance, owner-maintained for {repo}): "
		f"{subject} MUST honor each constraint below.\n"
		+ "".join(f"- {c}\n" for c in constraints)
	)
