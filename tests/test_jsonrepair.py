"""Tests for loom.jsonrepair — nine ported balanced-JSON regression shapes.

Ported (not copied) from the predecessor's _extract_balanced_json regression set into loom's
own conventions. These pin a pure stdlib utility (no SIMULATION scenario): prose-prefix,
EOF one-brace, nested closers, prose+truncated, mid-body corruption NOT repaired,
unterminated string NOT repaired, valid input untouched, trailing prose, and
braces-inside-strings. Hermetic — no network, no I/O.
"""
import json

import pytest

from loom.jsonrepair import extract_balanced_json

pytestmark = pytest.mark.unit


def test_prose_prefix_extracted():
    text = 'My census is complete. Here it is: {"contract": {"ok": true}}'
    out = extract_balanced_json(text)
    assert out == '{"contract": {"ok": true}}'
    assert json.loads(out) == {"contract": {"ok": True}}


def test_eof_one_brace_closed():
    text = '{"a": 1, "b": 2'
    out = extract_balanced_json(text)
    assert out == '{"a": 1, "b": 2}'
    assert json.loads(out) == {"a": 1, "b": 2}


def test_nested_closers_appended_in_order():
    text = '{"a": [1, 2, {"b": 3'
    out = extract_balanced_json(text)
    assert out == '{"a": [1, 2, {"b": 3}]}'
    assert json.loads(out) == {"a": [1, 2, {"b": 3}]}


def test_prose_prefix_and_truncated():
    text = 'Sure — {"x": {"y": 1'
    out = extract_balanced_json(text)
    assert out == '{"x": {"y": 1}}'
    assert json.loads(out) == {"x": {"y": 1}}


def test_mid_body_corruption_not_repaired():
    text = '{"a": [1, 2}]}'  # ']' expected but '}' seen mid-body — mismatch
    assert extract_balanced_json(text) is None


def test_unterminated_string_not_repaired():
    text = '{"a": "unterminated'
    assert extract_balanced_json(text) is None


def test_valid_input_returned_untouched():
    text = '{"a": 1, "b": [2, 3]}'
    out = extract_balanced_json(text)
    assert out == text
    assert json.loads(out) == {"a": 1, "b": [2, 3]}


def test_trailing_prose_dropped():
    text = '{"a": 1} and that is my answer.'
    out = extract_balanced_json(text)
    assert out == '{"a": 1}'
    assert json.loads(out) == {"a": 1}


def test_braces_inside_strings_ignored():
    text = '{"a": "a } { nested", "b": "[not real]"}'
    out = extract_balanced_json(text)
    assert out == text
    assert json.loads(out) == {"a": "a } { nested", "b": "[not real]"}
