"""AST-based wiring census (wiring-census-module).

Pure, deterministic evidence engine for the built-but-unwired failure class:
given a diff's new/changed python files, classify each newly introduced
non-test public symbol as WIRED (its module is reachable from a production
entrypoint through non-test import/from-import edges) or ORPHAN.

Import edges come ONLY from ``ast.parse`` over ``Import``/``ImportFrom`` nodes
— never regex, never importlib/string detection. Reachability is coarse at
MODULE granularity on purpose: a symbol is WIRED when its module is reachable
(the safe direction — a false 'wired' never blocks a ship; a false 'orphan'
would). Consumed by the wave wiring gate (``loom.core.graph._wiring_refusal``).

Candidates are the symbols the diff ADDED (run 75cd5e59: a file that gained one
line was censused on every pre-existing top-level symbol it carried): when the
caller supplies ``base_sources`` (the base-sha source of each changed file, or
None for a file created by the diff) only head symbols absent at base are
candidates. A candidate is also WIRED when the diff's ADDED lines in any
NON-test python file reference it by name outside its own definition —
registration calls (``cli.add_command(contract)``), an import of the symbol,
a table entry, any explicit ``Name``/``Attribute`` reference — or when its
definition carries an attribute-style registration decorator
(``@cli.command()``, ``@router.get(...)``). References from ``tests/`` never
count (PR #378: four test callers, zero production callers, shipped unwired).
"""
from __future__ import annotations

import ast
from collections import deque
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

# Pinned loom production entrypoints (risk-note 1): the modules a real run
# starts from. Tests override via the ``entrypoints`` argument.
DEFAULT_ENTRYPOINTS: tuple[str, ...] = (
    "loom/server/app.py",
    "loom/core/graph_main.py",
    "loom/runner/runner.py",
    "loom/plan/__main__.py",
    "loom/gate2/__main__.py",
    "loom/battery/__main__.py",
)


class WiringCensusError(RuntimeError):
    """A diff file could not be read or parsed. Raised loud (never silently
    passed) so an unparseable/deleted diff file fails the census, not a ship."""


@dataclass(frozen=True)
class SymbolVerdict:
    module: str   # repo-relative posix path of the new module
    symbol: str   # public symbol name
    wired: bool


@dataclass(frozen=True)
class WiringCensus:
    verdicts: tuple[SymbolVerdict, ...]

    @property
    def orphans(self) -> tuple[SymbolVerdict, ...]:
        return tuple(v for v in self.verdicts if not v.wired)


def _rel(path: str | Path) -> str:
    return Path(path).as_posix()


def _is_test(rel: str) -> bool:
    parts = Path(rel).parts
    return "tests" in parts or parts[-1].startswith("test_")


def _parse(abs_path: Path, rel: str) -> ast.Module:
    try:
        source = abs_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise WiringCensusError(f"cannot read diff file {rel}: {exc}") from exc
    try:
        return ast.parse(source)
    except SyntaxError as exc:
        raise WiringCensusError(f"cannot parse diff file {rel}: {exc}") from exc


def _dunder_all(tree: ast.Module) -> list[str] | None:
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name) and tgt.id == "__all__" and isinstance(
                    node.value, (ast.List, ast.Tuple)
                ):
                    return [
                        el.value
                        for el in node.value.elts
                        if isinstance(el, ast.Constant) and isinstance(el.value, str)
                    ]
    return None


def _public_symbols(tree: ast.Module) -> list[str]:
    """Module-level public symbols: names in a literal ``__all__`` if present,
    else non-underscore module-level defs/classes/name assignments (in source
    order — deterministic)."""
    explicit = _dunder_all(tree)
    if explicit is not None:
        return explicit
    exported: list[str] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if not node.name.startswith("_"):
                exported.append(node.name)
        elif isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name) and not tgt.id.startswith("_"):
                    exported.append(tgt.id)
    return exported


def _symbol_spans(tree: ast.Module) -> dict[str, tuple[int, int]]:
    """Module-level symbol -> (lineno, end_lineno) of its defining statement, so a
    reference INSIDE the definition (recursion, a self-referential default) never
    counts as wiring. Decorators sit above ``lineno`` and are therefore outside."""
    spans: dict[str, tuple[int, int]] = {}
    for node in tree.body:
        end = getattr(node, "end_lineno", None) or node.lineno
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            spans.setdefault(node.name, (node.lineno, end))
        elif isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name):
                    spans.setdefault(tgt.id, (node.lineno, end))
    return spans


def _registration_decorated(tree: ast.Module) -> set[str]:
    """Symbols whose definition carries an attribute-style decorator — the
    registration idiom (``@cli.command()``, ``@app.get("/x")``, ``@bp.route``):
    the decorator call IS the wiring. Plain-name decorators (``@property``,
    ``@dataclass``, ``@staticmethod``) are not registrations."""
    out: set[str] = set()
    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        for dec in node.decorator_list:
            target = dec.func if isinstance(dec, ast.Call) else dec
            if isinstance(target, ast.Attribute):
                out.add(node.name)
                break
    return out


