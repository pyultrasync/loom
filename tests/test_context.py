"""Tests for loom.context — B23 S1 per-role deterministic context builders.

SIMULATION: docs/CONTEXT-ALTITUDE-SPEC.md §1–§2 S1 (context altitude, PM-whale
token lever). Hermetic — real fixture files in tmp_path, no network, no clock.
"""
import pytest

from loom import context

pytestmark = pytest.mark.unit

ROLE_BUILDERS = {
    "vp": lambda big: context.build_vp_context(big, [big], [big]),
    "pm": lambda big: context.build_pm_context(big, [], big, big),
    "planner": lambda big: context.build_planner_context(big, {"a.py": big}, [big]),
    "implementer": lambda big: context.build_implementer_context(big, [big], big, big),
    "reviewer": lambda big: context.build_reviewer_context(big, big, [big]),
}


def test_budgets_match_spec():
    assert context.CTX_BUDGETS == {
        "vp": 6000,
        "pm": 12000,
        "planner": 24000,
        "implementer": 20000,
        "reviewer": 16000,
    }


@pytest.mark.parametrize("role", list(ROLE_BUILDERS))
def test_within_budget_not_truncated(role):
    b = ROLE_BUILDERS[role]("small")
    assert b.truncated is False
    assert b.dropped == []
    assert "CTX-TRUNCATED" not in b.text


@pytest.mark.parametrize("role,budget", list(context.CTX_BUDGETS.items()))
def test_overflow_enforces_budget_with_marker(role, budget):
    big = "x" * budget
    b = ROLE_BUILDERS[role](big)
    assert b.truncated is True
    assert len(b.text) <= budget
    assert f"[CTX-TRUNCATED role={role} budget={budget}" in b.text
    assert b.dropped


@pytest.mark.parametrize("role", list(ROLE_BUILDERS))
def test_deterministic(role):
    big = "y" * 500
    assert ROLE_BUILDERS[role](big).text == ROLE_BUILDERS[role](big).text


def test_structural_digest_python(tmp_path):
    mod = tmp_path / "m.py"
    mod.write_text(
        'def foo(a, b):\n    """Foo does things."""\n    return a + b\n\n'
        'class Bar:\n    """Bar holds state."""\n    def baz(self):\n        return 1\n'
    )
    d = context.structural_digest(mod)
    assert "def foo(a, b):" in d
    assert "Foo does things." in d
    assert "class Bar:" in d
    assert "Bar holds state." in d
    assert "return a + b" not in d  # bodies dropped


def test_structural_digest_non_python_head(tmp_path):
    f = tmp_path / "notes.txt"
    f.write_text("\n".join(f"line{i}" for i in range(100)))
    d = context.structural_digest(f)
    assert "line0" in d
    assert "line99" not in d


def test_structural_digest_syntax_error_falls_back(tmp_path):
    mod = tmp_path / "broken.py"
    mod.write_text("def (: this is not python\n")
    d = context.structural_digest(mod)
    assert "def (: this is not python" in d


def test_anchor_window_radius():
    lines = [f"L{i}" for i in range(200)]
    lines[100] = "def target(x):"
    src = "\n".join(lines)
    w = context.anchor_window(src, "target", radius=5)
    assert "def target(x):" in w
    assert "L95" in w and "L105" in w
    assert "L94" not in w and "L106" not in w


def test_anchor_window_missing_symbol():
    assert context.anchor_window("x = 1\n", "nope") == ""
