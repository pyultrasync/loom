"""Dark-switch fire-evidence registry (switch-registry-with-fire-evidence).

Each default-off behaviour switch declares, as a TYPED record, the two facts the
silence-detector needs: `landed_at` (when the switch's knob landed at HEAD) and
`fire_event` (the events.py typed-event kind it emits when it does real work).
`record_fire` emits that typed event through loom's existing EventLedger when a
registered switch performs its behaviour, so 'never once did anything' becomes an
observable absence of that event rather than an invisible gap.

Out of scope (follow-ons): the soak/silence detection + keep/fold/remove report
(silent-switch-soak-decision-report) that CONSUME this registry, live wiring of
record_fire at each switch's fire seam, and the full switch inventory. This module
only records evidence; it never acts on a decision.
"""

from __future__ import annotations

import ast
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from loom.core import events
from loom.core.events import EventLedger


@dataclass(frozen=True)
class SwitchRecord:
    """One default-off switch's fire-evidence declaration (typed, never prose)."""

    knob: str  # operator-facing .env knob name (config.py env var)
    landed_at: str  # ISO date (YYYY-MM-DD) the knob landed at HEAD
    fire_event: str  # events.py typed-event kind emitted when the switch does real work
    soak_days: int | None = None  # declared soak window (days); None => DEFAULT_SOAK_DAYS


# The ONE shared soak window (days) for a switch that declares none; never copied per switch.
DEFAULT_SOAK_DAYS = 30


def resolved_soak_days(record: SwitchRecord) -> int:
    """A switch's resolved soak window: its declared soak_days, else the single shared
    DEFAULT_SOAK_DAYS (never a per-switch copy of the default)."""
    return DEFAULT_SOAK_DAYS if record.soak_days is None else record.soak_days


class UnknownSwitchError(KeyError):
    """Raised when a fire is recorded for a knob absent from SWITCH_REGISTRY."""


