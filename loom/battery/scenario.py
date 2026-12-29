"""B60 scenario contract + checkout-path seam.

`Scenario` carries the observable-outcome `check` (the per-scenario seam sibling
plans supply); `run_scenario` executes it against an INJECTED target-repo checkout
path and yields a pydantic-validated `ScenarioResult`. status is the red/green
outcome (P42 red-green identity: green iff the expected observable holds).
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

ScenarioStatus = Literal["red", "green"]

#: Max chars of synthesized RED detail persisted per row (truncated EXACTLY).
RED_DETAIL_MAX = 500

#: Max chars of a red scenario's captured command output persisted per row and per red
#: event. TAIL-preserving (the error is usually last): output[-COMMAND_OUTPUT_MAX:].
COMMAND_OUTPUT_MAX = 2000

_EVIDENCE_FIELDS = ("exit_code", "output", "outcome_class")


def _bound_output(raw: str | bytes) -> str:
    """Decode bytes as UTF-8 with replacement (never raises on non-UTF-8), then keep the
    last COMMAND_OUTPUT_MAX chars."""
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
    return text[-COMMAND_OUTPUT_MAX:]


#: library-red-row-outcome-class (LIBRARY_RED_OUTCOME_CLASS): the four outcome classes of a
#: bound library scenario's RED test-program result, recorded on the red row.
OUTCOME_SELECTED_TEST_MISSING = "selected_test_missing"
OUTCOME_NO_TESTS_COLLECTED = "no_tests_collected"
OUTCOME_TEST_FAILED = "test_failed"
OUTCOME_UNCLASSIFIED = "unclassified"
OutcomeClass = Literal[
    "selected_test_missing", "no_tests_collected", "test_failed", "unclassified"]

# Pinned to captured pytest output (tests/fixtures/library_red_outcome_samples.json).
_MISSING_SELECTION_PREFIXES = ("ERROR: not found: ", "ERROR: file or directory not found: ")
_NO_TESTS_SUMMARY_RE = re.compile(r"\bno tests ran\b|\b\d+ deselected\b")
_FAILED_SUMMARY_RE = re.compile(r"\b\d+ failed\b")
_EXIT_TESTS_FAILED = 1
_EXIT_USAGE_ERROR = 4
_EXIT_NO_TESTS_COLLECTED = 5


def classify_library_outcome(exit_code: int | None, output: str) -> str:
    """One of the four OUTCOME_* classes for a bound library scenario's RED result: exit code
    AND the captured output shape, never the code alone (exit 4 also covers usage errors).
    An absent code, an unknown code or an unmatched shape is OUTCOME_UNCLASSIFIED."""
    if exit_code is None:
        return OUTCOME_UNCLASSIFIED
    lines = [ln for ln in output.splitlines() if ln.strip()]
    last = lines[-1] if lines else ""
    if exit_code == _EXIT_USAGE_ERROR and any(
            ln.startswith(_MISSING_SELECTION_PREFIXES) for ln in lines):
        return OUTCOME_SELECTED_TEST_MISSING
    if exit_code == _EXIT_NO_TESTS_COLLECTED and _NO_TESTS_SUMMARY_RE.search(last):
        return OUTCOME_NO_TESTS_COLLECTED
    if exit_code == _EXIT_TESTS_FAILED and _FAILED_SUMMARY_RE.search(last):
        return OUTCOME_TEST_FAILED
    return OUTCOME_UNCLASSIFIED


@dataclass(frozen=True)
class BatteryCommandContext:
    """The program a battery run proves, using the same program_id/program_slug pair that
    prepush_battery.scope_commands takes as keywords."""

    program_id: str
    program_slug: str
    #: LIBRARY_RED_OUTCOME_CLASS on + bound library scenarios: classify each RED result.
    library_bound: bool = False


class AttributedCheckout(Path):
    """A checkout path that carries the BatteryCommandContext of the battery run handing
    it to a scenario's check. Derived paths (`/`, resolve, parent) are plain Paths."""

    def __init__(self, *args: Any, context: BatteryCommandContext) -> None:
        super().__init__(*args)
        self.context = context

    def with_segments(self, *pathsegments: Any) -> Path:
        return Path(*pathsegments)


@dataclass(frozen=True)
class ScenarioOutcome:
    """Optional richer check result: the yes/no verdict plus the exit code and captured
    output of the command the check ran. A bare bool stays a valid check return."""

    passed: bool
    exit_code: int | None = None
    output: str | bytes = ""


class CommandRun(BaseModel):
    """One declared command a check ran; exit_code None = no exit status was recorded
    (e.g. a timeout)."""

    model_config = ConfigDict(extra="forbid")

    command: str
    exit_code: int | None = None


