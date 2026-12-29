"""loom.jsonrepair — deterministic, string-aware balanced-JSON extraction.

Ported (not imported) from the predecessor's cli_runner._extract_balanced_json. A pure,
stdlib-only function: scan from the first '{', track string/escape state, and complete
unclosed delimiters exactly and only at EOF — repairing prose-prefixed and EOF-truncated
model output. Mid-body delimiter corruption and unterminated strings still return None so
the caller's retry/escalation path stays authoritative.

The single shared implementation both parse seams (loom.plan.pipeline and the loom.core
graph parse path — sibling wiring plans) will call. No I/O, no loom imports.
"""
from __future__ import annotations


def extract_balanced_json(text: str) -> str | None:
    """From the first '{' in ``text``, walk a string-aware delimiter stack to the matching
    close. Returns the balanced object; when input ends before balance, returns the
    remainder with the tracked unclosed delimiters appended (EOF-only repair). Returns
    None for a mismatched mid-body delimiter, an unterminated string, or no object at
    all — those defer to the caller's retry."""
    start = text.find("{")
    if start == -1:
        return None
    stack: list[str] = []
    in_str = False
    escaped = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "{[":
            stack.append("}" if ch == "{" else "]")
        elif ch in "}]":
            if not stack or stack[-1] != ch:
                return None  # mismatched delimiter — not repairable, defer to retry
            stack.pop()
            if not stack:
                return text[start:i + 1]  # balanced object found
    if in_str or not stack:
        return None  # unterminated string, or no object at all
    return text[start:] + "".join(reversed(stack))  # EOF-truncated: close what's open
