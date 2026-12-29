"""Tests for loom.plan.grounding_preflight — grounding-preflight-checker grounding gate."""
import pytest

from loom.plan.contracts import ProgramBrief, UseCase
from loom.plan.grounding_preflight import check_grounding


@pytest.fixture()
def checkout(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_text("")
    (tmp_path / "pkg" / "mod.py").write_text("def configure_ui():\n    return 1\n")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "DESIGN.md").write_text("design")
    return tmp_path


def _brief(goal="", constraints=None, use_cases=None):
    return ProgramBrief(
        goal=goal,
        constraints=constraints or [],
        use_cases=use_cases or [],
    )


@pytest.mark.unit
def test_existing_path_and_module_yield_no_findings(checkout):
    """grounding-preflight-checker grounding gate: all cited artifacts present → no findings."""
    brief = _brief(
        goal="Use `pkg/mod.py`, module `pkg.mod`, function `configure_ui`, and `docs/DESIGN.md`."
    )
    assert check_grounding(brief, checkout) == []


@pytest.mark.unit
def test_missing_path_one_finding(checkout):
    """grounding-preflight-checker grounding gate: cited path absent → missing_path finding."""
    brief = _brief(goal="Modify `pkg/gone.py` to add a feature.")
    findings = check_grounding(brief, checkout)
    assert len(findings) == 1
    f = findings[0]
    assert f.kind == "missing_path"
    assert f.claim == "pkg/gone.py"
    assert f.field == "goal"
    assert "not found" in f.evidence


@pytest.mark.unit
def test_unfindable_name_one_finding(checkout):
    """grounding-preflight-checker grounding gate: name absent from all .py files → unfindable_name."""
    brief = _brief(goal="Call `no_such_symbol_xyz` to start the process.")
    findings = check_grounding(brief, checkout)
    assert len(findings) == 1
    f = findings[0]
    assert f.kind == "unfindable_name"
    assert f.claim == "no_such_symbol_xyz"


@pytest.mark.unit
def test_false_must_exist_one_finding(checkout):
    """grounding-preflight-checker grounding gate: must-exist claim for absent path → false_must_exist."""
    brief = _brief(constraints=["`pkg/gone.py` must exist before starting."])
    findings = check_grounding(brief, checkout)
    assert len(findings) == 1
    f = findings[0]
    assert f.kind == "false_must_exist"
    assert f.claim == "pkg/gone.py"
    assert f.field == "constraints[0]"


@pytest.mark.unit
def test_false_does_not_exist_one_finding(checkout):
    """grounding-preflight-checker grounding gate: does-not-exist claim for present path → false_does_not_exist."""
    brief = _brief(constraints=["`pkg/mod.py` does not exist in the repo."])
    findings = check_grounding(brief, checkout)
    assert len(findings) == 1
    f = findings[0]
    assert f.kind == "false_does_not_exist"
    assert f.claim == "pkg/mod.py"


@pytest.mark.unit
def test_deterministic(checkout):
    """grounding-preflight-checker grounding gate: identical inputs produce identical ordered findings."""
    brief = _brief(
        goal="Use `pkg/missing_path.py` for the core logic.",
        constraints=["`pkg/mod.py` does not exist in this checkout."],
    )
    first = check_grounding(brief, checkout)
    second = check_grounding(brief, checkout)
    assert first and second  # non-empty
    assert [f.model_dump() for f in first] == [f.model_dump() for f in second]


@pytest.mark.unit
def test_degenerate_tokens_no_crash(tmp_path):
    """grounding-preflight-checker grounding gate: empty backtick pair produces no finding; missing path in use_case still found."""
    # No .py files in this fresh tmp_path checkout
    brief = _brief(
        goal="Do something with `` (empty) and normal text.",
        use_cases=[
            UseCase(
                id="uc-1",
                actor="user",
                scenario="User calls `pkg/absent.py` directly.",
                expected_outcome="The system responds.",
            )
        ],
    )
    result = check_grounding(brief, tmp_path)
    # Must not raise
    # Empty token produces no finding
    empty_token_findings = [f for f in result if f.claim == ""]
    assert empty_token_findings == []
    # The missing path in use_case IS reported
    assert any(f.claim == "pkg/absent.py" for f in result)
