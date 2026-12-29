"""plan-check-recorded-battery-commands (DARK, PLAN_CHECK_RECORDED_COMMANDS).

The recorded battery's commands (battery_declared_commands_recorded rows in the events
ledger) are read by code, bound VERBATIM into the planner input as a typed block, and the
deterministic plan check refuses a plan whose typed acceptance lacks one verbatim. Exact
substring membership only; no normalisation. Every skip carries a typed reason.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from loom.config import config
from loom.core.events import (
	event_battery_declared_commands_recorded,
	event_plan_recorded_commands_bound,
	event_plan_recorded_commands_skipped,
)
from loom.plan.contracts import ProgramBrief, ProgramPlan, ReviewFinding


class RecordedCommandsRead(BaseModel):
	"""Typed result of reading the recorded battery: use_case_id -> commands, or a reason."""

	model_config = ConfigDict(extra="forbid")

	commands: dict[str, list[str]] = Field(default_factory=dict)
	skip_reason: str | None = None


class BindingRecordedCommands(BaseModel):
	"""The typed planner-input carrier: recorded commands per use case, labelled binding."""

	model_config = ConfigDict(extra="forbid")

	binding: Literal[True] = True
	use_cases: dict[str, list[str]]


def read_recorded_commands(program_id: str, ledger_path: Path) -> RecordedCommandsRead:
	"""Latest battery_declared_commands_recorded row per use case for run_id == program_id."""
	if not ledger_path.exists():
		return RecordedCommandsRead(skip_reason="recorded_battery_ledger_absent")
	try:
		rows = [json.loads(line) for line in ledger_path.read_text(encoding="utf-8").splitlines()
				if line.strip()]
	except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
		return RecordedCommandsRead(
			skip_reason=f"recorded_battery_ledger_unreadable: {type(exc).__name__}")
	commands: dict[str, list[str]] = {}
	for row in rows:
		if not isinstance(row, dict):
			continue
		if row.get("kind") != event_battery_declared_commands_recorded:
			continue
		if row.get("run_id") != program_id:
			continue
		detail = row.get("detail")
		uc = detail.get("use_case_id") if isinstance(detail, dict) else None
		cmds = detail.get("declared_commands") if isinstance(detail, dict) else None
		if not (isinstance(uc, str) and isinstance(cmds, list)
				and all(isinstance(c, str) for c in cmds)):
			return RecordedCommandsRead(skip_reason="recorded_battery_row_malformed")
		commands[uc] = list(cmds)
	if not commands:
		return RecordedCommandsRead(skip_reason="no_recorded_commands_for_program")
	return RecordedCommandsRead(commands=commands)


def default_recorded_commands(brief: ProgramBrief) -> RecordedCommandsRead:
	"""Production reader seam: the brief's program id against loom's standard events ledger
	(the same path battery_author._default_emit appends the recorded rows to)."""
	program_id = str(brief.config_answers.get("program") or "").strip()
	if not program_id:
		return RecordedCommandsRead(skip_reason="brief_has_no_program")
	return read_recorded_commands(
		program_id, Path(config().graph_checkpoint_path).parent / "events.jsonl")


def bind_recorded_commands(
	brief: ProgramBrief,
	reader: Callable[[ProgramBrief], RecordedCommandsRead],
	ledger: Callable[[dict[str, Any]], None],
) -> dict[str, list[str]]:
	"""Bound recorded commands for the brief's use cases; one typed skipped event per miss."""
	uc_ids = [uc.id for uc in brief.use_cases]
	if not uc_ids:
		ledger({"kind": event_plan_recorded_commands_skipped,
				"reason": "brief_has_no_use_cases", "use_case_ids": []})
		return {}
	read = reader(brief)
	if read.skip_reason is not None:
		ledger({"kind": event_plan_recorded_commands_skipped,
				"reason": read.skip_reason, "use_case_ids": uc_ids})
		return {}
	bound = {u: list(read.commands[u]) for u in uc_ids if u in read.commands}
	for u in uc_ids:
		if u not in read.commands:
			ledger({"kind": event_plan_recorded_commands_skipped,
					"reason": "no_recorded_commands_for_use_case", "use_case_ids": [u]})
	if bound:
		ledger({"kind": event_plan_recorded_commands_bound, "use_case_ids": sorted(bound)})
	return bound


def binding_block(bound: dict[str, list[str]]) -> str:
	"""Planner-payload block carrying the typed BindingRecordedCommands JSON ('' when empty)."""
	if not bound:
		return ""
	return (
		"\n\nRECORDED BATTERY COMMANDS (BINDING acceptance input, verbatim from the recorded "
		"battery): every command below MUST appear verbatim in at least one issue's acceptance "
		"criterion; the deterministic plan check refuses the plan otherwise.\n"
		+ BindingRecordedCommands(use_cases=bound).model_dump_json() + "\n"
	)


def recorded_commands_findings(
	plan: ProgramPlan, recorded: dict[str, list[str]],
) -> list[ReviewFinding]:
	"""One HIGH finding per recorded command found verbatim (substring) in no
	issues[].acceptance criterion. Vacuous when ``recorded`` is empty."""
	criteria = [c for iss in plan.issues for c in iss.acceptance]
	findings: list[ReviewFinding] = []
	for uc_id, cmds in recorded.items():
		for cmd in cmds:
			if not any(cmd in c for c in criteria):
				findings.append(ReviewFinding(
					text=(f"use case '{uc_id}' recorded battery command {cmd!r} appears "
						"verbatim in no issue acceptance criterion"),
					severity="HIGH",
				))
	return findings
