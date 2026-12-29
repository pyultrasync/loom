"""catalogd schema over the CAPTURED live catalogs of both repos (B46 step 1).

The fixtures are the real catalog.yaml files, captured 2026-08-21 — the exact
shapes two cascade attempts failed to parse with a closed schema. Unknown keys
must be collected loudly, never refused and never silently dropped."""
from __future__ import annotations

import pathlib
import textwrap

import pytest

from loom.catalogd import load_catalog

pytestmark = pytest.mark.unit

_FIX = pathlib.Path(__file__).resolve().parent / "fixtures" / "catalogd"


def test_live_loom_catalog_parses():
    res = load_catalog(_FIX / "loom-catalog-2026-08-21.yaml")
    assert set(res.catalog.services) == {"loom-server", "loom-watchdog"}
    assert res.catalog.services["loom-server"].optional is True
    hc = res.catalog.services["loom-server"].health
    assert {c.type for c in hc} == {"http", "launchctl", "heartbeat"}
    assert res.catalog.external["plane-ce"].kind == "docker-compose"
    assert "plane-webhook" in res.catalog.external_registrations
    assert res.catalog.observability.ui  # loom lists /ui/ routes
    assert res.clean, res.warnings  # today's live loom catalog is fully known


_ROOT_CATALOG = pathlib.Path(__file__).resolve().parents[1] / "catalog.yaml"


def test_root_catalog_marks_plane_optional():
    """B46 catalogd schema over the root catalog: plane-ce is optional (BOARD_BACKEND=local
    needs no Plane), using the same `optional: true` convention as services."""
    plane = load_catalog(_ROOT_CATALOG).catalog.external["plane-ce"]
    assert plane.optional is True
    assert plane.kind == "docker-compose"


def test_unknown_top_level_section_warns_never_refuses(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text(textwrap.dedent("""
        services:
          x:
            health:
              - {type: http, target: "http://localhost:1/", expect: 200}
        quantum_teleporters:
          pad-a: {coords: "1,2"}
    """))
    res = load_catalog(p)
    assert "x" in res.catalog.services
    assert any("quantum_teleporters" in w for w in res.warnings)


def test_unknown_health_type_and_field_warn(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text(textwrap.dedent("""
        services:
          x:
            frobnication_level: 11
            health:
              - {type: port-coherence, target: "http://a/ vs http://b/"}
    """))
    res = load_catalog(p)
    assert any("unknown check type 'port-coherence'" in w for w in res.warnings)
    assert any("unknown field 'frobnication_level'" in w for w in res.warnings)


def test_degenerate_shapes():
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        empty = pathlib.Path(d) / "empty.yaml"
        empty.write_text("")
        res = load_catalog(empty)          # empty file -> empty catalog, clean
        assert res.clean and not res.catalog.services
        bad = pathlib.Path(d) / "bad.yaml"
        bad.write_text("- just\n- a\n- list\n")
        with pytest.raises(TypeError, match="mapping"):
            load_catalog(bad)              # non-mapping root = corrupt, loud
    with pytest.raises(FileNotFoundError):
        load_catalog(pathlib.Path(d) / "gone.yaml")
