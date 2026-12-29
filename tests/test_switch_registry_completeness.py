"""Registry completeness guard: every default-off bool Config knob is registered in
SWITCH_REGISTRY or exempted in SWITCH_EXEMPTIONS with a reason.

SIMULATION observability lens (B48 no-silent-seams): a default-off switch absent from
the registry is a silent seam the fire-evidence report can never surface. Hermetic:
the env is touched only through monkeypatch, config() and its cache are never used,
no network. Candidates are reflected from Config's dataclass fields, never hand-listed.
"""

import dataclasses
from datetime import date
from typing import get_type_hints

import pytest

from loom import switch_registry
from loom.config import Config
from loom.core import events

pytestmark = pytest.mark.unit


def _default_off_bool_knobs(monkeypatch) -> set[str]:
    hints = get_type_hints(Config)
    knobs: set[str] = set()
    for f in dataclasses.fields(Config):
        if hints[f.name] is not bool:
            continue
        monkeypatch.delenv(f.name.upper(), raising=False)
        val = f.default_factory()
        if val is False:
            knobs.add(f.name.upper())
    return knobs


def _uncovered(candidates, registry, exemptions) -> set[str]:
    return candidates - set(registry) - set(exemptions)


def test_every_default_off_bool_is_registered_or_exempt(monkeypatch):
    """Observability lens (B48): no default-off bool knob is left unregistered."""
    candidates = _default_off_bool_knobs(monkeypatch)
    assert _uncovered(
        candidates, switch_registry.SWITCH_REGISTRY, switch_registry.SWITCH_EXEMPTIONS
    ) == set()


def test_candidates_are_reflected_not_listed(monkeypatch):
    """Observability lens (B48): candidates come from Config, default-true knobs excluded."""
    candidates = _default_off_bool_knobs(monkeypatch)
    assert candidates
    assert "MERGE_GATE_DETERMINISTIC" in candidates
    assert "RECONCILER_SUBSTRATE_REPAUSE" not in candidates
    assert "COOKIE_SECURE" not in candidates


def test_registry_and_exemptions_disjoint_and_reasons_nonempty(monkeypatch):
    """Observability lens (B48): an exemption is a reasoned, real candidate, never a registry twin."""
    candidates = _default_off_bool_knobs(monkeypatch)
    registry = switch_registry.SWITCH_REGISTRY
    exemptions = switch_registry.SWITCH_EXEMPTIONS
    assert set(registry) & set(exemptions) == set()
    for knob, reason in exemptions.items():
        assert reason.strip(), knob
        assert knob in candidates, knob


def test_entries_carry_typed_landing_date_and_event():
    """Observability lens (B48): every record has an ISO landed_at and a real events.py kind."""
    kinds = {v for k, v in vars(events).items() if k.startswith("event_")}
    for key, rec in switch_registry.SWITCH_REGISTRY.items():
        date.fromisoformat(rec.landed_at)
        assert rec.fire_event in kinds, key
        assert rec.knob == key


@pytest.mark.slow
def test_new_entries_report_no_recording_point(tmp_path):
    """Observability lens (B48): unwired switches surface as no recording point, never silent."""
    registry = switch_registry.SWITCH_REGISTRY
    unwired = [k for k in registry if k != "PROGRAM_SCENARIO_REGRESSION_HALT"]
    status = switch_registry.surface_dormant_decisions()
    for knob in unwired:
        assert status[knob] == switch_registry.STATUS_NO_RECORDING_POINT, knob
    report = switch_registry.classify_switch_fires(
        registry, tmp_path / "absent.jsonl", now=lambda: 0.0
    )
    by_knob = {row.knob: row.fire_class for row in report.rows}
    for knob in unwired:
        assert by_knob[knob] == switch_registry.CLASS_NO_RECORDING_POINT, knob


def test_dropping_an_entry_is_caught(monkeypatch):
    """Observability lens (B48) negative case: deleting any one record turns the guard red."""
    candidates = _default_off_bool_knobs(monkeypatch)
    registry = switch_registry.SWITCH_REGISTRY
    # Only default-off entries are guarded; a registered default-on switch (flipped on,
    # registry record not yet retired) is not a candidate, so dropping it is not a gap.
    guarded = [k for k in registry if k in candidates]
    assert guarded
    for knob in guarded:
        reg ={k: v for k, v in registry.items() if k != knob}
        assert _uncovered(candidates, reg, switch_registry.SWITCH_EXEMPTIONS) == {knob}
