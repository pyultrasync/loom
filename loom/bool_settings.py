"""boolean-setting-unrecognized-report: find true-or-false settings whose value
their own reader treats as neither on nor off.

PURE — takes the settings mapping explicitly, never reads os.environ.
Informs only, never refuses: the caller emits the report as one typed event.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, get_type_hints

from loom.config import Config

BOOL_SETTINGS_REPORT_RUN_ID = "loom-server-boot"
REPORT_CLEAN = "clean"
REPORT_UNRECOGNIZED = "unrecognized"


@dataclass(frozen=True)
class BoolReaderRule:
	"""How one reader turns a raw string into on/off.

	strip: the reader applies .strip() before .lower().
	on: tokens that read on; None = every non-off value reads on.
	off: tokens that read off.
	"""

	strip: bool
	on: frozenset[str] | None
	off: frozenset[str]

	def _norm(self, raw: str) -> str:
		return raw.strip().lower() if self.strip else raw.lower()

	def reads_on(self, raw: str) -> bool:
		v = self._norm(raw)
		return v in self.on if self.on is not None else v not in self.off

	def recognizes(self, raw: str) -> bool:
		v = self._norm(raw)
		return self.on is None or v in self.on or v in self.off


_STRICT_TRUE = BoolReaderRule(strip=False, on=frozenset({"true"}), off=frozenset({"false", ""}))  # config.py `_env(X, d).lower() == "true"`
_STRICT_NOT_FALSE = BoolReaderRule(strip=False, on=None, off=frozenset({"false"}))  # config.py COOKIE_SECURE `.lower() != "false"`
_FALSEY = frozenset({"0", "false", "no", "off", ""})  # liveness._self_deploy_enabled falsey set
_LENIENT_TRUTHY = BoolReaderRule(strip=True, on=frozenset({"1", "true", "yes", "on"}), off=_FALSEY)  # integration_run._integration_probes_enabled, fleet_drain._drain_restart_enabled
_LENIENT_NOT_FALSEY = BoolReaderRule(strip=True, on=None, off=_FALSEY)  # liveness._self_deploy_enabled

_LENIENT_NOT_OFF_WORD = BoolReaderRule(strip=True, on=None, off=_FALSEY - {""})  # config.py DAG_ACCEPTANCE_LIGHTS: unset/blank = on

_CONFIG_RULE_OVERRIDES: dict[str, BoolReaderRule] = {
	"COOKIE_SECURE": _STRICT_NOT_FALSE,
	"DAG_ACCEPTANCE_LIGHTS": _LENIENT_NOT_OFF_WORD,
	"ESCALATION_ANSWER": _LENIENT_NOT_OFF_WORD,
	"OWNER_RESUME_BLOCKED": _LENIENT_NOT_OFF_WORD,
	"PROBE_COMPLETION_ANNOUNCE_ONCE": _LENIENT_NOT_OFF_WORD,
	"SHIP_EVIDENCE_POPULATE": _LENIENT_NOT_OFF_WORD,
	"BATTERY_BINDING_DROP_PHANTOM_NAME": _LENIENT_NOT_OFF_WORD,
	"SHIP_RED_CHECK_LOG_TAIL": _LENIENT_NOT_OFF_WORD,
	"SHIP_CI_WAIT_PUSHED_HEAD": _LENIENT_NOT_OFF_WORD,
	"SHIP_RETRY_REUSE_PR": _LENIENT_NOT_OFF_WORD,
	"PLAN_CHECK_RECORDED_COMMANDS": _LENIENT_NOT_OFF_WORD,
	"BATTERY_AUTHOR_REPORT_COMMAND_EVIDENCE": _LENIENT_NOT_OFF_WORD,
	"BATTERY_DECLARED_COMMANDS_GATE": _LENIENT_NOT_OFF_WORD,
	"BATTERY_DECLARED_COMMAND_RUNNER": _LENIENT_NOT_OFF_WORD,
	"SHIP_ADOPT_OPEN_PR": _LENIENT_NOT_OFF_WORD,
	"REQUEUE_SIGNATURE_DECLINE": _LENIENT_NOT_OFF_WORD,
	"SHIP_PREPUSH_BATTERY_COMMANDS": _LENIENT_NOT_OFF_WORD,
	"TERMINAL_STATUS_FROM_OUTCOME": _LENIENT_NOT_OFF_WORD,
	"SHIP_ZERO_CHECKS_GRACE": _LENIENT_NOT_OFF_WORD,
	"BOARD_COMMENTS_ON_PAGES": _LENIENT_NOT_OFF_WORD,
	"CLI_ERROR_REPLY_CLASSIFICATION": _LENIENT_NOT_OFF_WORD,
	"REPAIR_OUTPUT_FIT": _LENIENT_NOT_OFF_WORD,
	"PREPUSH_EXHAUSTION_OUTPUT_FIT": _LENIENT_NOT_OFF_WORD,
	"REFUSE_UNCHANGED_RELAUNCH": _LENIENT_NOT_OFF_WORD,
	"PROGRAM_SKIP_FINISHED_GREEN": _LENIENT_NOT_OFF_WORD,
	"COMPLETION_BATTERY_ON_IDLE": _LENIENT_NOT_OFF_WORD,
	"PROGRAM_BATTERY_RED_HOLD": _LENIENT_NOT_OFF_WORD,
	"PROGRAM_HOLD_DEAD_FAILED": _LENIENT_NOT_OFF_WORD,
	"COMPLETION_ATTEMPT_BLOCKS_RESTART": _LENIENT_NOT_OFF_WORD,
	"COMPLETION_ATTEMPT_REDISPATCH_STALE": _LENIENT_NOT_OFF_WORD,
	"RED_HOLD_MAIN_MOVED_NOTICE": _LENIENT_NOT_OFF_WORD,
	"RED_HOLD_RECHECK_ON_MAIN_MOVE": _LENIENT_NOT_OFF_WORD,
	"GREEN_RECHECK_CLEARS_UNDER_FINISHED_SKIP": _LENIENT_NOT_OFF_WORD,
	"PROGRAM_IDENTIFIER_UNIQUE": _LENIENT_NOT_OFF_WORD,
	"PROGRAM_SAVE_RETRY_ADOPT": _LENIENT_NOT_OFF_WORD,
	"PROGRAM_ADVANCE_NONBLOCKING": _LENIENT_NOT_OFF_WORD,
	"CHECK_COMMANDS_WITHHELD_ENV": _LENIENT_NOT_OFF_WORD,
	"BATTERY_DECLARED_COMMAND_WITHHELD_ENV": _LENIENT_NOT_OFF_WORD,
	"PLANNING_CHECKOUT_VIEW": _LENIENT_NOT_OFF_WORD,
	"PLANNING_CHECKOUT_FF_GUARD": _LENIENT_NOT_OFF_WORD,
	"PROGRAM_DURABLE_HALT": _LENIENT_NOT_OFF_WORD,
	"HALTED_PROGRAM_NAME_PREPLAN_REFUSAL": _LENIENT_NOT_OFF_WORD,
	"PLAN_PLANE_REACHABILITY_PREFLIGHT": _LENIENT_NOT_OFF_WORD,
	"LOCAL_BOARD_PROGRAM_NODES_HOLD": _LENIENT_NOT_OFF_WORD,
	"RECONCILER_PAUSED_REFS_REPORT": _LENIENT_NOT_OFF_WORD,
	"BOOT_SWITCH_REPORT": _LENIENT_NOT_OFF_WORD,
	"RECONCILER_QUIET_RUN_EVENT": _LENIENT_NOT_OFF_WORD,
	"DEPLOY_VERIFY_ROLLBACK": _LENIENT_NOT_OFF_WORD,
	"NAMED_DELIVERABLE_GUARD": _LENIENT_NOT_OFF_WORD,
	"REPAIR_HEAD_GUARD": _LENIENT_NOT_OFF_WORD,
	"FROZEN_FILES_GUARD": _LENIENT_NOT_OFF_WORD,
	"UNCHANGED_WORKSPACE_DECISION": _LENIENT_NOT_OFF_WORD,
	"PROGRAM_SINGLE_OWNER": _LENIENT_NOT_OFF_WORD,
	"REQUIRE_BRIEF_CHECKOUT": _LENIENT_NOT_OFF_WORD,
	"PLANNER_REPO_CONSTRAINTS": _LENIENT_NOT_OFF_WORD,
	"RUN_CONTRACT_REPO_CONSTRAINTS": _LENIENT_NOT_OFF_WORD,
	"PLANNING_CHECKPOINT_RESUME": _LENIENT_NOT_OFF_WORD,
	"PLANNING_DETERMINISTIC_FINAL_REPAIR": _LENIENT_NOT_OFF_WORD,
	"PLANNING_CHECKOUT_LOCK_RESYNC": _LENIENT_NOT_OFF_WORD,
	"BUILD_GATE_SELECTOR_COLLECT": _LENIENT_NOT_OFF_WORD,
	"RUN_CONTRACT_SEED_FROM_CENSUS": _LENIENT_NOT_OFF_WORD,
	"PROBE_BRIEF_READ_FAILURE_EVENTS": _LENIENT_NOT_OFF_WORD,
	"WIRING_LIBRARY_TEST_CREDIT": _LENIENT_NOT_OFF_WORD,
	"BATTERY_LIBRARY_TEST_BINDING": _LENIENT_NOT_OFF_WORD,
	"LIBRARY_SWITCH_PAIR_REFUSAL": _LENIENT_NOT_OFF_WORD,
	"LIBRARY_RED_OUTCOME_CLASS": _LENIENT_NOT_OFF_WORD,
}


def _config_bool_rules() -> dict[str, BoolReaderRule]:
	"""Reflect every bool Config knob (env name = field name upper-cased)."""
	hints = get_type_hints(Config)
	rules: dict[str, BoolReaderRule] = {}
	for f in dataclasses.fields(Config):
		if hints[f.name] is bool:
			key = f.name.upper()
			rules[key] = _CONFIG_RULE_OVERRIDES.get(key, _STRICT_TRUE)
	return rules


BOOL_READER_RULES: dict[str, BoolReaderRule] = {
	**_config_bool_rules(),
	"LOOM_SELF_DEPLOY": _LENIENT_NOT_FALSEY,
	"LOOM_INTEGRATION_PROBES": _LENIENT_TRUTHY,
	"DRAIN_RESTART_EXECUTOR": _LENIENT_TRUTHY,
}


@dataclass(frozen=True)
class UnrecognizedBoolSetting:
	setting: str
	value: str
	reads_as: bool


def unrecognized_bool_settings(settings: Mapping[str, str],
							   rules: Mapping[str, BoolReaderRule] | None = None
							   ) -> list[UnrecognizedBoolSetting]:
	"""Every set bool setting whose value its reader does not recognize,
	ordered by setting name."""
	rules = BOOL_READER_RULES if rules is None else rules
	out: list[UnrecognizedBoolSetting] = []
	for name in sorted(rules):
		if name not in settings:
			continue  # unset = the reader's default; recognized
		raw = settings[name]
		rule = rules[name]
		if not rule.recognizes(raw):
			out.append(UnrecognizedBoolSetting(name, raw, rule.reads_on(raw)))
	return out


def report_detail(entries: list[UnrecognizedBoolSetting]) -> dict[str, Any]:
	return {
		"outcome": REPORT_UNRECOGNIZED if entries else REPORT_CLEAN,
		"count": len(entries),
		"entries": [{"setting": e.setting, "value": e.value, "reads_as": e.reads_as}
					for e in entries],
	}


SWITCH_REPLACED_UNREADABLE = "unreadable"
SWITCH_REPLACED_MALFORMED = "malformed"


def switch_states(settings: Mapping[str, str],
				  unset_defaults: Mapping[str, bool]) -> dict[str, bool]:
	"""Every bool setting reduced to on/off: a set name by its rule, an unset
	name by the caller-supplied real unset default."""
	return {name: (rule.reads_on(settings[name]) if name in settings
				   else unset_defaults[name])
			for name, rule in BOOL_READER_RULES.items()}


def valid_switch_record(obj: Any) -> bool:
	"""True iff obj is a dict whose every value is a real bool (0/1 are not)."""
	return isinstance(obj, dict) and all(type(v) is bool for v in obj.values())


def changed_switches(previous: Mapping[str, bool],
					 current: Mapping[str, bool]) -> list[str]:
	"""Sorted names whose state differs; a name new since previous counts only
	if it now reads on; a name only in previous is ignored."""
	return sorted(name for name, now in current.items()
				  if (previous[name] != now if name in previous else now))


def states_changed_detail(changed: list[str]) -> dict[str, Any]:
	return {"changed": sorted(changed)}


def record_replaced_detail(reason: str) -> dict[str, Any]:
	if reason not in (SWITCH_REPLACED_UNREADABLE, SWITCH_REPLACED_MALFORMED):
		raise ValueError(f"unknown record-replaced reason: {reason!r}")
	return {"reason": reason}
