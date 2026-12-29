"""Per-role deterministic context builders (docs/CONTEXT-ALTITUDE-SPEC.md §1–§2 S1).

Pure functions: each role builder assembles its context parts in priority order
(highest-value first), enforces a hard character budget by dropping trailing
parts, and returns a ContextBundle. Overflow is NEVER silent — a visible marker
line names what was cut. No os.environ, no wall clock, no network; the only I/O
is deterministic file reads for the structural digest.

S1 ships builders only. Env knobs (CTX_BUDGET_<ROLE>) and prompt-assembly wiring
land in S2 (ctx-wiring); the ``budget=`` override keeps signatures stable across
that change. Ancestry: the predecessor context.py (pattern ported, not code).
"""
from __future__ import annotations

import ast
from dataclasses import dataclass, field
from pathlib import Path

# §1 altitude table — hard character budgets per role.
CTX_BUDGETS: dict[str, int] = {
    "vp": 6000,
    "pm": 12000,
    "planner": 24000,
    "implementer": 20000,
    "reviewer": 16000,
}

#: The one definition of the simple-code rules. The program planner, per-run planner and
#: builder prompts add it outside any context budget, so it is never trimmed.
SIMPLE_CODE_RULES = (
    "SIMPLE-CODE RULES for the code you plan or write:\n"
    "- Write the least code that works.\n"
    "- Edit existing code before adding new code.\n"
    "- Add no setting, wrapper or file the task does not need.\n"
    "- Leave other code alone.\n"
    "- Write a test for each new behaviour.\n"
    "The plan contract comes first: no rule here excuses dropping a promised test, an "
    "acceptance check or a file the change needs. Deliver a working change even when a "
    "tidier one is out of reach."
)

_HEAD_FALLBACK_LINES = 40  # non-python / unparseable source → head of file
_ANCHOR_RADIUS = 40        # §1: anchor windows are ±40 lines
_SEP = "\n\n"


@dataclass(frozen=True)
class ContextBundle:
    """Return shape per §2 S1: {text, truncated, dropped}."""

    text: str
    truncated: bool = False
    dropped: list[str] = field(default_factory=list)


def _marker(role: str, budget: int, dropped: list[str]) -> str:
    return f"[CTX-TRUNCATED role={role} budget={budget} dropped={', '.join(dropped)}]"


def _fit(role: str, budget: int, parts: list[tuple[str, str]]) -> ContextBundle:
    """Deterministic budget enforcement. ``parts`` are (label, text) in priority
    order (kept-longest first). Join with blank lines; if over budget, drop
    trailing (lowest-priority) parts until it fits, recording their labels and
    appending a visible marker. If even the top part overflows, hard-truncate it.
    Same input → same output."""
    full = _SEP.join(t for _, t in parts)
    if len(full) <= budget:
        return ContextBundle(text=full, truncated=False, dropped=[])
    for k in range(len(parts) - 1, 0, -1):
        dropped = [label for label, _ in parts[k:]]
        body = _SEP.join(t for _, t in parts[:k])
        candidate = (body + _SEP + _marker(role, budget, dropped)) if body else _marker(role, budget, dropped)
        if len(candidate) <= budget:
            return ContextBundle(text=candidate, truncated=True, dropped=dropped)
    _label, text = parts[0]
    dropped = [p[0] for p in parts]
    marker = _marker(role, budget, dropped)
    keep = max(0, budget - len(_SEP) - len(marker))
    return ContextBundle(text=text[:keep] + _SEP + marker, truncated=True, dropped=dropped)


def _head(source: str) -> str:
    return "\n".join(source.splitlines()[:_HEAD_FALLBACK_LINES])


def _sig(node: ast.AST) -> str:
    if isinstance(node, ast.ClassDef):
        return f"class {node.name}:"
    prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
    args = ", ".join(a.arg for a in node.args.args)
    return f"{prefix} {node.name}({args}):"