_COMMAND_RUNS: ContextVar[list[CommandRun] | None] = ContextVar(
    "battery_command_runs", default=None)


def note_command_run(command: str, exit_code: int | None) -> None:
    """Record a command run for the scenario now running; no-op when none is running."""
    runs = _COMMAND_RUNS.get()
    if runs is not None:
        runs.append(CommandRun(command=command, exit_code=exit_code))


#: On-disk red_status.jsonl ledger row schema version. record_red_status stamps this
#: onto every NEW row so future schema migrations are detectable; the read path tolerates
#: its ABSENCE (pre-versioning legacy rows) — see ScenarioResult._strip_ledger_meta.
LEDGER_SCHEMA_VERSION = 1


@dataclass(frozen=True)
class Scenario:
    """One acceptance-theme scenario. `check` is the observable-outcome probe:
    given the target-repo checkout path it returns True when the expected
    observable holds (green), False otherwise (red). The checkout path is injected
    at run time, never hardcoded to a live clone."""

    program_id: str
    scenario_id: str
    theme: str
    check: Callable[[Path], bool | ScenarioOutcome]
    #: True for an already-shipped surface: pre-build red is unobservable, so the
    #: red-verification dispatcher routes it to seeded-failure verification instead.
    shipped: bool = False
    #: Non-empty marks this scenario RED-by-design (B60: authored red before the
    #: feature exists). The per-run battery gate (loom/battery/__main__.py) excludes a
    #: marked scenario's RED from its quarantine decision and emits a typed
    #: event_battery_expected_fail_excluded naming scenario_id + this reason. Empty =
    #: an ordinary scenario whose RED still quarantines.
    expected_fail_reason: str = ""


class ScenarioResult(BaseModel):
    """Typed result row for one scenario execution (hard rule: typed contracts, not
    markers). `status` is the red/green outcome; extra fields fail loud."""

    model_config = ConfigDict(extra="forbid")

    program_id: str
    scenario_id: str
    theme: str
    status: ScenarioStatus
    detail: str = ""
    exit_code: int | None = None
    output: str = ""
    #: LIBRARY_RED_OUTCOME_CLASS: set only on a bound library scenario's RED row; None (and
    #: omitted from the ledger row) otherwise. Older rows without it load as None.
    outcome_class: OutcomeClass | None = None
    #: The declared commands this run's check executed, in order. In memory only:
    #: exclude=True keeps it out of every model_dump, so never written to red_status.jsonl.
    commands: list[CommandRun] = Field(default_factory=list, exclude=True)

    @model_validator(mode="before")
    @classmethod
    def _strip_ledger_meta(cls, data: Any) -> Any:
        """Ledger-row metadata (schema_version, stamped by record_red_status) is NOT a
        model field: strip it before extra='forbid' runs so a versioned on-disk row
        round-trips into an unchanged ScenarioResult. Pre-versioning legacy rows lack the
        key (no-op then). Genuinely unknown keys still fail loud."""
        if isinstance(data, dict) and "schema_version" in data:
            data = {k: v for k, v in data.items() if k != "schema_version"}
        return data

    @model_validator(mode="after")
    def _red_requires_detail(self) -> ScenarioResult:
        """A RED row must carry diagnosable evidence: empty-detail red is a defect,
        rejected loud (finding scenario-red-carries-no-evidence). GREEN carries none."""
        if self.status == "red" and not self.detail.strip():
            raise ValueError("red ScenarioResult requires non-empty detail")
        return self


def _red_detail(scenario: Scenario) -> str:
    """Synthesize RED evidence from the boolean-probe boundary: which gate failed
    (scenario_id + theme) and the RED verdict. B60 Scenario.check has no textual
    output surface (see loom/battery/red_record.py `_evidence`), so the recorded
    detail is this gate identity, truncated to RED_DETAIL_MAX (exact constant)."""
    return (
        f"{scenario.scenario_id}: check returned red (theme={scenario.theme})"
    )[:RED_DETAIL_MAX]