def _referenced_names(tree: ast.Module, lines: set[int]) -> set[tuple[str, int]]:
    """(name, lineno) pairs referenced on ``lines`` of ``tree``: ``Name`` ids,
    ``Attribute`` attrs and ``ImportFrom`` alias names — every explicit by-name
    reference shape, collected via ast only (never a regex over source)."""
    refs: set[tuple[str, int]] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.lineno in lines:
            refs.add((node.id, node.lineno))
        elif isinstance(node, ast.Attribute) and node.lineno in lines:
            refs.add((node.attr, node.lineno))
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                line = getattr(alias, "lineno", None) or node.lineno
                if line in lines or node.lineno in lines:
                    refs.add((alias.name, line))
    return refs


def added_lines_by_file(diff_text: str) -> dict[str, set[int]]:
    """Parse a unified diff (``git diff <base> <head>``) into head-side line numbers
    ADDED per repo-relative file. Pure over the diff text; deletions map to no file
    (``+++ /dev/null``). Hunk headers are the only structure read."""
    out: dict[str, set[int]] = {}
    current: str | None = None
    new_line = 0
    in_hunk = False
    for raw in diff_text.splitlines():
        if raw.startswith("+++ "):
            target = raw[4:].split("\t", 1)[0]
            current = None if target == "/dev/null" else target.removeprefix("b/")
            in_hunk = False
            continue
        if raw.startswith("@@"):
            try:
                plus = raw.split("+", 1)[1].split(" ", 1)[0]
                new_line = int(plus.split(",", 1)[0])
            except (IndexError, ValueError):
                in_hunk = False
                continue
            in_hunk = True
            continue
        if not in_hunk or current is None:
            continue
        if raw.startswith("+"):
            out.setdefault(current, set()).add(new_line)
            new_line += 1
        elif raw.startswith(("-", "\\")):
            continue
        else:
            new_line += 1
    return out


def _imported_modules(tree: ast.Module) -> set[str]:
    """Absolute dotted module names referenced by Import/ImportFrom nodes."""
    mods: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                mods.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            mods.add(node.module)
            for alias in node.names:
                mods.add(f"{node.module}.{alias.name}")
    return mods


def _dotted_to_rel(dotted: str, root: Path) -> str | None:
    base = dotted.replace(".", "/")
    for cand in (f"{base}.py", f"{base}/__init__.py"):
        if (root / cand).is_file():
            return cand
    return None


def wiring_census(
    changed_files: Iterable[str],
    repo_root: str | Path,
    *,
    entrypoints: Iterable[str] = DEFAULT_ENTRYPOINTS,
    base_sources: Mapping[str, str | None] | None = None,
    diff_text: str | None = None,
) -> WiringCensus:
    """Classify each public symbol the diff ADDED to the non-test ``*.py`` files in
    ``changed_files`` as wired or orphan. Pure over the filesystem at
    ``repo_root``; deterministic (sorted output). Raises WiringCensusError on any
    unreadable/unparseable diff ``*.py`` file.

    ``base_sources`` maps a changed file to its source at the diff base (None =
    created by the diff): only symbols absent at base are candidates. Omitted
    -> every public symbol of every changed file is a candidate (the legacy
    whole-file census). ``diff_text`` is the unified diff: a candidate referenced
    by name on an ADDED line of any non-test changed ``*.py`` file, outside its
    own definition, is wired — as is one defined under an attribute-style
    registration decorator. Omitted -> reachability alone decides."""
    root = Path(repo_root)
    changed = [_rel(p) for p in changed_files]

    # 1. Parse every diff *.py file up front — a deleted/unparseable one fails loud.
    parsed: dict[str, ast.Module] = {}
    for rel in changed:
        if rel.endswith(".py"):
            parsed[rel] = _parse(root / rel, rel)

    # 2. Build the non-test import graph over the whole repo. Diff files use their
    #    freshly parsed trees; pre-existing files that fail to parse are skipped
    #    (a repo file unrelated to the diff never fails the census).
    graph: dict[str, set[str]] = {}
    for abs_path in root.rglob("*.py"):
        rel = abs_path.relative_to(root).as_posix()
        if _is_test(rel):
            continue
        tree = parsed.get(rel)
        if tree is None:
            try:
                tree = ast.parse(abs_path.read_text(encoding="utf-8"))
            except (OSError, SyntaxError):
                continue
        graph[rel] = {
            r
            for dotted in _imported_modules(tree)
            if (r := _dotted_to_rel(dotted, root)) is not None and not _is_test(r)
        }

    # 3. BFS the reachable set from the entrypoints.
    reachable: set[str] = set()
    queue: deque[str] = deque(_rel(e) for e in entrypoints)
    while queue:
        cur = queue.popleft()
        if cur in reachable:
            continue
        reachable.add(cur)
        queue.extend(graph.get(cur, ()))

    # 4. Candidates: the public symbols each non-test diff module ADDED.
    subjects = [r for r in sorted(changed) if r.endswith(".py") and not _is_test(r)]
    candidates: dict[str, list[str]] = {}
    for rel in subjects:
        head_syms = _public_symbols(parsed[rel])
        if base_sources is not None and base_sources.get(rel) is not None:
            try:
                base_syms = set(_public_symbols(ast.parse(base_sources[rel])))
            except SyntaxError:
                base_syms = set()  # unparseable base: every head symbol stays a candidate
            head_syms = [sym for sym in head_syms if sym not in base_syms]
        candidates[rel] = head_syms

    # 5. By-name references on the diff's ADDED lines of non-test changed files,
    #    and registration decorators — both count as wiring (see module doc).
    refs: dict[str, set[tuple[str, int]]] = {}
    if diff_text is not None:
        added = added_lines_by_file(diff_text)
        for rel in subjects:
            for name, line in _referenced_names(parsed[rel], added.get(rel, set())):
                refs.setdefault(name, set()).add((rel, line))

    def _referenced(rel: str, sym: str) -> bool:
        lo, hi = _symbol_spans(parsed[rel]).get(sym, (0, 0))
        return any(not (r == rel and lo <= line <= hi) for r, line in refs.get(sym, ()))

    # 6. One verdict per candidate symbol.
    verdicts: list[SymbolVerdict] = []
    for rel in subjects:
        registered = _registration_decorated(parsed[rel]) if diff_text is not None else set()
        for sym in candidates[rel]:
            wired = rel in reachable or sym in registered or _referenced(rel, sym)
            verdicts.append(SymbolVerdict(module=rel, symbol=sym, wired=wired))
    return WiringCensus(verdicts=tuple(verdicts))