# Full inventory of default-off bool Config knobs (exemptions: SWITCH_EXEMPTIONS). Each fire_event is an
# EXISTING events.py constant reference (never a duplicated literal); each landed_at
# is the git landing-commit date of the knob at HEAD.
SWITCH_REGISTRY: dict[str, SwitchRecord] = {
    r.knob: r
    for r in (
        SwitchRecord(
            "MERGE_GATE_DETERMINISTIC", "2026-09-16",
            events.event_merge_policy_tier_resolved,
        ),
        SwitchRecord(
            "PLANNING_DETERMINISTIC_FINAL_REPAIR", "2026-09-26",
            events.event_planning_deterministic_final_repair,
        ),
        SwitchRecord(
            "BATTERY_EMIT_SCENARIO_TESTS", "2026-09-27",
            events.event_battery_scenario_tests_emitted,
        ),
        SwitchRecord(
            "PROGRAM_SCENARIO_REGRESSION_HALT", "2026-09-27",
            events.event_program_scenario_regression_halt,
        ),
        SwitchRecord(
            "PLANNING_CHECKPOINT_RESUME", "2026-09-06",
            events.event_planning_stage_resumed,
        ),
        SwitchRecord(
            "PLANNING_CHECKOUT_LOCK_RESYNC", "2026-10-25",
            events.event_checkout_lock_resynced,
        ),
        SwitchRecord(
            "REQUEUE_SIGNATURE_DECLINE", "2026-09-29",
            events.event_requeue_declined_repeat_signature,
        ),
        SwitchRecord(
            "GATE_COMPLETION_ON_MARKED_SCENARIOS", "2026-09-29",
            events.event_program_completion_write_held,
        ),
        SwitchRecord(
            "NAMED_DELIVERABLE_GUARD", "2026-09-27",
            events.event_ship_deliverable_absent,
        ),
        SwitchRecord(
            "PROGRAM_SINGLE_OWNER", "2026-09-15",
            events.event_program_single_owner_refused,
        ),
        SwitchRecord(
            "GROUNDING_PREFLIGHT_REFUSE", "2026-09-16",
            events.event_grounding_preflight_refused,
        ),
        SwitchRecord(
            "REQUIRE_BRIEF_CHECKOUT", "2026-09-28",
            events.event_brief_missing_target_checkout,
        ),
        SwitchRecord(
            "PLANE_WEBHOOK_HEALTH_PROBE", "2026-09-26",
            events.event_webhook_health_probe_failed,
        ),
        SwitchRecord(
            "RELAUNCH_PRIOR_FAILURE", "2026-10-19",
            events.event_relaunch_prior_failure_attached,
        ),
        SwitchRecord(
            "RECONCILER_QUIET_RUN_EVENT", "2026-10-19",
            events.event_run_quiet_running,
        ),
        SwitchRecord(
            "RECONCILER_PAUSED_REFS_REPORT", "2026-10-25",
            events.event_resume_shape_uninterpretable,
        ),
        SwitchRecord(
            "BOOT_SWITCH_REPORT", "2026-10-25",
            events.event_bool_switch_states_changed,
        ),
        SwitchRecord(
            "REFUSE_UNCHANGED_RELAUNCH", "2026-10-19",
            events.event_relaunch_refused_unchanged,
        ),
        SwitchRecord(
            "FROZEN_FILES_GUARD", "2026-10-20",
            events.event_frozen_file_plan_refused,
        ),
        SwitchRecord(
            "PROGRAM_WORK_FAILURE_RELAUNCH", "2026-10-20",
            events.event_program_work_failure_relaunched,
        ),
        SwitchRecord(
            "LOCAL_BOARD_PROGRAM_NODES_HOLD", "2026-10-21",
            events.event_program_held_local_board_nodes_missing,
        ),
        SwitchRecord(
            "CHECK_COMMANDS_WITHHELD_ENV", "2026-10-22",
            events.event_check_command_env_withheld,
        ),
        SwitchRecord(
            "REPAIR_OUTPUT_FIT", "2026-10-22",
            events.event_repair_output_fitted,
        ),
        SwitchRecord(
            "CLI_ERROR_REPLY_CLASSIFICATION", "2026-10-22",
            events.event_cli_error_reply_classified,
        ),
        SwitchRecord(
            "AGENT_SANDBOX", "2026-11-09",
            events.event_agent_sandbox_call_built,
        ),
        SwitchRecord(
            "BATTERY_DECLARED_COMMAND_WITHHELD_ENV", "2026-10-22",
            events.event_battery_declared_command_env_withheld,
        ),
        SwitchRecord(
            "PREPUSH_EXHAUSTION_OUTPUT_FIT", "2026-10-25",
            events.event_prepush_exhaustion_output_fitted,
        ),
        SwitchRecord(
            "BOARD_COMMENTS_ON_PAGES", "2026-10-25",
            events.event_board_comments_shown,
        ),
        SwitchRecord(
            "BUILD_GATE_SELECTOR_COLLECT", "2026-10-25",
            events.event_build_selector_collect_passed,
        ),
        SwitchRecord(
            "RUN_CONTRACT_SEED_FROM_CENSUS", "2026-10-27",
            events.event_run_contract_seeded_from_census,
        ),
        SwitchRecord(
            "UNCHANGED_WORKSPACE_DECISION", "2026-10-31",
            events.event_unchanged_workspace_decided,
        ),
        SwitchRecord(
            "WIRING_LIBRARY_TEST_CREDIT", "2026-11-01",
            events.event_wiring_library_test_use_credited,
        ),
        SwitchRecord(
            "BATTERY_LIBRARY_TEST_BINDING", "2026-11-01",
            events.event_battery_library_test_bound,
        ),
        SwitchRecord(
            "LIBRARY_SWITCH_PAIR_REFUSAL", "2026-11-09",
            events.event_library_switch_pair_refused,
        ),
        SwitchRecord(
            "LIBRARY_RED_OUTCOME_CLASS", "2026-11-09",
            events.event_battery_library_outcome_classified,
        ),
        SwitchRecord(
            "REPAIR_HEAD_GUARD", "2026-11-02",
            events.event_repair_head_guard_refused,
        ),
        SwitchRecord(
            "DEPLOY_VERIFY_ROLLBACK", "2026-11-09",
            events.event_deploy_verify_pending_recorded,
        ),
        SwitchRecord(
            "DORMANT_SWITCH_DECISIONS", "2026-11-09",
            events.event_switch_decision_surfaced,
        ),
        SwitchRecord(
            "PLANNER_REPO_CONSTRAINTS", "2026-11-09",
            events.event_planner_repo_constraints_applied,
        ),
        SwitchRecord(
            "PROBE_BRIEF_READ_FAILURE_EVENTS", "2026-11-15",
            events.event_probe_brief_unreadable,
        ),
    )
}


