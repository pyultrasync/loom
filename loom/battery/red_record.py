"""P42 durable RED record — run B60 scenarios against a REAL checkout and record RED.

Closes the red half of the P42 red-green identity loop: each scenario runs against an
INJECTED real target-repo checkout (the same checkout-path seam as
loom.battery.scenario.run_scenario), is required RED via assert_red (a GREEN raises the
typed UnexpectedGreen — a loud block, never a silent green laundered as red), and its
verdict is recorded with the checkout's git SHA (resolved at run time via git rev-parse,
never hand-typed) into battery/<program>/red_record.json.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
from collections.abc import Callable
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from loom.battery.scenario import Scenario, ScenarioResult, assert_red


class RedRecordEntry(BaseModel):
    """One durable RED entry: which scenario file, the SHA it ran against, and the
    observed RED evidence (harness-boundary verdict). extra fields fail loud."""

    model_config = ConfigDict(extra="forbid")

    scenario_file: str
    scenario_id: str
    theme: str
    sha: str
    red_evidence: str


class RedRecord(BaseModel):
    """The durable red-status record for one program run against one real SHA."""

    model_config = ConfigDict(extra="forbid")

    program_id: str
    repo: str
    sha: str
    entries: list[RedRecordEntry]


def resolve_sha(
    checkout: Path,
    *,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> str:
    """Resolve the checkout's HEAD SHA via `git -C <checkout> rev-parse HEAD`. `run` is
    the injectable subprocess seam (hermetic tests inject a fake). Captured from the
    checkout itself at run time — never hand-typed."""
    proc = run(
        ["git", "-C", str(checkout), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _load_scenario(path: Path) -> Scenario:
    """Load the module-level SCENARIO from a scenario file (same loader shape as the
    B60 runner — the program id is not an import-safe identifier)."""
    spec = importlib.util.spec_from_file_location(
        f"redrec_{path.parent.name}_{path.stem}", path
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.SCENARIO


def _evidence(result: ScenarioResult, sha: str) -> str:
    """Harness-boundary RED evidence. B60 Scenario.check is a boolean observable probe
    (no textual output surface — loom/battery/scenario.py), so the observed evidence at
    the recorder boundary is the theme + RED verdict + SHA."""
    return f"{result.theme}: scenario check returned RED (status=red) against {sha}"


def build_red_record(
    program: str,
    battery_dir: Path,
    checkout: Path,
    *,
    resolve_sha: Callable[..., str] = resolve_sha,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    load_scenario: Callable[[Path], Scenario] = _load_scenario,
) -> RedRecord:
    """Run every scenario_*.py under battery_dir against the injected `checkout`, require
    RED (assert_red raises UnexpectedGreen on any GREEN — the caller writes nothing), and
    build the typed RedRecord. Scenarios run in deterministic filename order."""
    battery_dir = Path(battery_dir)
    sha = resolve_sha(Path(checkout), run=run)
    entries: list[RedRecordEntry] = []
    for path in sorted(battery_dir.glob("scenario_*.py")):
        scenario = load_scenario(path)
        result = assert_red(scenario, checkout_path=Path(checkout))
        entries.append(
            RedRecordEntry(
                scenario_file=path.name,
                scenario_id=result.scenario_id,
                theme=result.theme,
                sha=sha,
                red_evidence=_evidence(result, sha),
            )
        )
    return RedRecord(program_id=program, repo=str(checkout), sha=sha, entries=entries)


def write_red_record(record: RedRecord, battery_dir: Path) -> Path:
    """Write `record` to battery_dir/red_record.json (pretty, sorted keys). Returns the
    path. Called only after build_red_record succeeds (no GREEN), so a green scenario can
    never produce a written record."""
    battery_dir = Path(battery_dir)
    battery_dir.mkdir(parents=True, exist_ok=True)
    out = battery_dir / "red_record.json"
    out.write_text(
        json.dumps(record.model_dump(), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return out
