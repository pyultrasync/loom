"""SIMULATION.md: E7 (malformed contract fails loud) — evaluation document-of-record
/ brief conformance.

Pins the shape of docs/EVALUATION.md (section headings, the single machine-read
``eval-briefs`` fenced block, one pass-criteria H3 per brief) and validates every
committed evaluation brief through the existing ``ProgramBrief`` contract. Negative
cases write only under ``tmp_path``; committed briefs are read, never written.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from loom.eval_round import brief_refs as _brief_refs
from loom.plan.contracts import ProgramBrief

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parent.parent
_DOC = _ROOT / "docs" / "EVALUATION.md"
_SECTIONS = (
    "## 1. Purpose",
    "## 2. Program set",
    "## 3. Pass criteria",
    "## 4. Allowance per round",
    "## 5. Out of scope",
)
_TODO_STORE = "briefs/eval/eval-todo-store.json"


def _brief_problem(root: Path, rel: str) -> str | None:
    """Classify one brief reference: ``'missing'``, ``'invalid: …'``, ``'no use cases'``
    or ``None`` when it conforms. Validation is ``ProgramBrief`` itself, never a
    re-implementation."""
    p = root / rel
    if not p.is_file():
        return "missing"
    try:
        brief = ProgramBrief.model_validate_json(p.read_text())
    except ValidationError as exc:
        return f"invalid: {exc}"
    if not brief.use_cases:
        return "no use cases"
    return None


_REFS = _brief_refs(_DOC.read_text()) if _DOC.is_file() else []


def test_doc_exists_with_sections() -> None:
    assert _DOC.is_file(), f"{_DOC} is missing"
    lines = _DOC.read_text().splitlines()
    for heading in _SECTIONS:
        assert heading in lines, f"missing exact heading line: {heading!r}"


def test_program_set_is_small_and_unique() -> None:
    refs = _brief_refs(_DOC.read_text())
    assert 2 <= len(refs) <= 3, refs
    assert len(set(refs)) == len(refs), refs
    for ref in refs:
        assert ref.startswith("briefs/"), ref


def test_each_brief_has_pass_criteria() -> None:
    lines = _DOC.read_text().splitlines()
    for ref in _brief_refs(_DOC.read_text()):
        heading = f"### {Path(ref).stem}"
        assert heading in lines, f"missing pass-criteria heading line: {heading!r}"


@pytest.mark.parametrize("ref", _REFS)
def test_committed_briefs_conform(ref: str) -> None:
    assert _brief_problem(_ROOT, ref) is None


def _library_problem(root: Path, rel: str) -> str | None:
    """Classify a brief that must declare a library: a ``_brief_problem`` result,
    ``'not declared a library'`` or ``None``. The raw JSON value must be exactly ``true``
    and the brief loaded through ``ProgramBrief`` must report a library deliverable."""
    problem = _brief_problem(root, rel)
    if problem is not None:
        return problem
    text = (root / rel).read_text()
    if json.loads(text).get("library_deliverable") is not True:
        return "not declared a library"
    if ProgramBrief.model_validate_json(text).library_deliverable is not True:
        return "not declared a library"
    return None


def test_todo_store_brief_declares_library() -> None:
    """E7: the todo-store brief of record is in the program set and declares a library."""
    assert _TODO_STORE in _brief_refs(_DOC.read_text())
    assert _library_problem(_ROOT, _TODO_STORE) is None


@pytest.mark.parametrize("change", [{}, {"library_deliverable": False}])
def test_dropped_or_changed_library_declaration_detected(
    tmp_path: Path, change: dict[str, bool]
) -> None:
    """E7: the same check fails on a copy whose declaration is removed or set to false."""
    data = json.loads((_ROOT / _TODO_STORE).read_text())
    data.pop("library_deliverable", None)
    (tmp_path / "brief.json").write_text(json.dumps({**data, **change}))
    assert _library_problem(tmp_path, "brief.json") == "not declared a library"


def test_missing_brief_detected(tmp_path: Path) -> None:
    assert _brief_problem(tmp_path, "briefs/eval/nope.json") == "missing"


def test_invalid_brief_detected(tmp_path: Path) -> None:
    p = tmp_path / "bad.json"
    p.write_text('{"goal":"x","bogus":1}')
    problem = _brief_problem(tmp_path, "bad.json")
    assert problem is not None and problem.startswith("invalid")


def test_no_use_cases_detected(tmp_path: Path) -> None:
    p = tmp_path / "empty.json"
    p.write_text('{"goal":"x"}')
    assert _brief_problem(tmp_path, "empty.json") == "no use cases"


def test_refs_parsed_from_tmp_doc(tmp_path: Path) -> None:
    ref = "briefs/eval/does-not-exist.json"
    doc = "# tmp\n\n## 2. Program set\n\n```eval-briefs\n" + ref + "\n```\n"
    refs = _brief_refs(doc)
    assert refs == [ref]
    assert _brief_problem(tmp_path, refs[0]) == "missing"


def test_absent_block_raises() -> None:
    with pytest.raises(ValueError):
        _brief_refs("# tmp\n\nno fenced block here\n\n```python\nx = 1\n```\n")