def structural_digest(path: str | Path) -> str:
    """AST signatures + first docstring lines for python; head-of-file fallback
    for non-python or unparseable source (§2 S1). Bodies are never emitted."""
    p = Path(path)
    try:
        source = p.read_text(encoding="utf-8")
    except OSError:
        return ""
    if p.suffix != ".py":
        return _head(source)
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return _head(source)
    lines: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            lines.append(_sig(node))
            doc = ast.get_docstring(node)
            if doc:
                lines.append("    " + doc.strip().splitlines()[0])
    return "\n".join(lines)


def anchor_window(source: str, symbol: str, radius: int = _ANCHOR_RADIUS) -> str:
    """±radius lines around the first definition of ``symbol``. Deterministic;
    empty string if the symbol is not defined."""
    lines = source.splitlines()
    needles = (f"def {symbol}(", f"async def {symbol}(", f"class {symbol}(", f"class {symbol}:")
    for i, line in enumerate(lines):
        s = line.lstrip()
        if any(s.startswith(n) for n in needles):
            lo = max(0, i - radius)
            hi = min(len(lines), i + radius + 1)
            return "\n".join(lines[lo:hi])
    return ""


def build_vp_context(need, file_tree, backlog_refs=(), *, budget=None) -> ContextBundle:
    b = CTX_BUDGETS["vp"] if budget is None else budget
    parts = [
        ("need", f"# NEED\n{need}"),
        ("file_tree", "# FILES\n" + "\n".join(file_tree)),
        ("backlog_refs", "# BACKLOG\n" + "\n".join(backlog_refs)),
    ]
    return _fit("vp", b, parts)


def build_pm_context(need, module_paths, contract_schema, traps="", *, budget=None) -> ContextBundle:
    b = CTX_BUDGETS["pm"] if budget is None else budget
    digest = "\n\n".join(f"## {p}\n{structural_digest(p)}" for p in module_paths)
    parts = [
        ("need", f"# NEED\n{need}"),
        ("contract_schema", f"# CONTRACT SCHEMA\n{contract_schema}"),
        ("structural_digest", f"# STRUCTURAL DIGEST\n{digest}"),
        ("traps", f"# TRAPS\n{traps}"),
    ]
    return _fit("pm", b, parts)


def build_planner_context(contract, allowed_files, anchor_windows=(), *, budget=None) -> ContextBundle:
    b = CTX_BUDGETS["planner"] if budget is None else budget
    files = "\n\n".join(f"## {path}\n{text}" for path, text in allowed_files.items())
    parts = [
        ("contract", f"# CONTRACT\n{contract}"),
        ("allowed_files", f"# ALLOWED FILES\n{files}"),
        ("anchor_windows", "# ANCHOR WINDOWS\n" + "\n\n".join(anchor_windows)),
    ]
    return _fit("planner", b, parts)


def build_implementer_context(task, anchor_windows, acceptance, traps="", *, budget=None) -> ContextBundle:
    b = CTX_BUDGETS["implementer"] if budget is None else budget
    parts = [
        ("task", f"# TASK\n{task}"),
        ("acceptance", f"# ACCEPTANCE\n{acceptance}"),
        ("anchor_windows", "# ANCHOR WINDOWS\n" + "\n\n".join(anchor_windows)),
        ("traps", f"# TRAPS\n{traps}"),
    ]
    return _fit("implementer", b, parts)


_REVIEWER_CONTRACT_HEADER = "# CONTRACT\n"


def build_reviewer_context(diff, contract, claims, *, budget=None) -> ContextBundle:
    b = CTX_BUDGETS["reviewer"] if budget is None else budget
    parts = [
        ("contract", f"{_REVIEWER_CONTRACT_HEADER}{contract}"),
        ("claims", "# CLAIMS\n" + "\n".join(claims)),
        ("diff", f"# DIFF\n{diff}"),
    ]
    return _fit("reviewer", b, parts)


def reviewer_contract_chars(bundle: ContextBundle, contract: str) -> int:
    """Characters of ``contract`` present in a build_reviewer_context ``bundle``: all of it,
    or the prefix _fit kept when the contract part itself was hard-truncated ("contract" in
    ``dropped``). Section header and truncation marker excluded; blank content counts as 0."""
    handed = contract
    if "contract" in bundle.dropped:
        handed = bundle.text.rpartition(_SEP)[0][len(_REVIEWER_CONTRACT_HEADER):]
    return len(handed) if handed.strip() else 0
