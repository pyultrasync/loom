"""python -m loom.battery run --program <id> --repo <path> — B60 battery runner.

Discovers program <id>'s committed scenarios (battery/<id>/scenario_*.py, each exposing
a module-level SCENARIO), runs each through loom.battery.scenario.run_scenario against
the injected --repo checkout, appends one ScenarioResult row per scenario to the battery
ledger via record_red_status (the existing append convention — no new schema), and exits
0 iff every scenario is green (non-zero on any red). The battery root is an injectable
seam so the runner is hermetically testable (tests/test_battery_runner.py).
"""

from __future__ import annotations

import argparse
import importlib.util
from pathlib import Path

from loom.battery.red_record import build_red_record, write_red_record
from loom.battery.scenario import (
    Scenario,
    ScenarioResult,
    UnexpectedGreen,
    record_red_status,
    run_scenario,
)
from loom.config import load_env
from loom.core.events import EventLedger, event_battery_expected_fail_excluded

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent


def _default_events_ledger() -> EventLedger:
    """Durable work-state events.jsonl ledger (same channel as reconciler/liveness
    _events_ledger). Built lazily only when a marked scenario is actually excluded."""
    from loom.config import config

    return EventLedger(Path(config().graph_checkpoint_path).parent / "events.jsonl")


def _load_scenario(path: Path) -> Scenario:
    """Load the module-level SCENARIO from a scenario file by path (the program id is
    not an import-safe identifier — same loader shape as tests/test_battery_scenarios)."""
    spec = importlib.util.spec_from_file_location(
        f"battery_{path.parent.name}_{path.stem}", path
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.SCENARIO


def discover_scenarios(battery_dir: Path) -> list[Scenario]:
    """Every scenario_*.py under battery_dir, in deterministic filename order."""
    return [_load_scenario(p) for p in sorted(Path(battery_dir).glob("scenario_*.py"))]


def run_program(program: str, repo: Path, *, battery_root: Path) -> list[ScenarioResult]:
    """Run program's scenarios against repo; append each typed row to the battery
    ledger via record_red_status. Returns the results in discovery order."""
    battery_dir = Path(battery_root) / program
    results: list[ScenarioResult] = []
    for scenario in discover_scenarios(battery_dir):
        result = run_scenario(scenario, checkout_path=repo)
        record_red_status(result, battery_dir=battery_dir)
        results.append(result)
    return results


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m loom.battery")
    sub = parser.add_subparsers(dest="command", required=True)
    run_p = sub.add_parser("run", help="run a program's battery scenarios against a repo")
    run_p.add_argument("--program", required=True, help="battery program id (battery/<id>/)")
    run_p.add_argument("--repo", required=True, help="target repo checkout path")
    rec_p = sub.add_parser(
        "record-red",
        help="run a program's scenarios against a REAL checkout and durably record RED",
    )
    rec_p.add_argument("--program", required=True, help="battery program id (battery/<id>/)")
    rec_p.add_argument("--repo", required=True, help="real target-repo checkout path")
    return parser.parse_args(argv)


def _record_red(program: str, repo: Path, root: Path) -> int:
    """record-red: run program's scenarios against the real checkout, require RED
    (loud UnexpectedGreen on any green -> nothing written), and write the durable
    red_record.json. Returns 0 on success, 2 on the loud red-green-identity block."""
    battery_dir = root / program
    try:
        record = build_red_record(program, battery_dir, repo)
    except UnexpectedGreen as exc:
        print(f"UNEXPECTED-GREEN (P42 red-green identity, nothing recorded): {exc}")
        return 2
    path = write_red_record(record, battery_dir)
    print(f"recorded {len(record.entries)} RED scenarios -> {path} @ {record.sha}")
    return 0


def main(argv: list[str] | None = None, *, battery_root: Path | None = None,
         events_ledger: EventLedger | None = None) -> int:
    """Entry point. Returns 0 iff every scenario is green OR its only reds carry a
    Scenario.expected_fail_reason marker (excluded from the gate, one typed
    event_battery_expected_fail_excluded per exclusion); 1 when any UNMARKED red
    remains. `events_ledger` is the injectable ledger seam (default: work-state
    events.jsonl)."""
    args = _parse_args(argv)
    load_env()  # entrypoint-only .env load (config() itself is env-pure)
    root = Path(battery_root) if battery_root is not None else _REPO_ROOT / "battery"
    if args.command == "record-red":
        return _record_red(args.program, Path(args.repo), root)
    battery_dir = root / args.program
    expected_fail = {
        s.scenario_id: s.expected_fail_reason
        for s in discover_scenarios(battery_dir)
        if s.expected_fail_reason
    }
    results = run_program(args.program, Path(args.repo), battery_root=root)
    for r in results:
        print(f"{r.status:>5}  {r.scenario_id}")
    excluded = [r for r in results if r.status == "red" and r.scenario_id in expected_fail]
    if excluded:
        ledger = events_ledger if events_ledger is not None else _default_events_ledger()
        for r in excluded:
            ledger.append(
                kind=event_battery_expected_fail_excluded,
                run_id=args.program,
                plan_slug=r.scenario_id,
                detail={"scenario_id": r.scenario_id,
                        "reason": expected_fail[r.scenario_id]},
            )
    reds = [r for r in results if r.status == "red" and r.scenario_id not in expected_fail]
    print(f"{len(results) - len(reds)}/{len(results)} green")
    return 1 if reds else 0


if __name__ == "__main__":  # pragma: no cover — module execution wrapper
    raise SystemExit(main())
