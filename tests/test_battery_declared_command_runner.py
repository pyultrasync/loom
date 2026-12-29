"""battery-declared-command-runner (DARK, BATTERY_DECLARED_COMMAND_RUNNER).

Hermetic acceptance surface for loom.battery.command_runner: checkout-first
resolution order, every typed miss/failure event, the host-PATH exclusion and the
switch-off refusal. SIMULATION scenario 5 (planner substrate) / E14.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
from pathlib import Path

import pytest

from loom.battery.authoring_gate import scan_declared_programs
from loom.battery.command_runner import (
    DISABLED_OUTPUT,
    UNRESOLVED_EXIT_CODE,
    _has_main_guard,
    run_declared_command,
)
from loom.battery.scenario import run_scenario
from loom.config import Config, reset_config
from loom.core.events import (
    event_battery_declared_command_failed,
    event_battery_declared_command_no_program_context,
    event_battery_declared_command_ran,
    event_battery_declared_command_runner_disabled,
    event_battery_declared_command_unresolved,
)
from loom.plan.battery_author import (
    _DECLARED_RUNNER_INSTRUCTION,
    _author_prompt,
    _load_scenario,
)
from loom.plan.contracts import UseCase

pytestmark = pytest.mark.unit

_FIXTURES = Path(__file__).parent / "fixtures" / "greeter_r4"

GREET_SRC = '''import sys


def main(argv):
    shout = "--shout" in argv
    name = [a for a in argv if a != "--shout"][0]
    msg = f"Hello, {name}!"
    print(msg.upper() if shout else msg)


if __name__ == "__main__":
    main(sys.argv[1:])
'''

RUNNER_SCENARIO_SRC = '''from loom.battery.command_runner import run_declared_command
from loom.battery.scenario import Scenario, ScenarioOutcome


def _check(path):
    out = run_declared_command(path, "greet", "Ada")
    return ScenarioOutcome(
        passed=out.exit_code == 0 and out.output.strip() == "Hello, Ada!",
        exit_code=out.exit_code,
        output=out.output,
    )


SCENARIO = Scenario(
    program_id="eval-greeter-cli",
    scenario_id="uc-greet-default",
    theme="greet CLI prints a default greeting for a given name",
    check=_check,
)
'''


def _switch(monkeypatch, tmp_path, value: str):
    monkeypatch.setenv("BATTERY_DECLARED_COMMAND_RUNNER", value)
    monkeypatch.setenv("BATTERY_AUTHOR_REPORT_COMMAND_EVIDENCE", "false")
    monkeypatch.setenv("BATTERY_DECLARED_COMMANDS_GATE", "false")
    monkeypatch.setenv("BATTERY_BINDING_DROP_PHANTOM_NAME", "false")
    monkeypatch.setenv("BATTERY_DECLARED_COMMAND_WITHHELD_ENV", "false")
    # The default emit (scenario files call the runner without emit=) lands in tmp.
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "checkpoints.sqlite"))
    reset_config()


@pytest.fixture
def switch_on(monkeypatch, tmp_path):
    _switch(monkeypatch, tmp_path, "true")
    yield
    reset_config()


@pytest.fixture
def switch_off(monkeypatch, tmp_path):
    _switch(monkeypatch, tmp_path, "false")
    yield
    reset_config()


@pytest.fixture
def spy():
    events: list[tuple[str, dict]] = []

    def emit(kind, detail):
        if kind != event_battery_declared_command_no_program_context:
            events.append((kind, detail))

    emit.events = events
    return emit


def _seed(tmp_path: Path) -> Path:
    root = tmp_path / "checkout"
    root.mkdir()
    (root / "pyproject.toml").write_text('[project]\nname = "greeter"\n')
    return root


def _with_env(root: Path) -> None:
    (root / ".venv" / "bin").mkdir(parents=True)
    os.symlink(sys.executable, root / ".venv" / "bin" / "python")


def _runner_scenario(tmp_path: Path) -> Path:
    path = tmp_path / "scenario_01_uc-greet-default.py"
    path.write_text(RUNNER_SCENARIO_SRC)
    return path


def _never_run(*_a, **_k):
    raise AssertionError("run must not be called")


def test_switch_default_on(monkeypatch):
    """SIMULATION scenario 5 (planner substrate) / E14: unset or blank reads on; an explicit
    false/0/no/off reads off."""
    try:
        monkeypatch.delenv("BATTERY_DECLARED_COMMAND_RUNNER", raising=False)
        assert Config().battery_declared_command_runner is True
        for raw, want in (("", True), ("true", True), ("false", False), ("0", False),
                          ("no", False), ("off", False), (" OFF ", False)):
            monkeypatch.setenv("BATTERY_DECLARED_COMMAND_RUNNER", raw)
            assert Config().battery_declared_command_runner is want, raw
    finally:
        reset_config()


def test_unset_runs_declared_command(monkeypatch, tmp_path, spy):
    """SIMULATION scenario 5 (planner substrate) / E14: with the knob unset the runner
    runs a harmless checkout-local module and emits battery_declared_command_ran."""
    _switch(monkeypatch, tmp_path, "true")
    monkeypatch.delenv("BATTERY_DECLARED_COMMAND_RUNNER", raising=False)
    reset_config()
    try:
        root = _seed(tmp_path)
        (root / "greet.py").write_text(GREET_SRC)
        _with_env(root)
        out = run_declared_command(root, "greet", "Ada", emit=spy)
    finally:
        reset_config()
    assert out.exit_code == 0 and out.passed
    assert out.output.strip() == "Hello, Ada!"
    assert [k for k, _ in spy.events] == [event_battery_declared_command_ran]


def test_green_module_both_commands(switch_on, tmp_path, spy):
    """SIMULATION scenario 5 (planner substrate) / E14: a main-guarded module runs via
    the checkout interpreter for both declared commands."""
    root = _seed(tmp_path)
    (root / "greet.py").write_text(GREET_SRC)
    _with_env(root)
    out = run_declared_command(root, "greet", "Ada", emit=spy)
    assert out.exit_code == 0 and out.passed
    assert out.output.strip() == "Hello, Ada!"
    loud = run_declared_command(root, "greet", "Ada", "--shout", emit=spy)
    assert loud.exit_code == 0
    assert loud.output.strip() == "HELLO, ADA!"
    ran = [d for k, d in spy.events if k == event_battery_declared_command_ran]
    assert len(ran) == 2 and len(spy.events) == 2
    assert all(d["kind"] == "module" for d in ran)


def test_scenario_via_runner_green_and_gate_passes(switch_on, tmp_path):
    """SIMULATION scenario 5 (planner substrate) / E14: a runner-style scenario is green
    and satisfies the existing declared-commands literal gate unchanged."""
    root = _seed(tmp_path)
    (root / "greet.py").write_text(GREET_SRC)
    _with_env(root)
    path = _runner_scenario(tmp_path)
    result = run_scenario(_load_scenario(path), checkout_path=root)
    assert result.status == "green"
    verdict = scan_declared_programs(path.read_text(), ["greet Ada", "greet Ada --shout"])
    assert verdict.ok is True


def test_bare_seed_red_names_all_locations(switch_on, tmp_path, spy):
    """SIMULATION scenario 5 (planner substrate) / E14: a bare seed is a typed
    not_found miss naming every searched location in order."""
    root = _seed(tmp_path)
    out = run_declared_command(root, "greet", "Ada", run=_never_run, emit=spy)
    assert out.exit_code == UNRESOLVED_EXIT_CODE == 127
    assert not out.passed
    assert len(spy.events) == 1
    kind, detail = spy.events[0]
    assert kind == event_battery_declared_command_unresolved
    assert detail["reason"] == "not_found"
    searched = detail["searched"]
    prefixes = ["env_scripts: ", "checkout_scripts: ", "checkout_scripts: ",
                "module: ", "package: "]
    assert len(searched) == len(prefixes)
    for entry, prefix in zip(searched, prefixes, strict=True):
        assert entry.startswith(prefix)
        assert entry.endswith("(absent)")
    assert str(root / "bin" / "greet") in searched[1]
    assert str(root / "scripts" / "greet") in searched[2]
    result = run_scenario(_load_scenario(_runner_scenario(tmp_path)), checkout_path=root)
    assert result.status == "red"
    assert "searched: " in result.output


def test_module_without_main_guard_red(switch_on, tmp_path, spy):
    """SIMULATION scenario 5 (planner substrate) / E14: an unguarded module and a
    package without __main__.py are both typed misses."""
    root = _seed(tmp_path)
    _with_env(root)
    (root / "greet.py").write_text("print('Hello')\n")
    out = run_declared_command(root, "greet", "Ada", run=_never_run, emit=spy)
    assert not out.passed and out.exit_code == 127
    kind, detail = spy.events[-1]
    assert kind == event_battery_declared_command_unresolved
    assert any(e.startswith("module: ") and e.endswith("(no_main_guard)")
               for e in detail["searched"])

    (root / "greet.py").unlink()
    (root / "greet").mkdir()
    (root / "greet" / "__init__.py").write_text("")
    out = run_declared_command(root, "greet", "Ada", run=_never_run, emit=spy)
    assert not out.passed and out.exit_code == 127
    kind, detail = spy.events[-1]
    assert kind == event_battery_declared_command_unresolved
    assert f"package: {root / 'greet' / '__main__.py'} (absent)" in detail["searched"]
    assert len(spy.events) == 2


def test_no_checkout_interpreter_is_typed_miss(switch_on, tmp_path, spy):
    """SIMULATION scenario 5 (planner substrate) / E14: a runnable module with no
    checkout .venv is a typed no_checkout_interpreter miss — never sys.executable."""
    root = _seed(tmp_path)
    (root / "greet.py").write_text(GREET_SRC)
    calls: list = []

    def run(*a, **k):
        calls.append((a, k))

    out = run_declared_command(root, "greet", "Ada", run=run, emit=spy)
    assert calls == []
    assert out.exit_code == 127
    kind, detail = spy.events[0]
    assert kind == event_battery_declared_command_unresolved
    assert detail["reason"] == "no_checkout_interpreter"
    assert any(e.startswith("checkout_interpreter: ") for e in detail["searched"])
    assert "no_checkout_interpreter" in out.output


def test_host_path_never_consulted(switch_on, tmp_path, spy, monkeypatch):
    """SIMULATION scenario 5 (planner substrate) / E14: a greet on host PATH is never
    found — resolution is checkout-only."""
    root = _seed(tmp_path)
    hostbin = tmp_path / "hostbin"
    hostbin.mkdir()
    greet = hostbin / "greet"
    greet.write_text("#!/bin/sh\necho Hello, Ada!\n")
    greet.chmod(0o755)
    monkeypatch.setenv("PATH", f"{hostbin}{os.pathsep}" + os.environ["PATH"])
    out = run_declared_command(root, "greet", "Ada", run=_never_run, emit=spy)
    assert out.exit_code == 127
    _, detail = spy.events[0]
    assert not any(str(hostbin) in e for e in detail["searched"])


def test_env_script_wins_first(switch_on, tmp_path, spy):
    """SIMULATION scenario 5 (planner substrate) / E14: .venv/bin/<p> wins over a
    main-guarded module."""
    root = _seed(tmp_path)
    (root / "greet.py").write_text(GREET_SRC)
    _with_env(root)
    script = root / ".venv" / "bin" / "greet"
    script.write_text("#!/bin/sh\necho from-env-script\n")
    script.chmod(0o755)
    out = run_declared_command(root, "greet", "Ada", emit=spy)
    assert out.exit_code == 0
    assert out.output.strip() == "from-env-script"
    kind, detail = spy.events[0]
    assert kind == event_battery_declared_command_ran
    assert detail["kind"] == "env_script"
    assert detail["argv"] == [str(script), "Ada"]


def test_timeout_and_oserror_emit_failed(switch_on, tmp_path, spy):
    """SIMULATION scenario 5 (planner substrate) / E14: a timeout and an OSError each
    emit one typed failed event with its reason."""
    root = _seed(tmp_path)
    (root / "greet.py").write_text(GREET_SRC)
    _with_env(root)

    def timeout_run(argv, **_k):
        raise subprocess.TimeoutExpired(argv, 60)

    def oserror_run(_argv, **_k):
        raise OSError("exec format error")

    out = run_declared_command(root, "greet", "Ada", run=timeout_run, emit=spy)
    assert not out.passed and out.exit_code is None
    assert out.output.startswith("declared command failed to run: greet: ")
    out = run_declared_command(root, "greet", "Ada", run=oserror_run, emit=spy)
    assert not out.passed and out.exit_code is None
    assert [k for k, _ in spy.events] == [event_battery_declared_command_failed] * 2
    assert [d["reason"] for _, d in spy.events] == ["timeout", "os_error"]


def test_switch_off_runner_unreachable(switch_off, tmp_path, spy):
    """SIMULATION scenario 5 (planner substrate) / E14: switch off refuses with a typed
    event and never calls run."""
    root = _seed(tmp_path)
    (root / "greet.py").write_text(GREET_SRC)
    _with_env(root)
    count = 0

    def run(*_a, **_k):
        nonlocal count
        count += 1

    out = run_declared_command(root, "greet", "Ada", run=run, emit=spy)
    assert out.output == DISABLED_OUTPUT
    assert out.exit_code is None and not out.passed
    assert count == 0
    assert len(spy.events) == 1
    kind, detail = spy.events[0]
    assert kind == event_battery_declared_command_runner_disabled
    assert detail["reason"] == "switch_off"


def test_switch_off_existing_search_unchanged(switch_off, tmp_path, monkeypatch):
    """SIMULATION scenario 5 (planner substrate) / E14: with the switch off the existing
    authored-scenario search path is unchanged."""
    root = _seed(tmp_path)
    empty = tmp_path / "emptybin"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    scenario = _load_scenario(_FIXTURES / "scenario_01_uc-greet-default.py")
    result = run_scenario(scenario, checkout_path=root)
    assert result.status == "red"
    assert result.exit_code == 127
    assert result.output == (
        "command not found: greet (searched checkout, bin, scripts, .venv/bin and PATH)")


def test_main_guard_reversed_order():
    """SIMULATION scenario 5 (planner substrate) / E14: the AST guard check accepts the
    reversed comparison and rejects a guard nested inside a def."""
    assert _has_main_guard('if "__main__" == __name__:\n    pass\n')
    assert _has_main_guard('if __name__ == "__main__":\n    pass\n')
    assert not _has_main_guard('def f():\n    if __name__ == "__main__":\n        pass\n')
    assert not _has_main_guard("def broken(:\n")


_SWITCH_OFF_PROMPT_SHA256 = "28ddcb2b6604c7360177628052139b1b55d27d6aab95bfb38fe5be6f70de32c5"


def _greet_use_case() -> UseCase:
    return UseCase(id="uc-greet-default", actor="user", scenario="run greet Ada",
                   expected_outcome="prints Hello, Ada!")


def test_prompt_switch_on_exact_instruction(switch_on):
    """SIMULATION scenario 5 (planner substrate) / E14: switch on appends the exact
    runner instruction naming the real runner interface."""
    assert _DECLARED_RUNNER_INSTRUCTION == (
        "\n\nDECLARED COMMAND RUNNER \u2014 run every declared command ONLY through loom's "
        "runner: `from loom.battery.command_runner import run_declared_command` then "
        "`run_declared_command(path, \"<program>\", \"<arg>\", ...)` with the program name "
        "and each argument as separate string literals (e.g. run_declared_command(path, "
        "\"greet\", \"Ada\")). It resolves the program inside the checkout only and returns "
        "a ScenarioOutcome whose exit_code and output you assert on; never search for the "
        "program with shutil.which or the host PATH."
    )
    p = _author_prompt(_greet_use_case(), program_id="eval-greeter-cli",
                       entrypoints=frozenset())
    assert p["system_brief"].endswith(_DECLARED_RUNNER_INSTRUCTION)


def test_prompt_switch_off_byte_identical(switch_off):
    """SIMULATION scenario 5 (planner substrate) / E14: switch off renders the author
    prompt byte-identical to the capture pinned at HEAD c85002d (len 1869)."""
    p = _author_prompt(_greet_use_case(), program_id="eval-greeter-cli",
                       entrypoints=frozenset())
    rendered = p["system_brief"] + "\x00" + p["user_payload"]
    assert hashlib.sha256(rendered.encode()).hexdigest() == _SWITCH_OFF_PROMPT_SHA256
    assert "DECLARED COMMAND RUNNER" not in p["system_brief"]