def _dotted_module(rel: str) -> str:
    """'loom/lib.py' -> 'loom.lib'; 'pkg/sub/__init__.py' -> 'pkg.sub'."""
    dotted = Path(rel).with_suffix("").as_posix().replace("/", ".")
    return dotted.removesuffix(".__init__")


def symbols_used_by_tests(
    changed_files: Iterable[str],
    repo_root: str | Path,
    candidates: Iterable[tuple[str, str]],
    *,
    tracked_files: Iterable[str] = (),
    skip_emit: Callable[[str, str], None] | None = None,
) -> dict[tuple[str, str], str]:
    """library-deliverable-test-use-credit: for each (module, symbol) candidate, the
    FIRST (sorted) changed TEST *.py file that imports the symbol's module AND uses the
    symbol beyond importing it: an ``ast.Name`` with ``Load`` ctx whose id == symbol
    (call target, instantiation, argument, assert operand) or an ``ast.Attribute`` with
    ``Load`` ctx whose attr == symbol. Import aliases, comments and string mentions are
    never ``Name``/``Attribute`` nodes, so a bare import never credits. Module import is
    exact membership of the dotted module in ``_imported_modules`` (level-0 only).
    Uncredited candidates are absent from the result. Raises WiringCensusError on an
    unreadable/unparseable test file (same loud contract as wiring_census).
    library-test-credit-tracked-tests: after every changed test, each TRACKED test *.py
    file NOT in the change is scanned too (sorted), so a changed test always wins the
    credit and each candidate maps to exactly one file. A tracked-only file that cannot
    be read/parsed contributes nothing and raises nothing: skip_emit(rel, error) once
    per such file. The tracked scan stops once every candidate is credited. Changed
    test files keep the loud WiringCensusError. tracked_files=() == byte-identical."""
    root = Path(repo_root)
    wanted = sorted(set(candidates))
    tests = sorted(r for r in (_rel(p) for p in changed_files)
                   if r.endswith(".py") and _is_test(r))
    tracked = sorted({r for r in (_rel(p) for p in tracked_files)
                      if r.endswith(".py") and _is_test(r)} - set(tests))
    tracked_set = set(tracked)
    out: dict[tuple[str, str], str] = {}
    for rel in [*tests, *tracked]:
        if rel in tracked_set:
            if len(out) == len(wanted):
                break
            try:
                tree = _parse(root / rel, rel)
            except WiringCensusError as exc:
                if skip_emit is not None:
                    skip_emit(rel, str(exc))
                continue
        else:
            tree = _parse(root / rel, rel)
        imported = _imported_modules(tree)
        used: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                used.add(node.id)
            elif isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load):
                used.add(node.attr)
        for module, symbol in wanted:
            if (module, symbol) in out:
                continue
            if _dotted_module(module) in imported and symbol in used:
                out[(module, symbol)] = rel
    return out