# Default-off bool Config knobs deliberately NOT registered: no events.py kind marks the
# switch doing real work (knob -> non-empty reason). Guarded by
# tests/test_switch_registry_completeness.py.
SWITCH_EXEMPTIONS: dict[str, str] = {}


def switch_record(knob: str) -> SwitchRecord:
    """Return the registered SwitchRecord for `knob`, or raise UnknownSwitchError
    (loud, never a silent None — B48 no-silent-seams)."""
    try:
        return SWITCH_REGISTRY[knob]
    except KeyError:
        raise UnknownSwitchError(knob) from None


def record_fire(
    ledger: EventLedger,
    knob: str,
    *,
    run_id: str,
    plan_slug: str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Emit the registered switch's declared typed fire-event EXACTLY ONCE via the
    existing EventLedger. Raises UnknownSwitchError for an unregistered knob. Returns
    the appended record."""
    record = switch_record(knob)
    d = dict(detail or {})
    d.setdefault("switch_knob", knob)
    return ledger.append(
        kind=record.fire_event, run_id=run_id, plan_slug=plan_slug, detail=d
    )


_LOOM_ROOT = Path(__file__).resolve().parent  # the loom/ package tree

STATUS_INSTRUMENTED = "instrumented"
STATUS_NO_RECORDING_POINT = "no recording point"


def _is_record_fire(func: ast.AST) -> bool:
    """True for a `record_fire(...)` or `<mod>.record_fire(...)` call target."""
    return ((isinstance(func, ast.Name) and func.id == "record_fire")
            or (isinstance(func, ast.Attribute) and func.attr == "record_fire"))


def _instrumented_knobs(root: Path | None = None) -> frozenset[str]:
    """Registered knobs with a LIVE record_fire call site, discovered by AST over the
    loom package source (ground truth, never a hand-maintained duplicate that could
    drift). A knob is instrumented iff some source file calls record_fire(...) with
    that knob as a string-literal argument."""
    base = _LOOM_ROOT if root is None else Path(root)
    found: set[str] = set()
    for py in base.rglob("*.py"):
        try:
            tree = ast.parse(py.read_text(encoding="utf-8"))
        except (OSError, SyntaxError):
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and _is_record_fire(node.func):
                for arg in node.args:
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                        found.add(arg.value)
    return frozenset(found & set(SWITCH_REGISTRY))


def surface_dormant_decisions(root: Path | None = None) -> dict[str, str]:
    """Per registered switch, its instrumentation status: STATUS_INSTRUMENTED when a
    live record_fire call site exists, else STATUS_NO_RECORDING_POINT — a DISTINCT
    reported state derived from the wired call site, never inferred from zero fires
    and never conflated with a genuine never-fired reading (B48 no-silent-seams)."""
    wired = _instrumented_knobs(root)
    return {
        knob: (STATUS_INSTRUMENTED if knob in wired else STATUS_NO_RECORDING_POINT)
        for knob in SWITCH_REGISTRY
    }


CLASS_FIRED = "fired"
CLASS_WITHIN_SOAK = "within_soak"
CLASS_DORMANT = "dormant"
CLASS_NO_RECORDING_POINT = "no_recording_point"

OUTCOME_REPORT = "report"
OUTCOME_INAPPLICABLE = "inapplicable"

LEDGER_READ = "read"
LEDGER_MISSING = "missing"
LEDGER_UNREADABLE = "unreadable"

_SECONDS_PER_DAY = 86400


@dataclass(frozen=True)
class SwitchFireRow:
    """One switch's classified fire evidence (typed, never prose; B48 no-silent-seams)."""

    knob: str
    fire_class: str
    fire_count: int
    landed_at: str
    soak_days: int | None


@dataclass(frozen=True)
class SwitchFireReport:
    """Fire-evidence report: an explicit outcome plus typed ledger status and reason,
    so a missing/unreadable ledger or empty registry is reported, never silent
    (B48 no-silent-seams)."""

    outcome: str
    rows: tuple[SwitchFireRow, ...]
    ledger_status: str
    reason: str = ""
    unmatched_events: int = 0


def _read_ledger(path: Path) -> tuple[str, list[dict[str, Any]], str]:
    """Read-only JSONL ledger read returning a TYPED (status, rows, reason) triple:
    LEDGER_MISSING when no file exists, LEDGER_UNREADABLE (with the exception
    named) on any parse/decode failure or a non-dict line, else LEDGER_READ.
    Never constructs EventLedger and never opens the file for writing, so a
    degenerate read is reported, never swallowed (B48 no-silent-seams)."""
    if not path.exists():
        return (LEDGER_MISSING, [], f"no event ledger at {path}")
    rows: list[dict[str, Any]] = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            parsed = json.loads(line)
            if not isinstance(parsed, dict):
                return (
                    LEDGER_UNREADABLE,
                    [],
                    f"non-object ledger line: {type(parsed).__name__}",
                )
            rows.append(parsed)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        return (LEDGER_UNREADABLE, [], f"{type(exc).__name__}: {exc}")
    return (LEDGER_READ, rows, "")


def _landed_epoch(landed_at: str) -> float:
    """UTC-midnight epoch of a switch's ISO landed_at date. A malformed date raises
    ValueError loudly; it is never defaulted (B48 no-silent-seams)."""
    return datetime.fromisoformat(landed_at).replace(tzinfo=UTC).timestamp()


def classify_switch_fires(
    registry: Mapping[str, SwitchRecord],
    ledger_path: str | Path,
    *,
    now: Callable[[], float],
    instrumented: frozenset[str] | None = None,
    root: Path | None = None,
) -> SwitchFireReport:
    """Classify every registered switch from its ledger fire evidence into one typed
    row (precedence: no_recording_point > fired > within_soak > dormant). A fire is
    matched by EXACT equality only: event kind == the record's fire_event AND
    detail['switch_knob'] == the knob (what record_fire writes). An empty registry
    is an explicit OUTCOME_INAPPLICABLE; a missing/unreadable ledger is a typed
    ledger_status + reason; the clock is the injected `now` only. Read-only: writes
    nothing (B48 no-silent-seams)."""
    if not registry:
        return SwitchFireReport(
            OUTCOME_INAPPLICABLE,
            (),
            LEDGER_READ if Path(ledger_path).exists() else LEDGER_MISSING,
            reason="empty switch registry: no switch to classify",
        )
    wired = instrumented if instrumented is not None else _instrumented_knobs(root)
    status, evts, ledger_reason = _read_ledger(Path(ledger_path))
    counts: dict[str, int] = {}
    matched = 0
    for e in evts:
        d = e.get("detail") if isinstance(e.get("detail"), dict) else {}
        knob = d.get("switch_knob")
        rec = registry.get(knob) if isinstance(knob, str) else None
        if rec is not None and e.get("kind") == rec.fire_event:
            counts[knob] = counts.get(knob, 0) + 1
            matched += 1
    unmatched = len(evts) - matched
    t = now()
    rows: list[SwitchFireRow] = []
    for knob, rec in registry.items():
        soak = resolved_soak_days(rec)
        n = counts.get(knob, 0)
        if knob not in wired:
            cls = CLASS_NO_RECORDING_POINT
        elif n > 0:
            cls = CLASS_FIRED
        elif t < _landed_epoch(rec.landed_at) + soak * _SECONDS_PER_DAY:
            cls = CLASS_WITHIN_SOAK
        else:
            cls = CLASS_DORMANT
        rows.append(SwitchFireRow(knob, cls, n, rec.landed_at, soak))
    return SwitchFireReport(
        OUTCOME_REPORT, tuple(rows), status, reason=ledger_reason, unmatched_events=unmatched
    )


def render_switch_fire_report(report: SwitchFireReport) -> str:
    """Plain-text rendering of a SwitchFireReport; the outcome, ledger status and any
    reason are always printed, never elided (B48 no-silent-seams)."""
    head = (
        f"outcome: {report.outcome}  ledger: {report.ledger_status}  "
        f"unmatched_events: {report.unmatched_events}"
    )
    lines = [head]
    if report.reason:
        lines.append(f"reason: {report.reason}")
    for row in report.rows:
        lines.append(
            f"{row.knob}\t{row.fire_class}\tfires={row.fire_count}"
            f"\tlanded_at={row.landed_at}\tsoak_days={row.soak_days}"
        )
    return "\n".join(lines)
