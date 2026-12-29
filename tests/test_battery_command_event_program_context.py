"""battery-command-event-program-context: runner events carry the program they prove.

Hermetic surface for the AttributedCheckout -> run_declared_command attribution path:
run_id/plan_slug come from the typed BatteryCommandContext, the command name lives only
in detail['command'], and a context-less call emits one typed no_program_context event
and still runs. SIMULATION scenario 5 (planner substrate) / E14.
"""

from __future__ import annotations

import json
import os
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest

from loom.battery.__main__ import run_program
from loom.battery.command_runner import run_declared_command
from loom.battery.scenario import AttributedCheckout, BatteryCommandContext
from loom.config import reset_config
from loom.core.events import (
    EventLedger,
    event_battery_declared_command_no_program_context,
    event_battery_declared_command_ran,
)
from loom.programs.completion_on_idle import _run_worker

pytestmark = pytest.mark.unit

GREET_SRC = '''import sys


def main(argv):
    print(f"Hello, {argv[0]}!")


if __name__ == "__main__":
    main(sys.argv[1:])
'''

SCENARIO_SRC = '''from loom.battery.command_runner import run_declared_command
from loom.battery.scenario import Scenario, ScenarioOutcome


def _check(path):
    out = run_declared_command(path, "greet", "Ada")
    return ScenarioOutcome(passed=out.passed, exit_code=out.exit_code, output=out.output)


SCENARIO = Scenario(
    program_id="bat",
    scenario_id="uc-greet-default",
    theme="greet CLI prints a default greeting for a given name",
    check=_check,
)
'''


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("BATTERY_DECLARED_COMMAND_RUNNER", "true")
    monkeypatch.setenv("BATTERY_AUTHOR_REPORT_COMMAND_EVIDENCE", "false")
    monkeypatch.setenv("BATTERY_DECLARED_COMMANDS_GATE", "false")
    monkeypatch.setenv("BATTERY_BINDING_DROP_PHANTOM_NAME", "false")
    monkeypatch.setenv("BATTERY_DECLARED_COMMAND_WITHHELD_ENV", "false")
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "g" / "checkpoints.sqlite"))
    reset_config()
    yield
    reset_config()


def _seed(tmp_path: Path) -> Path:
    root = tmp_path / "checkout"
    root.mkdir()
    (root / "greet.py").write_text(GREET_SRC)
    (root / ".venv" / "bin").mkdir(parents=True)
    os.symlink(sys.executable, root / ".venv" / "bin" / "python")
    return root


def _battery(tmp_path: Path, program: str = "bat") -> Path:
    root = tmp_path / "battery"
    (root / program).mkdir(parents=True)
    (root / program / "scenario_01_uc-greet-default.py").write_text(SCENARIO_SRC)
    return root


def _rows(tmp_path: Path) -> list[dict]:
    path = tmp_path / "g" / "events.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _of(rows: list[dict], kind: str) -> list[dict]:
    return [r for r in rows if r["kind"] == kind]


def test_completion_battery_attributes_program(env, tmp_path):
    """SIMULATION scenario 5 (planner substrate) / E14: the completion worker's battery
    attributes the runner event to the program id/slug, never to the command name."""
    co = _seed(tmp_path)
    root = _battery(tmp_path, "greeter-slug")

    @contextmanager
    def checkout(_repo_url, _user_id):
        yield co

    _run_worker(ledger=EventLedger(tmp_path / "w.jsonl"), pid="prog-1", name="greeter-slug",
                repo_url="/r", user_id="u", declared=["uc-greet-default"],
                state_dir=tmp_path / "state", proof_dir=tmp_path / "proofs",
                battery_root=root, checkout=checkout, run_battery=run_program,
                head_sha=lambda _p: "sha1", now=lambda: 0.0)

    rows = _rows(tmp_path)
    ran = _of(rows, event_battery_declared_command_ran)
    assert len(ran) == 1
    row = ran[0]
    assert row["run_id"] == "prog-1"
    assert row["plan_slug"] == "greeter-slug"
    assert row["detail"]["command"] == "greet"
    assert row["detail"]["program_id"] == "prog-1"
    assert "greet" not in (row["run_id"], row["plan_slug"])
    assert _of(rows, event_battery_declared_command_no_program_context) == []


def test_no_program_context_emits_typed_reason_and_still_runs(env, tmp_path):
    """SIMULATION scenario 5 (planner substrate) / E14: a plain checkout emits one typed
    no_program_context event and the command still runs green."""
    co = _seed(tmp_path)
    events: list[tuple[str, dict]] = []

    out = run_declared_command(co, "greet", "Ada",
                               emit=lambda kind, detail: events.append((kind, detail)))

    kind, detail = events[0]
    assert kind == event_battery_declared_command_no_program_context
    assert detail["reason"] == "no_program_context"
    assert detail["command"] == "greet"
    assert [k for k, _ in events[1:]] == [event_battery_declared_command_ran]
    assert out.exit_code == 0
    assert out.passed is True


def test_default_emit_no_context_row(env, tmp_path):
    """SIMULATION scenario 5 (planner substrate) / E14: without a context the default
    ledger rows carry run_id '' and plan_slug None, never the command name."""
    co = _seed(tmp_path)

    run_declared_command(co, "greet", "Ada")

    rows = _rows(tmp_path)
    [miss] = _of(rows, event_battery_declared_command_no_program_context)
    assert miss["run_id"] == ""
    assert miss["plan_slug"] is None
    [ran] = _of(rows, event_battery_declared_command_ran)
    assert ran["run_id"] == ""
    assert ran["run_id"] != "greet"


def test_two_contexts_one_process(env, tmp_path):
    """SIMULATION scenario 5 (planner substrate) / E14: two battery runs in one process
    each attribute to their own explicit per-call context."""
    co = _seed(tmp_path)
    root = _battery(tmp_path)

    run_program("bat", AttributedCheckout(co, context=BatteryCommandContext("prog-A", "slug-a")),
                battery_root=root)
    run_program("bat", AttributedCheckout(co, context=BatteryCommandContext("prog-B", "slug-b")),
                battery_root=root)

    ran = _of(_rows(tmp_path), event_battery_declared_command_ran)
    assert [(r["run_id"], r["plan_slug"]) for r in ran] == [
        ("prog-A", "slug-a"), ("prog-B", "slug-b")]


def test_attributed_checkout_derived_paths_plain(tmp_path):
    """SIMULATION scenario 5 (planner substrate) / E14: derived paths drop the context and
    an AttributedCheckout compares equal to its plain Path."""
    co = tmp_path / "checkout"
    c = BatteryCommandContext("prog-1", "slug")

    assert type(AttributedCheckout(co, context=c) / "x") is type(Path())
    assert AttributedCheckout(co, context=c) == co
