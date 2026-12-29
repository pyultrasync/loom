"""Guard: every collected test carries a registered pytest marker, so no test is
invisible to CI's marker selection. Failure mode loom-5a616803: a test file with
no marker is silently dropped by ci.yml's `-m unit` selection and its coverage
vanishes with zero signal. SIMULATION.md: CI-marker-coverage collection guard.

Determined by AST-walking the tests/ tree — never by pytest collection or by
importing the product, which would run config loading under a mutated environment
(the route the drift gate refused on 2026-09-26). Reads ci.yml and the pyproject
markers registry read-only; mutates nothing and touches no product code.
"""

import ast
import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_REPO_ROOT = Path(__file__).resolve().parent.parent
_TESTS_DIR = _REPO_ROOT / "tests"
_CI_WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "ci.yml"
_PYPROJECT = _REPO_ROOT / "pyproject.toml"
_BOOL_KEYWORDS = frozenset({"and", "or", "not"})


def _registered_markers() -> frozenset[str]:
    """Marker names declared in pyproject's [tool.pytest.ini_options] markers list."""
    block = re.search(r"markers\s*=\s*\[(.*?)\]", _PYPROJECT.read_text(), re.DOTALL)
    assert block, "pyproject.toml has no [tool.pytest.ini_options] markers list"
    names = re.findall(r'"([A-Za-z_]\w*)\s*:', block.group(1))
    assert names, "no marker names parsed from the pyproject markers registry"
    return frozenset(names)


def _ci_selected_markers() -> frozenset[str]:
    """Marker names CI selects — from the `-m <expr>` of ci.yml's pytest invocation."""
    selected: set[str] = set()
    for line in _CI_WORKFLOW.read_text().splitlines():
        if "pytest" not in line or "-m" not in line:
            continue
        expr = re.search(r"-m\s+(.+)", line)
        if not expr:
            continue
        text = expr.group(1).strip().strip("'\"")
        selected |= {t for t in re.findall(r"[A-Za-z_]\w*", text) if t not in _BOOL_KEYWORDS}
    return frozenset(selected)


def _marker_name(node: ast.expr) -> str | None:
    """Return the marker name of a `pytest.mark.<name>` decorator/expr, else None."""
    node = node.func if isinstance(node, ast.Call) else node
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    parts.reverse()
    if len(parts) >= 3 and parts[-3:-1] == ["pytest", "mark"]:
        return parts[-1]
    return None


def _decorator_markers(node: ast.AST) -> set[str]:
    out: set[str] = set()
    for dec in getattr(node, "decorator_list", []):
        name = _marker_name(dec)
        if name:
            out.add(name)
    return out


def _module_markers(tree: ast.Module) -> set[str]:
    out: set[str] = set()
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        if not any(isinstance(t, ast.Name) and t.id == "pytestmark" for t in node.targets):
            continue
        value = node.value
        values = value.elts if isinstance(value, (ast.List, ast.Tuple)) else [value]
        for v in values:
            name = _marker_name(v)
            if name:
                out.add(name)
    return out


def _unmarked_tests(path: Path, registered: frozenset[str]) -> list[str]:
    tree = ast.parse(path.read_text())
    module = _module_markers(tree)
    rel = path.relative_to(_REPO_ROOT)
    offenders: list[str] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
            if not ((module | _decorator_markers(node)) & registered):
                offenders.append(f"{rel}::{node.name}")
        elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
            cls = _decorator_markers(node)
            for item in node.body:
                if (
                    isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and item.name.startswith("test")
                    and not ((module | cls | _decorator_markers(item)) & registered)
                ):
                    offenders.append(f"{rel}::{node.name}::{item.name}")
    return offenders


def test_ci_selection_is_a_subset_of_registered_markers() -> None:
    """CI must select by a registered marker, else the coverage guard is meaningless."""
    ci = _ci_selected_markers()
    registered = _registered_markers()
    assert ci, "ci.yml runs no `pytest -m <marker>` selection"
    assert ci <= registered, f"CI selects unregistered markers: {sorted(ci - registered)}"


def test_no_test_is_invisible_to_every_marker_selection() -> None:
    """Every test under tests/ carries a registered marker (unit=CI, integration=live)."""
    registered = _registered_markers()
    offenders: list[str] = []
    for path in sorted(_TESTS_DIR.rglob("test_*.py")):
        offenders.extend(_unmarked_tests(path, registered))
    assert not offenders, (
        "tests carrying no registered pytest marker are invisible to CI's `-m unit` "
        f"selection (loom-5a616803); mark each with the correct lane: {offenders}"
    )
