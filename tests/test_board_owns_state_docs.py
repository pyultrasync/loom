"""Board-owns-state doc truth.

SIMULATION.md: surface-description reachability (design/hard-rules/release-one twin) -
docs/DESIGN.md and docs/PRODUCT.md state the configured board owns work
state, Plane is optional, and the owner switches are default-on.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from loom.config import Config

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[1]
DOCS = {
    "DESIGN": _ROOT / "docs" / "DESIGN.md",
    "PRODUCT": _ROOT / "docs" / "PRODUCT.md",
}
SWITCHES = ("ESCALATION_ANSWER", "OWNER_RESUME_BLOCKED")
STALE = {
    "DESIGN": (
        "**Plane owns work state",
        "Approval = Plane issue state transition",
        "Human-in-the-loop: LangGraph `interrupt()` pauses durably; a Plane state transition",
        "Approval is a Plane state transition (§6); the loom UI offers the same action.",
    ),
    "PRODUCT": (
        "Plane stays required",
        "Today's install still needs Plane",
        "with Plane as the work-state backbone",
    ),
}


def _text(key: str) -> str:
    return DOCS[key].read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("doc_key", "phrase"),
    [(key, phrase) for key, phrases in STALE.items() for phrase in phrases],
)
def test_stale_plane_required_claims_gone(doc_key: str, phrase: str) -> None:
    """No doc still claims Plane is the required work-state backbone."""
    assert phrase not in _text(doc_key)


def test_docs_say_plane_optional() -> None:
    """Every doc says Plane is optional; the rule docs name BOARD_BACKEND."""
    for key in DOCS:
        assert "Plane is optional" in _text(key)
    for key in ("DESIGN",):
        assert "BOARD_BACKEND" in _text(key)


def test_release_one_names_default_off_switches() -> None:
    """Release-one decisions and DESIGN.md name the two owner switches."""
    section = (
        _text("PRODUCT").split("## Release one decisions")[1].split("## Capability manifest")[0]
    )
    for switch in SWITCHES:
        assert f"`{switch}`" in section
    assert "Running without Plane" in section
    design = _text("DESIGN")
    for switch in SWITCHES:
        assert switch in design


def test_named_switches_are_default_on_config_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each named switch is a Config field that defaults to True."""
    for switch in SWITCHES:
        monkeypatch.delenv(switch, raising=False)
    cfg = Config()
    for switch in SWITCHES:
        assert getattr(cfg, switch.lower()) is True


_DEFAULT_DOCS = {
    "DESIGN": _ROOT / "docs" / "DESIGN.md",
    "PRODUCT": _ROOT / "docs" / "PRODUCT.md",
    "README": _ROOT / "README.md",
    "SETUP": _ROOT / "docs" / "SETUP.md",
}
LOCAL_DEFAULT = {
    "DESIGN": "over loom's own database; the blank default)",
    "PRODUCT": "`BOARD_BACKEND=local` (the blank default)",
    "README": "`local` (loom's own database, the default when unset)",
    "SETUP": "a blank value means local",
}
STALE_PLANE_DEFAULT = {
    "DESIGN": "`plane` (the blank default)",
    "PRODUCT": "(the blank default) uses Plane",
    "README": "(self-hosted Plane, the default when unset)",
    "SETUP": "A blank value means plane",
}


def _flat(key: str) -> str:
    return " ".join(_DEFAULT_DOCS[key].read_text(encoding="utf-8").split())


@pytest.mark.parametrize("doc_key", sorted(_DEFAULT_DOCS))
def test_docs_say_blank_board_means_local(doc_key: str) -> None:
    """SIMULATION.md: surface-description reachability (board-default twin) - each doc
    names local as the blank BOARD_BACKEND default; none still says blank means Plane."""
    text = _flat(doc_key)
    assert LOCAL_DEFAULT[doc_key] in text
    assert STALE_PLANE_DEFAULT[doc_key] not in text


def test_setup_explains_local_board_ship_approval() -> None:
    """SIMULATION.md: surface-description reachability (board-default twin) - SETUP
    section 6 names both local-board ship-approval routes."""
    section = _flat("SETUP").split("## 6. Running without Plane")[1]
    assert "`knob:SHIP_APPROVAL`" in section
    assert "Approve button" in section
    assert "ship gate" in section
