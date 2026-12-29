"""Render the prompt-facing shape-rule text directly from a pydantic model's schema
(single source of truth): the planner/reviewer/battery-author prompts consume this
instead of a hand-typed key list that drifts from the contract the code validates at
load. PURE: no I/O, no model import at module scope. SIMULATION nearest matrix row:
scenario 5 (the program-planner substrate)."""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel

_JSON_TO_PY = {"string": "str", "integer": "int", "number": "float", "boolean": "bool", "object": "{}", "array": "[]", "null": "null"}


def _fmt_enum(v: Any) -> str:
    return f'"{v}"' if isinstance(v, str) else str(v)


def _render_type(node: dict[str, Any], defs: dict[str, Any], seen: frozenset[str]) -> str:
    if "$ref" in node:
        ref = node["$ref"].split("/")[-1]
        if ref in seen:
            return ref
        return _render_object(defs.get(ref, {}), defs, seen | {ref})
    if "enum" in node:
        return "|".join(_fmt_enum(v) for v in node["enum"])
    if "anyOf" in node:
        parts = [p for p in node["anyOf"] if p.get("type") != "null"]
        return _render_type(parts[0], defs, seen) if parts else "null"
    t = node.get("type")
    if t == "array":
        items = node.get("items", {})
        return f"[{_render_type(items, defs, seen)}]" if items else "[]"
    if t == "object" and node.get("properties"):
        return _render_object(node, defs, seen)
    return _JSON_TO_PY.get(t, "str")


def _render_object(schema: dict[str, Any], defs: dict[str, Any], seen: frozenset[str]) -> str:
    props = schema.get("properties", {})
    fields = ", ".join(f'"{name}": {_render_type(spec, defs, seen)}' for name, spec in props.items())
    return "{" + fields + "}"


def render_shape_rules(model: type[BaseModel], *, title: str | None = None) -> str:
    """OUTPUT-SCHEMA line derived from model.model_json_schema(). The extra='forbid'
    clause is emitted ONLY when the schema forbids extra keys (additionalProperties is
    False) — derived, never assumed."""
    schema = model.model_json_schema()
    name = title or model.__name__.upper()
    forbid = schema.get("additionalProperties") is False
    clause = " (unknown keys FAIL validation; the model is extra='forbid')" if forbid else ""
    body = _render_object(schema, schema.get("$defs", {}), frozenset())
    return f"{name} OUTPUT SCHEMA — emit EXACTLY these keys and NO other keys{clause}:\n{body}"
