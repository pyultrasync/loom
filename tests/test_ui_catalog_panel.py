"""Hermetic catalog coverage-model tests (DASHBOARD-SPEC B12 catalog coverage).

b12-catalog-coverage-model builds the pure-logic layer: load catalog.yaml into typed
TileEntry rows across EVERY top-level section (none dropped) and resolve each entry's
status by merging results parsed from the existing scripts/catalog-doctor.sh TEXT
output. The doctor invoker is an injected callable seam — no live probe, no real
doctor, no network here; a fake returns a captured sample of the doctor's real output
shape (tests/fixtures/catalog_doctor_sample.txt). The honesty invariant under test:
absent/None/unmatched probe -> the distinct DECLARED_UNPROBED, never HEALTHY.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from loom.ui.catalog_panel import (
    CoverageStatus,
    load_catalog_entries,
    parse_doctor_output,
)

pytestmark = pytest.mark.unit

_FIXTURES = Path(__file__).parent / "fixtures"
_CATALOG = _FIXTURES / "catalog_coverage_sample.yaml"
_DOCTOR = _FIXTURES / "catalog_doctor_sample.txt"

_EXPECTED_KEYS = {
    ("services", "demo-server"),
    ("services", "demo-worker"),
    ("external", "demo-db"),
    ("observability", "logs"),
    ("external_registrations", "demo-oauth"),
    ("resources", "root"),
}


def _doctor_text() -> str:
    return _DOCTOR.read_text()


def _by_name(entries):
    return {e.name: e.status for e in entries}


def test_every_section_entry_appears_exactly_once():
    """(a) Every fixture item across every section is emitted exactly once; the
    degenerate `empty_section:` (null) is dropped without crashing."""
    entries = load_catalog_entries(_CATALOG)
    keys = [(e.section, e.name) for e in entries]
    assert set(keys) == _EXPECTED_KEYS
    assert len(keys) == len(_EXPECTED_KEYS)  # no duplicates
    assert all(e.section != "empty_section" for e in entries)


def test_probe_results_map_to_probed_statuses():
    """(b) Doctor lines map to probed statuses: OK+WARN worst-wins -> WARN,
    FAIL -> UNHEALTHY, and the external-registration WARN maps to its key."""
    status = _by_name(load_catalog_entries(_CATALOG, probe=_doctor_text))
    assert status["demo-server"] == CoverageStatus.WARN
    assert status["demo-db"] == CoverageStatus.UNHEALTHY
    assert status["demo-oauth"] == CoverageStatus.WARN


def test_unmatched_and_absent_probe_yield_declared_unprobed():
    """(c) An entry with no doctor line, a None-returning probe (doctor absent),
    and no probe provider all resolve to the distinct DECLARED_UNPROBED value."""
    probed = _by_name(load_catalog_entries(_CATALOG, probe=_doctor_text))
    assert probed["demo-worker"] == CoverageStatus.DECLARED_UNPROBED  # no doctor line
    assert probed["logs"] == CoverageStatus.DECLARED_UNPROBED
    assert probed["root"] == CoverageStatus.DECLARED_UNPROBED

    absent = _by_name(load_catalog_entries(_CATALOG, probe=lambda: None))
    assert set(absent.values()) == {CoverageStatus.DECLARED_UNPROBED}

    none_provider = _by_name(load_catalog_entries(_CATALOG))
    assert set(none_provider.values()) == {CoverageStatus.DECLARED_UNPROBED}


def test_declared_unprobed_is_distinct_from_healthy():
    """The honesty invariant: DECLARED_UNPROBED and HEALTHY are distinct enum
    values, so an unprobed tile can never be rendered as green."""
    assert CoverageStatus.DECLARED_UNPROBED != CoverageStatus.HEALTHY
    assert CoverageStatus.DECLARED_UNPROBED.value == "declared-unprobed"


def test_degenerate_empty_and_missing_sections(tmp_path):
    """(d) Empty section (null value), missing sections, and an empty document all
    load without crashing."""
    empty = tmp_path / "empty.yaml"
    empty.write_text("")
    assert load_catalog_entries(empty) == []

    partial = tmp_path / "partial.yaml"
    partial.write_text("services:\n  only:\n    notes: x\nempty_section:\n")
    entries = load_catalog_entries(partial, probe=lambda: None)
    assert [(e.section, e.name) for e in entries] == [("services", "only")]
    assert entries[0].status == CoverageStatus.DECLARED_UNPROBED
    assert entries[0].detail == "x"


def test_parse_doctor_output_ignores_summary_and_maps_tags():
    """parse_doctor_output keys by name, applies worst-wins, and ignores the
    trailing 'catalog-doctor: ...' summary line."""
    parsed = parse_doctor_output(_doctor_text())
    assert parsed["demo-server"] == CoverageStatus.WARN
    assert parsed["demo-db"] == CoverageStatus.UNHEALTHY
    assert parsed["demo-oauth"] == CoverageStatus.WARN
    assert "catalog-doctor" not in parsed
