"""Meta-invariant: graph_main.main's evidence-gated terminal is the ONLY
production-reachable writer of RunStatus.done to the runs table.

SIMULATION: E1 done-requires-evidence lineage (runs 0e6ab325 / f63fda68 resolved
done with zero evidence). Pins the RunStatus.done write-site set so any future
second writer fails the suite instead of silently minting done runs.

Grep evidence (carried in the PR description):
    $ grep -rn 'RunStatus.done' loom --include='*.py'
    loom/core/graph_main.py:348: _write_run(deps, run_id, status=RunStatus.done, clear_gate=True)
    ... every OTHER hit is a read (rerun_bindings.py:83 `== RunStatus.done.value`,
    core/gc.py:46 frozenset, ui/feed.py:128 / ui/dag_panel.py:60 / server/ui.py:41
    render maps, plan/execute_bindings.py:26 frozenset) or a program_nodes
    observability write (plan/executor.py:187 `_stamp_node(..., RunStatus.done)`,
    which writes status.value to program_nodes, never the runs table).

Hermetic: pure AST scan of the loom package source; no network, no DB.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

import loom

pytestmark = pytest.mark.unit

# (relpath, enclosing-function) of every source site that WRITES RunStatus.done.
# The sole production-reachable member is graph_main.main's evidence-gated terminal
# write (`_write_run(..., status=RunStatus.done, ...)` reached only after
# `if not _completion_has_evidence(...)` returns). To add a legitimate new writer,
# add its (path, func) here in a reviewed one-line change.
EXPECTED_DONE_WRITERS = frozenset({("loom/core/graph_main.py", "main")})

_PKG_ROOT = Path(loom.__file__).resolve().parent
_REPO_ROOT = _PKG_ROOT.parent


def _is_runstatus_done(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "done"
        and isinstance(node.value, ast.Name)
        and node.value.id == "RunStatus"
    )


class _DoneWriteScanner(ast.NodeVisitor):
    """Collect (relpath, func) for every write of RunStatus.done: an assignment to a
    `.status` attribute, or a `status=RunStatus.done` call keyword."""

    def __init__(self, relpath: str) -> None:
        self.relpath = relpath
        self._fn_stack: list[str] = []
        self.sites: list[tuple[str, str]] = []

    def _fn(self) -> str:
        return self._fn_stack[-1] if self._fn_stack else "<module>"

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._fn_stack.append(node.name)
        self.generic_visit(node)
        self._fn_stack.pop()

    visit_AsyncFunctionDef = visit_FunctionDef  # type: ignore[assignment]

    def visit_Assign(self, node: ast.Assign) -> None:
        if _is_runstatus_done(node.value) and any(
            isinstance(t, ast.Attribute) and t.attr == "status" for t in node.targets
        ):
            self.sites.append((self.relpath, self._fn()))
        self.generic_visit(node)

    def visit_keyword(self, node: ast.keyword) -> None:
        if node.arg == "status" and _is_runstatus_done(node.value):
            self.sites.append((self.relpath, self._fn()))
        self.generic_visit(node)


def _scan_done_writers() -> set[tuple[str, str]]:
    sites: set[tuple[str, str]] = set()
    for path in sorted(_PKG_ROOT.rglob("*.py")):
        relpath = path.relative_to(_REPO_ROOT).as_posix()
        scanner = _DoneWriteScanner(relpath)
        scanner.visit(ast.parse(path.read_text(encoding="utf-8")))
        sites.update(scanner.sites)
    return sites


@pytest.mark.slow
def test_runstatus_done_write_sites_are_pinned() -> None:
    """The set of RunStatus.done write-sites in the loom package equals the pinned
    expected set; a new/moved production writer fails here until the reviewed
    one-line EXPECTED_DONE_WRITERS update lands."""
    assert _scan_done_writers() == set(EXPECTED_DONE_WRITERS)


@pytest.mark.slow
def test_sole_production_done_writer_is_graph_main_terminal() -> None:
    """Exactly one production writer, and it is graph_main.main."""
    assert EXPECTED_DONE_WRITERS == frozenset({("loom/core/graph_main.py", "main")})
    assert len(_scan_done_writers()) == 1


def test_graph_main_done_write_is_evidence_gated() -> None:
    """The sole done write is dominated by the _completion_has_evidence gate: the
    write appears strictly after the gate check in main()."""
    src = (_PKG_ROOT / "core" / "graph_main.py").read_text(encoding="utf-8")
    assert src.index("if not _completion_has_evidence(") < src.index("status=RunStatus.done")
