"""ship-prepush-battery-command-check (DARK, SHIP_PREPUSH_BATTERY_COMMANDS).

Before push, the ship stage's prepush gate also runs every recorded battery command
(``battery_declared_commands_recorded`` rows) of each use case this program node is the
LAST pending node advancing. Scope comes from typed rows only (issue_advances +
program_nodes status); commands come from the recorded-commands reader; the program is
split by the battery's own token rule and resolved by the battery's own resolver, then
executed through the ship stage's existing ``run_lint`` seam with no stdin and a time
limit. Anything the commands write is restored before ship; a write that cannot be
restored fails the gate loudly. Every skip, miss, timeout and unrestorable write emits
one typed ``ship_prepush_battery_*`` event carrying its reason.
"""

from __future__ import annotations

import hashlib
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlmodel import Session

from loom.battery.authoring_gate import declared_command_tokens
from loom.battery.command_runner import UNRESOLVED_EXIT_CODE, resolve_declared_program
from loom.config import config
from loom.core.events import (
    event_ship_prepush_battery_command_ran,
    event_ship_prepush_battery_command_timed_out,
    event_ship_prepush_battery_command_unresolved,
    event_ship_prepush_battery_skipped,
    event_ship_prepush_battery_tree_dirty,
)
from loom.plan.edges import get_issue_advances, list_program_issue_ids, list_program_nodes
from loom.plan.recorded_commands import read_recorded_commands
from loom.storage import Run, RunStatus
from loom.workspace.git import run_git

REASON_NOT_PROGRAM_RUN = "not_a_program_run"
REASON_NODE_ADVANCES_NOTHING = "node_advances_no_use_case"
REASON_OTHER_PENDING = "advanced_by_other_pending_node"
REASON_NO_COMMANDS = "no_recorded_commands_for_use_case"
_ABSENT = "<absent>"

Emit = Callable[[str, dict[str, Any]], None]


@dataclass(frozen=True)
class ScopedCommand:
    """One recorded battery command bound to the use case it was recorded for."""

    use_case_id: str
    command: str


def recorded_ledger_path() -> Path:
    """The ledger battery_author._default_emit appends the recorded rows to."""
    return Path(config().graph_checkpoint_path).parent / "events.jsonl"


def scope_commands(engine, emit: Emit, *, run_id: str, program_id: str | None,
                   program_slug: str, ledger_path: Path | None = None) -> list[ScopedCommand]:
    """Recorded commands of every use case this run's node advances and no OTHER
    not-done node also advances (i.e. this node is the last pending one). One typed
    skipped event per whole-node or per-use-case miss."""
    def _skip(use_case_id: str | None, reason: str, **extra: Any) -> None:
        emit(event_ship_prepush_battery_skipped,
             {"use_case_id": use_case_id, "reason": reason, **extra})

    if not program_id or program_slug == "":
        _skip(None, REASON_NOT_PROGRAM_RUN)
        return []
    with Session(engine) as session:
        run = session.get(Run, run_id)
        issue_id = run.plane_issue_id if run else None
        if not issue_id:
            _skip(None, REASON_NOT_PROGRAM_RUN)
            return []
        mine = get_issue_advances(session, program_id, issue_id)
        if not mine:
            _skip(None, REASON_NODE_ADVANCES_NOTHING, issue_id=issue_id)
            return []
        others = {i: get_issue_advances(session, program_id, i)
                  for i in list_program_issue_ids(session, program_id) if i != issue_id}
        done = {n.issue_id for n in list_program_nodes(session, program_id)
                if n.status == RunStatus.done.value}
    read = read_recorded_commands(program_slug, ledger_path or recorded_ledger_path())
    scoped: list[ScopedCommand] = []
    for uc in mine:
        pending = sorted(i for i, adv in others.items() if uc in adv and i not in done)
        if pending:
            _skip(uc, REASON_OTHER_PENDING, pending_nodes=pending)
            continue
        cmds = [] if read.skip_reason is not None else read.commands.get(uc, [])
        if not cmds:
            _skip(uc, REASON_NO_COMMANDS, read_skip_reason=read.skip_reason)
            continue
        scoped.extend(ScopedCommand(uc, c) for c in cmds)
    return scoped


