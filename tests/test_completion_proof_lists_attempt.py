"""Hermetic tests for completion-proof-lists-own-attempt: the on-idle green proof lists its
own proof_written attempt (the battery sha) and one typed event fires; red writes no proof.

SIMULATION program-execution matrix: P-EXEC (finished program -> battery -> proof)."""
from __future__ import annotations

import json
import re
import shlex
import subprocess

import pytest
from sqlmodel import Session as DBSession

from loom.battery.__main__ import run_program
from loom.battery.command_runner import run_declared_command
from loom.battery.scenario import Scenario, run_scenario
from loom.config import reset_config
from loom.core.events import (
    event_battery_declared_command_failed,
    event_battery_declared_command_ran,
    event_program_completion_proof_attempt_listed,
    event_ship_open_pr_adopted,
)
from loom.plan.proof import CompletionProof, ProofScenarioRow, render_proof
from loom.programs.completion_on_idle import RED, read_attempt
from loom.storage import Run, RunStatus
from tests.test_completion_battery_on_idle import _PID, _green_run, _Harness, pin_idle_switches

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _pinned_idle_switches(monkeypatch):
    pin_idle_switches(monkeypatch)

_ATTEMPT_LINE = re.compile(r"^- attempt (\d+): (\S+) — (\S+)$", re.MULTILINE)


def _history(text: str) -> str:
    return text.split("## attempt history", 1)[1].split("## battery", 1)[0]


def test_proof_lists_own_attempt(tmp_path, monkeypatch):
    """P-EXEC: green -> the proof lists exactly one attempt matching the durable
    attempt record, and the listed event fires exactly once."""
    monkeypatch.setenv("COMPLETION_BATTERY_ON_IDLE", "true")
    h = _Harness(tmp_path, monkeypatch)
    _green_run(h)
    (proof,) = h.proofs()
    listed = _ATTEMPT_LINE.findall(_history(proof.read_text(encoding="utf-8")))
    record = read_attempt(h.state_dir, _PID)
    assert len(listed) == 1
    number, sha, outcome = listed[0]
    assert number == "1"
    assert sha == record["sha"] and outcome == record["outcome"]
    events = h.kinds(event_program_completion_proof_attempt_listed)
    assert len(events) == 1
    assert events[0]["detail"] == {"program_id": _PID, "sha": record["sha"]}


def test_red_battery_writes_no_proof(tmp_path, monkeypatch):
    """P-EXEC: red battery -> no proof, typed red outcome, no listed event."""
    monkeypatch.setenv("COMPLETION_BATTERY_ON_IDLE", "true")
    h = _Harness(tmp_path, monkeypatch, status="red")
    h.advance()
    h.spawned[0][1]()
    assert h.proofs() == []
    assert read_attempt(h.state_dir, _PID)["outcome"] == RED
    assert h.kinds(event_program_completion_proof_attempt_listed) == []


_NOT_RECORDED = "  - command: not recorded | exit status: not recorded"

_SCENARIO_SRC = '''from loom.battery.command_runner import run_declared_command
from loom.battery.scenario import Scenario


def _check(path):
    return {check}


SCENARIO = Scenario(program_id="bat", scenario_id="{sid}", theme="{theme}", check=_check)
'''


def _add_program(checkout, name: str, body: str) -> None:
    bin_dir = checkout / ".venv" / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    script = bin_dir / name
    script.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    script.chmod(0o755)


def _real_battery_harness(tmp_path, monkeypatch, *, programs, scenarios):
    """A _Harness whose worker runs real scenario files over shell programs in the checkout."""
    monkeypatch.setenv("BATTERY_DECLARED_COMMAND_RUNNER", "true")
    monkeypatch.setenv("COMPLETION_BATTERY_ON_IDLE", "true")
    h = _Harness(tmp_path, monkeypatch)
    h.run_battery = run_program
    for name, body in programs.items():
        _add_program(tmp_path / "co", name, body)
    for i, (sid, theme, check) in enumerate(scenarios, start=1):
        (h.battery_root / "bat" / f"scenario_{i:02d}.py").write_text(
            _SCENARIO_SRC.format(sid=sid, theme=theme, check=check), encoding="utf-8")
    return h


