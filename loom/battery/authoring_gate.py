"""Battery authoring gate: reject source-grep / token-pinning scenarios.

Behavior-not-text doctrine (program 3452da34 failure class): an authored battery
scenario MUST exercise the target checkout by executing an entrypoint — invoke its
CLI as a subprocess or import its app factory — and assert on observable output. A
scenario that instead globs the target's *.py/*.html files and pattern-matches their
CONTENTS as text, without running any entrypoint, pins on source tokens and passes as
soon as the token appears (never proving behavior). `scan_scenario_source` is a
bounded, deterministic AST detector for exactly that captured offender shape; the
consumer is loom/plan/battery_author.py's author gate.
"""

from __future__ import annotations

import ast
import shlex
from dataclasses import dataclass

_SOURCE_GLOB_METHODS = frozenset({"glob", "rglob"})
_SOURCE_EXTS = (".py", ".html")
_TEXT_READ_ATTRS = frozenset({"read_text"})


@dataclass(frozen=True)
class GateVerdict:
    """Typed authoring-gate outcome. `ok` is True when the scenario does not match the
    source-grep offender shape; `reason` explains a rejection (empty when ok).
    `missing` names declared programs the scenario never invokes (declared-commands gate
    only; empty otherwise)."""

    ok: bool
    reason: str
    missing: tuple[str, ...] = ()


def _is_source_glob(node: ast.AST) -> bool:
    """True for `<x>.glob("*.py")` / `<x>.rglob("*.html")` — a glob over target source
    or template files (Constant str arg ending .py/.html)."""
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in _SOURCE_GLOB_METHODS
        and any(
            isinstance(a, ast.Constant)
            and isinstance(a.value, str)
            and a.value.endswith(_SOURCE_EXTS)
            for a in node.args
        )
    )


def _is_text_read(node: ast.AST) -> bool:
    """True for a text read: `<x>.read_text(...)` or the builtin `open(...)`."""
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if isinstance(func, ast.Attribute) and func.attr in _TEXT_READ_ATTRS:
        return True
    return isinstance(func, ast.Name) and func.id == "open"


def _executes_entrypoint(node: ast.AST) -> bool:
    """True for any `subprocess.<attr>` access — the scenario runs the target's CLI as a
    subprocess (the executed-entrypoint exemption)."""
    return (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == "subprocess"
    )


def scan_scenario_source(source: str) -> GateVerdict:
    """Deterministic behavior-not-text gate over one scenario file's source. Rejects the
    captured source-grep offender shape: the module globs target *.py/*.html files AND
    reads their contents as text AND never executes a target entrypoint (no subprocess
    invocation). Mixed subprocess+grep, app-factory scenarios, and no-file-read
    scenarios all pass — the bound is pinned to the pure token-pinning shape. A source
    that does not parse is not this gate's concern (ok; the red-verify import handles
    broken modules)."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return GateVerdict(True, "")
    globs_source = reads_text = executes = False
    for node in ast.walk(tree):
        if _is_source_glob(node):
            globs_source = True
        if _is_text_read(node):
            reads_text = True
        if _executes_entrypoint(node):
            executes = True
    if globs_source and reads_text and not executes:
        return GateVerdict(
            False,
            "reads target *.py/*.html source as text (glob + read_text/open) without "
            "executing a target entrypoint (no subprocess invocation): token-pinning on "
            "source instead of asserting observable behavior",
        )
    return GateVerdict(True, "")


def normalize_declared_commands(value: object) -> object:
    """Deterministic boundary normalizer for AuthoredScenario.declared_commands: a bare
    string becomes a one-item list; each str item is shlex-split (strips quoting, collapses
    whitespace) and re-joined with single spaces; an argv list item is space-joined; empty
    items are dropped. None -> []. Any other shape is returned unchanged so pydantic
    rejects it (bounded re-ask). Unbalanced quotes raise ValueError -> ValidationError."""
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        return value
    out: list[object] = []
    for item in value:
        if isinstance(item, (list, tuple)):
            tokens = [str(t) for t in item]
        elif isinstance(item, str):
            tokens = shlex.split(item)
        else:
            out.append(item)
            continue
        if tokens:
            out.append(" ".join(tokens))
    return out


def declared_command_tokens(command: str) -> list[str]:
    """THE battery rule for splitting a recorded/declared command line: exact single-space
    split (declared_commands are normalized shlex-split + single-space joined at the
    boundary). Token 0 is the program name; the rest are its args."""
    return command.split(" ")


def scan_declared_programs(source: str, declared_commands: list[str]) -> GateVerdict:
    """Declared-commands gate: every declared command's program (first space-separated
    token, exact) MUST appear as a whole string literal (ast.Constant str, exact
    equality) in the scenario source. Comments are not in the AST, so a comment never
    satisfies it; a substring/f-string fragment never satisfies it. No declared command,
    or source that does not parse, is a refusal (cannot confirm)."""
    programs = list(dict.fromkeys(declared_command_tokens(c)[0] for c in declared_commands if c))
    if not programs:
        return GateVerdict(False, "no declared commands: the scenario declares no command "
                           "line it runs against the target")
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return GateVerdict(False, "scenario source does not parse: declared programs "
                           "cannot be confirmed", tuple(programs))
    literals = {n.value for n in ast.walk(tree)
                if isinstance(n, ast.Constant) and isinstance(n.value, str)}
    missing = tuple(p for p in programs if p not in literals)
    if missing:
        return GateVerdict(False, f"declared program(s) {list(missing)} never invoked: no "
                           "string literal in the scenario code equals the program name",
                           missing)
    return GateVerdict(True, "")