def _dirty_paths(ws: str) -> tuple[set[str], set[str]]:
    tracked = {p for p in run_git(["-C", ws, "diff", "--name-only", "-z", "HEAD"])
               .stdout.split("\0") if p}
    untracked = {p for p in run_git(["-C", ws, "ls-files", "--others", "--exclude-standard",
                                     "-z"]).stdout.split("\0") if p}
    return tracked, untracked


def _digest(ws: str, rel: str) -> str | None:
    p = Path(ws) / rel
    return hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None


def snapshot(ws: str) -> dict[str, str | None]:
    """Every path differing from HEAD (tracked edits + untracked) -> its content digest."""
    tracked, untracked = _dirty_paths(ws)
    return {p: _digest(ws, p) for p in sorted(tracked | untracked)}


def restore(ws: str, before: dict[str, str | None]) -> list[str]:
    """Undo writes to paths that were clean in ``before``; return every path whose
    state still differs from ``before`` (exact path set + digest equality)."""
    tracked, untracked = _dirty_paths(ws)
    for p in sorted(tracked - set(before)):
        run_git(["-C", ws, "checkout", "HEAD", "--", p])
    for p in sorted(untracked - set(before)):
        (Path(ws) / p).unlink(missing_ok=True)
    after = snapshot(ws)
    return sorted(p for p in set(after) | set(before)
                  if after.get(p, _ABSENT) != before.get(p, _ABSENT))


def run_commands(run: Callable[..., tuple[int, str]], ws: str, commands: list[ScopedCommand],
                 *, emit: Emit, timeout_sec: float, round_: int,
                 tainted: set[str] | None = None) -> tuple[int, str]:
    """Run each scoped command through the ``run`` seam; return (first failing code,
    combined failure output) or (0, "") when every command exits 0 and the tree is
    restored. ``tainted`` (shared across one gate call's rounds) keeps an unrestorable
    path red in every later round: a later round re-snapshots the already-dirty tree,
    so without it the command's write would pass and be committed by the repair."""
    tainted = set() if tainted is None else tainted
    before = snapshot(ws)
    failures: list[str] = []
    first_code = 0
    try:
        for sc in commands:
            uc, command = sc.use_case_id, sc.command
            tokens = declared_command_tokens(command)
            res = resolve_declared_program(Path(ws), tokens[0], *tokens[1:])
            if res.argv is None:
                emit(event_ship_prepush_battery_command_unresolved,
                     {"use_case_id": uc, "command": command, "searched": list(res.searched),
                      "reason": res.reason, "round": round_})
                failures.append(f"[{uc}] {command}: exit {UNRESOLVED_EXIT_CODE} unresolved "
                                f"({res.reason}); searched: " + "; ".join(res.searched))
                first_code = first_code or UNRESOLVED_EXIT_CODE
                continue
            argv = list(res.argv)
            try:
                code, output = run(argv, ws, timeout_sec=timeout_sec)
            except subprocess.TimeoutExpired as exc:
                out = exc.output if isinstance(exc.output, str) else ""
                emit(event_ship_prepush_battery_command_timed_out,
                     {"use_case_id": uc, "command": command, "argv": argv,
                      "timeout_sec": timeout_sec, "output": out, "round": round_})
                failures.append(f"[{uc}] {command}: timeout after {timeout_sec}s\n{out}")
                first_code = first_code or 1
                continue
            emit(event_ship_prepush_battery_command_ran,
                 {"use_case_id": uc, "command": command, "argv": argv, "exit_code": code,
                  "output": output, "round": round_})
            if code != 0:
                failures.append(f"[{uc}] {command}: exit {code}\n{output}")
                first_code = first_code or code
    finally:
        residual = restore(ws, before)
    tainted.update(residual)
    if tainted:
        paths = sorted(tainted)
        emit(event_ship_prepush_battery_tree_dirty, {"paths": paths, "round": round_})
        failures.append("battery command writes could not be restored: " + ", ".join(paths))
        first_code = first_code or 1
    if not failures:
        return 0, ""
    return first_code, "Recorded battery commands failed before push:\n" + "\n\n".join(failures)