def _merged_section(text: str) -> list[str]:
    body = text.split("## merged pull requests\n", 1)[1].split("## attempt history", 1)[0]
    return [line for line in body.splitlines() if line]


def _command_lines(text: str, row_line: str) -> list[str]:
    """The indented lines directly under one scenario's row line."""
    lines = text.splitlines()
    found = []
    for line in lines[lines.index(row_line) + 1:]:
        if not line.startswith("  - "):
            break
        found.append(line)
    return found


def test_proof_names_merged_prs_and_commands(tmp_path, monkeypatch):
    """P-EXEC: the proof names each merged pull request once (never one only opened) and,
    per scenario, the command and exit status its ran event recorded."""
    h = _real_battery_harness(
        tmp_path, monkeypatch,
        programs={"okcmd": "exit 0", "errcmd": "exit 3"},
        scenarios=[
            ("uc-a", "theme a", 'run_declared_command(path, "okcmd", "two words").exit_code == 0'),
            ("uc-b", "theme b", 'run_declared_command(path, "errcmd").exit_code == 3'),
            ("uc-c", "theme c", "True"),
        ])
    with DBSession(h.engine) as s:
        for i, ref in enumerate(("o/r#1", "o/r#2", "o/r#1", ""), start=1):
            s.add(Run(user_id="u", program_id=_PID, status=RunStatus.done,
                      delivery_ref=ref, created_ts=float(i)))
        s.commit()
    h.ledger.append(kind=event_ship_open_pr_adopted, run_id="r", detail={"pr_number": 9})
    _green_run(h)
    (proof,) = h.proofs()
    text = proof.read_text(encoding="utf-8")

    assert _merged_section(text) == ["- o/r#1", "- o/r#2"]
    assert "#9" not in text

    rows = [json.loads(line) for line in
            (h.state_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    ran = [r["detail"] for r in rows if r["kind"] == event_battery_declared_command_ran]
    assert [(d["command"], d["exit_code"]) for d in ran] == [("okcmd", 0), ("errcmd", 3)]
    recorded = [f"  - command: {shlex.join([d['command'], *d['argv'][1:]])}"
                f" | exit status: {d['exit_code']}" for d in ran]
    assert _command_lines(text, "- uc-a | green | theme a") == [recorded[0]]
    assert _command_lines(text, "- uc-b | green | theme b") == [recorded[1]]
    assert _command_lines(text, "- uc-c | green | theme c") == [_NOT_RECORDED]


def test_proof_without_merged_pr_says_so(tmp_path, monkeypatch):
    """P-EXEC: no merged pull request on record -> the section is present and says so."""
    monkeypatch.setenv("COMPLETION_BATTERY_ON_IDLE", "true")
    h = _Harness(tmp_path, monkeypatch)
    _green_run(h)
    (proof,) = h.proofs()
    assert _merged_section(proof.read_text(encoding="utf-8")) == [
        "- No merged pull request is recorded for this program."]


def test_timed_out_command_has_no_exit_status(tmp_path, monkeypatch):
    """P-EXEC: a command that timed out is named, with its exit status not recorded."""
    monkeypatch.setenv("BATTERY_DECLARED_COMMAND_RUNNER", "true")
    reset_config()
    _add_program(tmp_path, "slowcmd", "exit 0")
    events: list[tuple[str, dict]] = []

    def timed_out(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    def check(path):
        outcome = run_declared_command(path, "slowcmd", "--all", run=timed_out,
                                       emit=lambda kind, detail: events.append((kind, detail)))
        return outcome.exit_code is None

    result = run_scenario(Scenario(program_id="bat", scenario_id="uc-slow", theme="slow",
                                   check=check), checkout_path=tmp_path)
    assert result.status == "green"
    assert event_battery_declared_command_failed in [kind for kind, _ in events]
    text = render_proof(CompletionProof(
        program_id=_PID, date="2026-01-01", probe_id="p", sha="sha1", timestamp="t",
        outcome_ref="SUCCESS", declared_use_cases=["uc-slow"],
        scenario_rows=[ProofScenarioRow(scenario_id="uc-slow", status=result.status,
                                        detail=result.theme, commands=result.commands)]))
    assert _command_lines(text, "- uc-slow | green | slow") == [
        "  - command: slowcmd --all | exit status: not recorded"]
