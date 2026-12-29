"""battery-declared-command-runner (DARK, BATTERY_DECLARED_COMMAND_RUNNER).

Runs a battery scenario's declared program inside the checkout under test, resolving it
checkout-first in a fixed order: ``.venv/bin/<p>`` -> ``bin/<p>`` -> ``scripts/<p>`` ->
a main-guarded ``<p>.py`` -> ``<p>/__main__.py`` (the last two via the checkout's own
``.venv/bin/python``). Host PATH, ``shutil.which`` and ``sys.executable`` are never
consulted. Every miss, failure and refusal emits one typed event carrying its reason, and
the result is the existing ``ScenarioOutcome`` command-evidence shape.
BATTERY_DECLARED_COMMAND_WITHHELD_ENV (DARK) runs the resolved program with transports.build_withheld_env() instead of the server env.
AGENT_SANDBOX (DARK) probes the runtime then runs the resolved argv through check_sandbox.run_check (one sandboxed_check_ran per call).
"""

from __future__ import annotations

import ast
import os
import shlex
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

from loom.battery.scenario import (
    AttributedCheckout,
    BatteryCommandContext,
    ScenarioOutcome,
    note_command_run,
)
from loom.config import config
from loom.core.check_sandbox import run_check
from loom.core.events import (
    EventLedger,
    event_battery_declared_command_env_withheld,
    event_battery_declared_command_failed,
    event_battery_declared_command_no_program_context,
    event_battery_declared_command_ran,
    event_battery_declared_command_runner_disabled,
    event_battery_declared_command_unresolved,
)
from loom.core.transports import _probe_sandbox, build_withheld_env
from loom.workspace.env_provision import env_present

RUN_TIMEOUT_SEC = 60.0
SANDBOX_LABEL = "battery_declared_command"
UNRESOLVED_EXIT_CODE = 127
REASON_NOT_FOUND = "not_found"
REASON_NO_INTERPRETER = "no_checkout_interpreter"
REASON_SWITCH_OFF = "switch_off"
REASON_TIMEOUT = "timeout"
REASON_OS_ERROR = "os_error"
REASON_NO_PROGRAM_CONTEXT = "no_program_context"
DISABLED_OUTPUT = "declared command runner disabled: BATTERY_DECLARED_COMMAND_RUNNER is off"


@dataclass(frozen=True)
class Resolution:
    """Where a declared program resolved, or every location searched on a miss."""

    argv: tuple[str, ...] | None
    kind: str  # "env_script" | "checkout_script" | "module" | "package" | "" on a miss
    searched: tuple[str, ...]
    reason: str  # "" when resolved


