"""Catalog tile grid/border/field-separation tests (DASHBOARD-SPEC B12 catalog coverage).

Hermetic: renders the shipped render_catalog with hand-built TileEntry rows, parses
the HTML with the stdlib parser, and reads the stylesheet the base layout links
(loom/ui/static/app.css). No network, no live doctor probe.
"""
from __future__ import annotations

from html.parser import HTMLParser

import pytest

from loom.ui import routes as R
from loom.ui.catalog_panel import CoverageStatus, TileEntry
from loom.ui.routes import render_catalog

pytestmark = pytest.mark.unit

_FIELDS = ("tile__section", "tile__name", "tile__detail", "tile__status")
_FIELD_RULE = ".tile__section, .tile__name, .tile__detail, .tile__status"

_ENTRIES = [
    TileEntry("services", "svc-ok", "http :8000", CoverageStatus.HEALTHY),
    TileEntry("services", "svc-warn", "stale", CoverageStatus.WARN),
    TileEntry("external", "svc-bad", "refused", CoverageStatus.UNHEALTHY),
    TileEntry("resources", "svc-unprobed", "declared", CoverageStatus.DECLARED_UNPROBED),
]


class _TileParser(HTMLParser):
    """Collect each article.tile: classes, data-status, span classes in order,
    span class -> text, and any text sitting loose in the tile."""

    def __init__(self) -> None:
        super().__init__()
        self.tiles: list[dict] = []
        self._tile: dict | None = None
        self._span: str | None = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        classes = (a.get("class") or "").split()
        if tag == "article" and "tile" in classes:
            self._tile = {"classes": classes, "status": a.get("data-status"),
                          "fields": [], "text": {}, "loose": ""}
            self.tiles.append(self._tile)
        elif tag == "span" and self._tile is not None:
            self._span = a.get("class") or ""
            self._tile["fields"].append(self._span)
            self._tile["text"][self._span] = ""

    def handle_endtag(self, tag):
        if tag == "span":
            self._span = None
        elif tag == "article":
            self._tile = None

    def handle_data(self, data):
        if self._tile is None:
            return
        if self._span is not None:
            self._tile["text"][self._span] += data
        else:
            self._tile["loose"] += data


def _parse(html: str) -> list[dict]:
    parser = _TileParser()
    parser.feed(html)
    parser.close()
    return parser.tiles


def _rules() -> dict[str, str]:
    """app.css as {selector: declarations}, by exact split on braces."""
    css = (R._STATIC_DIR / "app.css").read_text()
    out: dict[str, str] = {}
    for chunk in css.split("}"):
        if "{" in chunk:
            sel, body = chunk.split("{", 1)
            out[sel.strip()] = body.strip()
    return out


def test_each_tile_field_is_its_own_element_with_status():
    """B12: every tile is article.tile with status-<value> + data-status and exactly
    the four field spans in order, each holding only its own field text; no field
    text sits loose in the tile (fields never run together)."""
    tiles = _parse(render_catalog(_ENTRIES))
    assert len(tiles) == len(_ENTRIES)
    for tile, e in zip(tiles, _ENTRIES, strict=True):
        assert f"status-{e.status.value}" in tile["classes"]
        assert tile["status"] == e.status.value
        assert tuple(tile["fields"]) == _FIELDS
        assert tile["text"] == {
            "tile__section": e.section, "tile__name": e.name,
            "tile__detail": e.detail, "tile__status": e.status.value}
        assert tile["loose"].strip() == ""


def test_tile_fields_stay_escaped():
    """B12: a markup-bearing field renders as literal text inside its own span."""
    html = render_catalog([TileEntry("s", "<b>x</b>", "a & b", CoverageStatus.WARN)])
    assert "<b>x</b>" not in html
    (tile,) = _parse(html)
    assert tile["text"]["tile__name"] == "<b>x</b>"
    assert tile["text"]["tile__detail"] == "a & b"


def test_page_links_the_stylesheet():
    """B12: the rendered catalog page loads the stylesheet these rules live in."""
    assert 'href="/ui/static/app.css"' in render_catalog(_ENTRIES)


def test_stylesheet_lays_catalog_out_as_grid():
    """B12: the tile container is a CSS grid with a column template."""
    grid = _rules()[".catalog__grid"]
    assert "display: grid" in grid
    assert "grid-template-columns:" in grid


def test_stylesheet_tile_border_and_status_modifiers():
    """B12: tiles have a visible border; each status class sets the border colour
    to the same --pus-* token routes._STATUS_HUE maps it to; unprobed is dashed."""
    rules = _rules()
    assert "border:" in rules[".tile"]
    for status in CoverageStatus:
        body = rules[f".tile.status-{status.value}"]
        assert f"border-color: {R._STATUS_HUE[status]}" in body
    assert "border-style: dashed" in rules[".tile.status-declared-unprobed"]


def test_stylesheet_fields_render_as_separate_blocks():
    """B12: each tile field element is its own block line."""
    assert "display: block" in _rules()[_FIELD_RULE]
