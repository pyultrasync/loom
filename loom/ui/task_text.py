"""loom.ui.task_text -- the ONE display shortener for task (need) text on run cards
and task-map (DAG) nodes. Display only: the stored text is never changed; the full text
goes in the element's title attribute. Returns plain str so Jinja autoescape escapes the
already-cut text (a cut never splits an HTML entity).
plain_text turns stored need/check markup into readable text for the run page.
"""

from __future__ import annotations

import html
import re

TASK_TEXT_MAX = 80
TASK_TEXT_ELLIPSIS = "…"


def short_task_text(text: str | None) -> str:
    """Text at or under TASK_TEXT_MAX unchanged; longer text cut to exactly
    TASK_TEXT_MAX characters ending in TASK_TEXT_ELLIPSIS. None -> ''."""
    value = text or ""
    if len(value) <= TASK_TEXT_MAX:
        return value
    return value[: TASK_TEXT_MAX - 1] + TASK_TEXT_ELLIPSIS


_TAG = re.compile(
    r'<(/?)(p|div|br|ul|ol|li|h[1-6]|pre|blockquote|b|strong|em|u|code)'
    r'(?:\s+[\w:-]+="[^"]*")*\s*/?>', re.IGNORECASE)
_INLINE_TAGS = frozenset({"b", "strong", "em", "u", "code"})


def _tag_text(match: re.Match[str]) -> str:
    name = match[2].lower()
    if name in _INLINE_TAGS:
        return ""
    return "\n- " if name == "li" and not match[1] else "\n"


def plain_text(markup: str) -> str:
    """Only the listed formatting tags are removed, so 'a < b', <name> and <script>
    stay as visible text; entities are decoded once, after tag removal. The result is
    NOT safe HTML and the caller must escape it."""
    text = re.sub(r"\n{3,}", "\n\n", _TAG.sub(_tag_text, markup))
    return re.sub(r"&#?\w+;", lambda m: html.unescape(m[0]), text).strip()
