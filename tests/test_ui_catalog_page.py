"""Hermetic /ui/catalog coverage-page tests (DASHBOARD-SPEC B12 catalog coverage).

The page renders one status-colored tile per entry the SHIPPED coverage model
(loom.ui.catalog_panel.load_catalog_entries) returns — every top-level catalog
section, nothing dropped — via the --pus-* design tokens, with declared-unprobed
visually distinct from healthy/unhealthy (the honesty invariant). Route tests go
through the REAL app assembly (configure_ui — TRAPS #151: never a self-mounted
router) and are fixture-driven through the model's injected probe seam: no live
network probe, no real doctor/catalogd invocation.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from loom.storage import init_db, make_engine
from loom.ui import routes as R
from loom.ui.bus import EventBus
from loom.ui.catalog_panel import CoverageStatus, TileEntry, load_catalog_entries
from loom.ui.routes import configure_ui, render_catalog

pytestmark = pytest.mark.unit

_FIXTURES = Path(__file__).parent / "fixtures"
_CATALOG = _FIXTURES / "catalog_coverage_sample.yaml"


def _probe() -> str:
    """Hand-built doctor sample: one HEALTHY (demo-server), one UNHEALTHY
    (demo-db), rest unprobed — exercises status variety deterministically."""
    return "  [OK] demo-server: http ok\n  [FAIL] demo-db: connection refused\n"


def _client(tmp_path, monkeypatch, *, authed=True, probe=None):
    if authed:
        monkeypatch.setattr(R, "resolve_session", lambda *a, **k: object())
        import loom.server.sessions as S
        monkeypatch.setattr(S, "resolve_session", lambda *a, **k: object())
    monkeypatch.setattr(R, "_CATALOG_PATH", _CATALOG)
    monkeypatch.setattr(R, "_catalog_probe", probe or (lambda: None))
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    app = FastAPI()
    configure_ui(app, bus=EventBus(), engine=engine)
    return TestClient(app)


def test_catalog_route_requires_session(tmp_path, monkeypatch):
    """B12: anonymous GET /ui/catalog 303s to login, exactly like /ui/ (F1)."""
    client = _client(tmp_path, monkeypatch, authed=False)
    resp = client.get("/ui/catalog", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/auth/github"


def test_catalog_renders_one_tile_per_model_entry(tmp_path, monkeypatch):
    """B12/TRAPS #151: through the REAL app assembly, exactly one tile per entry
    the coverage model returns for the fixture — every section present, the
    degenerate null section dropped. Count follows the model, not hand YAML."""
    client = _client(tmp_path, monkeypatch, probe=_probe)
    html = client.get("/ui/catalog").text
    expected = len(load_catalog_entries(_CATALOG, probe=_probe))
    assert html.count('data-status="') == expected
    for section in ("services", "external", "observability",
                    "external_registrations", "resources"):
        assert f'data-section="{section}"' in html
    assert "empty_section" not in html


def test_catalog_page_reachable_via_nav_link(tmp_path, monkeypatch):
    """B12: the minimal nav entry to reach /ui/catalog is present."""
    html = _client(tmp_path, monkeypatch).get("/ui/catalog").text
    assert 'href="/ui/catalog"' in html


def test_render_maps_each_status_to_distinct_class_and_token():
    """B12 honesty invariant: render_catalog maps every CoverageStatus to a
    distinct semantic class + existing --pus-* token; declared-unprobed is the
    dim/neutral token and NEVER the healthy green."""
    entries = [
        TileEntry("services", "svc-ok", "d", CoverageStatus.HEALTHY),
        TileEntry("services", "svc-warn", "d", CoverageStatus.WARN),
        TileEntry("external", "svc-bad", "d", CoverageStatus.UNHEALTHY),
        TileEntry("resources", "svc-unprobed", "d", CoverageStatus.DECLARED_UNPROBED),
    ]
    html = render_catalog(entries)
    assert 'data-status="healthy"' in html
    assert 'data-status="warn"' in html
    assert 'data-status="unhealthy"' in html
    assert 'data-status="declared-unprobed"' in html
    assert "status-declared-unprobed" in html
    assert "status-healthy" in html and "status-unhealthy" in html
    assert "var(--pus-success)" in html
    assert "var(--pus-text-dim)" in html
    # unprobed is never green: exactly one success token (the single healthy tile)
    assert html.count("var(--pus-success)") == 1


def test_render_uses_tokens_not_color_literals():
    """B12: no raw hex status literal — coloring is only via --pus-* tokens."""
    html = render_catalog([TileEntry("s", "n", "d", CoverageStatus.HEALTHY)])
    assert "#22c55e" not in html and "#ef4444" not in html


def test_render_escapes_entry_fields():
    """B12: injection-safe — a <script> in an entry field is escaped."""
    html = render_catalog([TileEntry("s", "<script>x</script>", "d",
                                     CoverageStatus.DECLARED_UNPROBED)])
    assert "<script>" not in html
