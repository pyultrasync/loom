"""Product-surface reachability check.

SIMULATION.md: surface-description reachability — the docs/PRODUCT.md capability
manifest must map, one-to-one, to reachable code paths at HEAD, and the document
prose headings must not drift from the manifest.
"""
import importlib
import json
import re
from pathlib import Path

import pytest

_DOC = Path(__file__).resolve().parents[1] / "docs" / "PRODUCT.md"
_MARKER = "<!-- capability-manifest -->"


def _load_doc() -> str:
    return _DOC.read_text(encoding="utf-8")


def _load_manifest(text: str) -> list[dict]:
    assert _MARKER in text, f"manifest marker {_MARKER!r} missing from {_DOC}"
    after = text.split(_MARKER, 1)[1]
    fence = "```json"
    assert fence in after, "no ```json manifest fence after the marker"
    start = after.index(fence) + len(fence)
    end = after.index("```", start)
    caps = json.loads(after[start:end])["capabilities"]
    assert isinstance(caps, list) and caps, "manifest capabilities must be a non-empty list"
    return caps


@pytest.mark.unit
def test_manifest_is_wellformed():
    caps = _load_manifest(_load_doc())
    ids = [c["id"] for c in caps]
    assert len(ids) == len(set(ids)), f"duplicate capability ids: {ids}"
    for c in caps:
        for key in ("id", "title", "module", "symbol"):
            assert c.get(key), f"capability entry missing {key!r}: {c}"


@pytest.mark.unit
def test_every_capability_heading_matches_manifest():
    text = _load_doc()
    for c in _load_manifest(text):
        pattern = rf"^### {re.escape(c['title'])}$"
        assert re.search(pattern, text, re.MULTILINE), (
            f"capability {c['id']!r} has no '### {c['title']}' heading — "
            "document prose drifted from the manifest"
        )


@pytest.mark.unit
def test_every_capability_resolves_to_reachable_code():
    for c in _load_manifest(_load_doc()):
        try:
            mod = importlib.import_module(c["module"])
        except Exception as exc:  # noqa: BLE001
            pytest.fail(
                f"capability {c['id']!r}: module {c['module']!r} did not import: {exc}"
            )
        assert hasattr(mod, c["symbol"]), (
            f"capability {c['id']!r}: {c['module']}.{c['symbol']} unreachable at HEAD"
        )
