"""Short task text with a full-text hover title on run cards and task-map (DAG) nodes.

SIMULATION nearest matrix row: scenario 5 (wave/DAG composition) -- the operator view
over the program-planner substrate (DAG nodes) plus the dashboard run card
(DASHBOARD-SPEC section 2). Pure render+assert: no server, no network, no sleeps.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from markupsafe import escape

from loom.plan.executor import RUNNING
from loom.storage import RunStatus
from loom.ui import dag_panel, render
from loom.ui.task_text import TASK_TEXT_ELLIPSIS, TASK_TEXT_MAX, plain_text, short_task_text

pytestmark = pytest.mark.unit

_LONG = "implement the thing " * 10  # 200 chars, over the limit
_SHORT = "fix the flaky test"
_NASTY = ('<b>bold</b> "quoted" ' * 6).strip()  # 125 chars with <, > and "


def _card(need: str) -> str:
    return render.render_run_card({"run_id": "r1", "status": RunStatus.running, "need": need})


def _dag(need: str, **held) -> str:
    node = dag_panel._node_view("A", SimpleNamespace(need=need), RUNNING, [], [], **held)
    program = {"program_id": "P", "layers": [[node]], "nodes": {"A": node}}
    return dag_panel.render_dag({"legend": [], "programs": [program]})


_RENDERERS = pytest.mark.parametrize(
    ("render_fn", "visible"),
    [(_card, ">{}</p>"), (_dag, "A — {}</a>")],
    ids=["run-card", "dag-node"],
)


def test_helper_pins_limit_and_ellipsis():
    """Scenario 5: limit 80 + U+2026 ellipsis; at-limit text unchanged, longer text
    cut to exactly TASK_TEXT_MAX chars ending in the ellipsis; None/empty -> ''."""
    assert TASK_TEXT_MAX == 80
    assert TASK_TEXT_ELLIPSIS == "…"
    at_limit = "x" * TASK_TEXT_MAX
    assert short_task_text(at_limit) == at_limit
    cut = short_task_text("x" * (TASK_TEXT_MAX + 1))
    assert cut == "x" * (TASK_TEXT_MAX - 1) + TASK_TEXT_ELLIPSIS
    assert len(cut) == TASK_TEXT_MAX
    assert short_task_text(None) == ""
    assert short_task_text("") == ""


@_RENDERERS
def test_long_text_shortened_full_text_in_title(render_fn, visible):
    """Scenario 5: long task text shows shortened; the full text lives only in title."""
    html = render_fn(_LONG)
    short = short_task_text(_LONG)
    assert short != _LONG
    assert visible.format(escape(short)) in html
    assert f'title="{escape(_LONG)}"' in html
    assert html.count(str(escape(_LONG))) == 1


@_RENDERERS
def test_short_text_unshortened_title_present(render_fn, visible):
    """Scenario 5: at/under the limit renders verbatim, title still present."""
    html = render_fn(_SHORT)
    assert visible.format(_SHORT) in html
    assert f'title="{_SHORT}"' in html
    assert TASK_TEXT_ELLIPSIS not in html


@_RENDERERS
def test_lt_gt_quote_escaped_in_title_and_visible(render_fn, visible):
    """Scenario 5 (injection-safe): <, > and " are escaped in both the title and
    the shortened visible text; shortening happens before escaping."""
    html = render_fn(_NASTY)
    assert "<b>" not in html
    assert '"quoted"' not in html
    assert "&#34;quoted&#34;" in html
    assert f'title="{escape(_NASTY)}"' in html
    assert visible.format(escape(short_task_text(_NASTY))) in html


def test_empty_text_omits_title():
    """Scenario 5 degenerate: empty task text renders no title attribute."""
    assert "title=" not in _card("")
    dag_html = _dag("")
    assert "title=" not in dag_html
    assert "A — backlog</a>" in dag_html


def test_program_held_node_omits_title():
    """Scenario 5: a program-held node shows its hold label and carries no title."""
    html = _dag(_LONG, program_held=True, hold_label="held — last run unknown")
    assert "title=" not in html
    assert str(escape(_LONG)) not in html


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ('<div><p class="x">One</p><p>two</p></div>', "One\n\ntwo"),
        ("<ul><li>x</li><li>y</li></ul>", "- x\n\n- y"),
        ("a < b for <name>", "a < b for <name>"),
        ("if a <b and c> d", "if a <b and c> d"),
        ("?a=1&copy=2", "?a=1&copy=2"),
        ("<p>&lt;p&gt; &amp;amp;</p>", "<p> &amp;"),
        ("ship it", "ship it"),
    ],
)
def test_plain_text(source, expected):
    """SIMULATION scenario 5: listed formatting tags are removed and entities decoded
    once; other angle-bracket and ampersand text stays as written."""
    assert plain_text(source) == expected