def _has_main_guard(source: str) -> bool:
    """True iff a top-level ``if __name__ == "__main__":`` (either order) exists.

    Decided statically from the AST; the module is never executed."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return False
    for node in tree.body:
        if not isinstance(node, ast.If) or not isinstance(node.test, ast.Compare):
            continue
        test = node.test
        if len(test.ops) != 1 or not isinstance(test.ops[0], ast.Eq):
            continue
        pair = (test.left, test.comparators[0])
        names = [n for n in pair if isinstance(n, ast.Name) and n.id == "__name__"]
        consts = [c for c in pair if isinstance(c, ast.Constant) and c.value == "__main__"]
        if len(names) == 1 and len(consts) == 1:
            return True
    return False


def _is_exec(p: Path) -> bool:
    return p.is_file() and os.access(p, os.X_OK)


def resolve_declared_program(checkout_path: Path, program: str, *args: str) -> Resolution:
    """Resolve ``program`` inside the checkout only, in the fixed order (first runnable wins)."""
    root = Path(checkout_path)
    interp = root / ".venv" / "bin" / "python"
    searched: list[str] = []
    reason = REASON_NOT_FOUND

    scripts = (
        ("env_scripts", root / ".venv" / "bin" / program, "env_script"),
        ("checkout_scripts", root / "bin" / program, "checkout_script"),
        ("checkout_scripts", root / "scripts" / program, "checkout_script"),
    )
    for label, path, kind in scripts:
        if _is_exec(path):
            searched.append(f"{label}: {path} (resolved)")
            return Resolution((str(path), *args), kind, tuple(searched), "")
        verdict = "not_executable" if path.is_file() else "absent"
        searched.append(f"{label}: {path} ({verdict})")

    module_path = root / f"{program}.py"
    package_path = root / program / "__main__.py"
    for label, path, kind in (("module", module_path, "module"),
                              ("package", package_path, "package")):
        if not program.isidentifier():
            searched.append(f"{label}: {path} (not_an_identifier)")
            continue
        if not path.is_file():
            searched.append(f"{label}: {path} (absent)")
            continue
        if kind == "module" and not _has_main_guard(path.read_text(encoding="utf-8")):
            searched.append(f"{label}: {path} (no_main_guard)")
            continue
        if not env_present(root / ".venv"):
            searched.append(f"{label}: {path} (no_checkout_interpreter)")
            searched.append(f"checkout_interpreter: {interp} (absent)")
            reason = REASON_NO_INTERPRETER
            continue
        searched.append(f"{label}: {path} (resolved)")
        return Resolution((str(interp), "-m", program, *args), kind, tuple(searched), "")

    return Resolution(None, "", tuple(searched), reason)


def _default_emit(kind: str, detail: dict[str, Any], *,
                  context: BatteryCommandContext | None) -> None:
    EventLedger(Path(config().graph_checkpoint_path).parent / "events.jsonl").append(
        kind=kind, run_id=context.program_id if context is not None else "",
        plan_slug=context.program_slug if context is not None else None, detail=detail)


def run_declared_command(
    checkout_path: Path,
    program: str,
    *args: str,
    run: Callable[..., Any] = subprocess.run,
    emit: Callable[[str, dict[str, Any]], None] | None = None,
    timeout_sec: float = RUN_TIMEOUT_SEC,
) -> ScenarioOutcome:
    """Run a declared program checkout-first and return its command evidence.

    Switch off -> typed refusal, nothing resolved and ``run`` never called."""
    context = (checkout_path.context if isinstance(checkout_path, AttributedCheckout)
               else None)
    emit = emit or partial(_default_emit, context=context)
    checkout = str(checkout_path)
    base: dict[str, Any] = {"command": program, "checkout": checkout}
    if context is not None:
        base.update(program_id=context.program_id, program_slug=context.program_slug)
    else:
        emit(event_battery_declared_command_no_program_context,
             {**base, "reason": REASON_NO_PROGRAM_CONTEXT})
    if not config().battery_declared_command_runner:
        emit(event_battery_declared_command_runner_disabled,
             {**base, "reason": REASON_SWITCH_OFF})
        return ScenarioOutcome(passed=False, exit_code=None, output=DISABLED_OUTPUT)

    res = resolve_declared_program(checkout_path, program, *args)
    if res.argv is None:
        emit(event_battery_declared_command_unresolved,
             {**base, "searched": list(res.searched), "reason": res.reason})
        return ScenarioOutcome(
            passed=False, exit_code=UNRESOLVED_EXIT_CODE,
            output=f"declared command unresolved: {program} ({res.reason}); searched: "
            + "; ".join(res.searched))

    argv = list(res.argv)
    env_kw: dict[str, Any] = {}
    if config().battery_declared_command_withheld_env:
        env_kw["env"] = build_withheld_env()
        emit(event_battery_declared_command_env_withheld,
             {**base, "kept": sorted(env_kw["env"])})
    cfg = config()
    if cfg.agent_sandbox:
        _probe_sandbox(cfg, run, emit)
        run = partial(run_check, checkout=checkout, label=SANDBOX_LABEL, cfg=cfg, run=run,
                      emit=emit)
    command = shlex.join([program, *args])
    try:
        proc = run(argv, cwd=checkout, capture_output=True, text=True,
                   timeout=timeout_sec, check=False, **env_kw)
    except subprocess.TimeoutExpired as exc:
        note_command_run(command, None)
        return _failed(emit, base, argv, REASON_TIMEOUT, exc)
    except OSError as exc:
        note_command_run(command, None)
        return _failed(emit, base, argv, REASON_OS_ERROR, exc)

    emit(event_battery_declared_command_ran,
         {**base, "kind": res.kind, "argv": argv, "exit_code": proc.returncode})
    note_command_run(command, proc.returncode)
    return ScenarioOutcome(passed=proc.returncode == 0, exit_code=proc.returncode,
                           output=(proc.stdout or "") + (proc.stderr or ""))


def _failed(emit: Callable[[str, dict[str, Any]], None], base: dict[str, Any],
            argv: list[str], reason: str, exc: BaseException) -> ScenarioOutcome:
    emit(event_battery_declared_command_failed, {**base, "argv": argv, "reason": reason})
    return ScenarioOutcome(
        passed=False, exit_code=None,
        output=f"declared command failed to run: {base['command']}: {exc!r}")