def run_scenario(scenario: Scenario, *, checkout_path: Path) -> ScenarioResult:
    """Execute one scenario against the target-repo checkout. `checkout_path` is the
    injectable seam — scenarios never hardcode a live checkout. Returns a typed row;
    green iff the scenario's check passes."""
    path = (checkout_path if isinstance(checkout_path, AttributedCheckout)
            else Path(checkout_path))
    commands: list[CommandRun] = []
    token = _COMMAND_RUNS.set(commands)
    try:
        raw = scenario.check(path)
    finally:
        _COMMAND_RUNS.reset(token)
    if isinstance(raw, ScenarioOutcome):
        green = bool(raw.passed)
        exit_code, output = raw.exit_code, _bound_output(raw.output)
    else:
        green = bool(raw)
        exit_code, output = None, ""
    detail = "" if green else _red_detail(scenario)
    outcome_class = (classify_library_outcome(exit_code, output)
                     if not green and isinstance(path, AttributedCheckout)
                     and path.context.library_bound else None)
    return ScenarioResult(
        program_id=scenario.program_id,
        scenario_id=scenario.scenario_id,
        theme=scenario.theme,
        status="green" if green else "red",
        detail=detail,
        exit_code=None if green else exit_code,
        output="" if green else output,
        outcome_class=outcome_class,
        commands=commands,
    )


class UnexpectedGreen(Exception):
    """P42 red-green identity violation: a scenario expected RED pre-build came back
    GREEN. Passing before the work is built means already-built or fictional — a loud
    block, never a silent pass."""


def assert_red(scenario: Scenario, *, checkout_path: Path) -> ScenarioResult:
    """Run `scenario` and require a RED verdict (pre-build red-authoring gate). Raise
    UnexpectedGreen when the scenario is GREEN against the injected checkout. Returns
    the RED ScenarioResult otherwise."""
    result = run_scenario(scenario, checkout_path=Path(checkout_path))
    if result.status == "green":
        raise UnexpectedGreen(
            f"scenario {scenario.program_id}/{scenario.scenario_id} is GREEN pre-build "
            f"(P42 red-green identity: already-built or fictional)"
        )
    return result


class SeededGreen(Exception):
    """Seeded-failure verification failed: the scenario stayed GREEN against the
    deliberately broken checkout state, so its GREEN is not evidence — it cannot tell a
    working surface from a broken one. For an already-shipped surface this supersedes the
    pre-build red-verification (assert_red), which is vacuous once the surface exists."""


def verify_can_fail(
    scenario: Scenario,
    *,
    checkout_path: Path,
    seed_break: Callable[[Path], Path],
) -> ScenarioResult:
    """Seeded-failure verification for an already-shipped surface. `seed_break` maps the
    real checkout to a deliberately broken checkout state; the scenario runs against that
    broken state and MUST come back RED — proving the scenario CAN fail, so its GREEN
    (against the real checkout) is evidence. Raise SeededGreen when it stays GREEN.
    `seed_break` is the injectable seam so the unit test needs no real checkout. The RED
    row is built through run_scenario (validated ScenarioResult, non-empty detail)."""
    broken = seed_break(Path(checkout_path))
    result = run_scenario(scenario, checkout_path=Path(broken))
    if result.status == "green":
        raise SeededGreen(
            f"scenario {scenario.program_id}/{scenario.scenario_id} stayed GREEN under "
            f"the seeded break: its GREEN is not evidence (cannot fail)"
        )
    return result


def verify_red(
    scenario: Scenario,
    *,
    checkout_path: Path,
    seed_break: Callable[[Path], Path],
) -> ScenarioResult:
    """Red-verification dispatcher (exact boolean route on `scenario.shipped`). A shipped
    surface already exists, so pre-build red is unobservable — route to seeded-failure
    verification (verify_can_fail). A not-yet-shipped surface keeps the pre-build path
    (assert_red), whose semantics are unchanged. Returns the RED ScenarioResult."""
    if scenario.shipped:
        return verify_can_fail(
            scenario, checkout_path=Path(checkout_path), seed_break=seed_break
        )
    return assert_red(scenario, checkout_path=Path(checkout_path))


class RedDetailMissing(Exception):
    """The runner refuses to record a RED row with empty detail — an empty-detail red
    verdict is itself a defect (finding scenario-red-carries-no-evidence), never
    silently persisted."""


def record_red_status(result: ScenarioResult, *, battery_dir: Path) -> Path:
    """Append `result` as one JSON line to the durable red-status ledger under
    `battery_dir` (the B60 row prescribes no dedicated artifact -> the battery
    directory). Returns the ledger path. Parent dirs created; line flushed on close."""
    if result.status == "red" and not result.detail.strip():
        raise RedDetailMissing(
            f"refusing to record empty-detail RED row "
            f"{result.program_id}/{result.scenario_id}"
        )
    battery_dir = Path(battery_dir)
    battery_dir.mkdir(parents=True, exist_ok=True)
    ledger = battery_dir / "red_status.jsonl"
    row = result.model_dump(
        exclude={k for k in _EVIDENCE_FIELDS if getattr(result, k) in (None, "")})
    row["schema_version"] = LEDGER_SCHEMA_VERSION
    with ledger.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, sort_keys=True) + "\n")
    return ledger
