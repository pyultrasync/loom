"""README current-truth parity.

SIMULATION.md: surface-description reachability (README twin) - every capability in
the docs/PRODUCT.md manifest is named in README.md by title and backticked id, the
README links the setup document of record, and the stale pre-design claims are gone.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.test_product_surface import _load_doc, _load_manifest

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[1]
_README = _ROOT / "README.md"
_CAPABILITIES = _ROOT / "docs" / "CAPABILITIES-AND-LIMITS.md"
_CAPABILITIES_LINK = "](docs/CAPABILITIES-AND-LIMITS.md)"
_SETUP_LINK = "](docs/SETUP.md)"
_SETUP_DOC = _ROOT / "docs" / "SETUP.md"
_STALE_CLAIMS = (
    "pre-design",
    "Multi-user from the first commit",
    "self-hosted Plane as the work-state backbone",
    "today's install still needs it",
    "approval interface is still being built",
    "approval interface is being built",
    "approval interface is still in progress",
    "approval interface is in progress",
    "approval interface is built, on by default, and not yet proven by a live run",
    "approval path is built and tested, but not yet proven by a live run",
    "approval buttons used below are built and tested, but not yet proven by a live run",
    "merged pull request and a proof naming",
)
_APPROVAL_BUILT = "approval interface is built and on by default"
_LIVE_RUN = (
    "On 29 December 2026, one full run of one small change, on a repository of our own, went "
    "from Approve on the run page to a merged pull request of the approved commit."
)
_MANIFEST_APPROVAL = (
    "loom's own interface is the approval surface and page approval is always on"
)
_UNTOUCHED_ROWS = (
    "| Fernet-encrypted secret vault | `secret-vault` | `loom.auth.vault` |",
    "| Fleet drain-and-restart | `fleet-drain` | `loom.fleet_drain` |",
)
_QUICKSTART_DOC = _ROOT / "docs" / "QUICKSTART.md"
_OPENING_STATEMENTS = {
    "promise": (
        "loom plans and builds a change on your own repository and shows you the diff on its "
        "own page before any pull request exists. One Approve of that exact commit delivers a "
        "merged pull request, and when the brief declares use cases a proof naming what merged "
        "and which commands ran follows on a later server pass."
    ),
    "asks again": (
        "loom asks again if the commit changes after your approval or if the change could not "
        "be shown."
    ),
    "live run": _LIVE_RUN,
    "quick start link": "[quick start](docs/QUICKSTART.md)",
}


def _flat(text: str) -> str:
    """Collapse whitespace so a claim wrapped over two lines still matches."""
    return " ".join(text.split())


def _stale_claims(text: str) -> list[str]:
    """The refused claims the given document text still carries."""
    flat = _flat(text)
    return [claim for claim in _STALE_CLAIMS if claim in flat]


def _missing_from_opening(readme: str) -> list[str]:
    """Names of the required statements absent before the first section heading. The `# `
    title line is part of the opening."""
    opening = _flat(readme.split("\n## ", 1)[0])
    return [name for name, text in _OPENING_STATEMENTS.items() if text not in opening]


def _readme() -> str:
    return _README.read_text(encoding="utf-8")


def _capabilities() -> str:
    return _CAPABILITIES.read_text(encoding="utf-8")


def test_readme_names_every_manifest_capability():
    """SIMULATION.md: surface-description reachability (README twin) - the README links the
    capabilities page, and that page names every manifest capability by title and id."""
    assert _CAPABILITIES_LINK in _readme()
    text = _capabilities()
    for c in _load_manifest(_load_doc()):
        assert f"`{c['id']}`" in text, f"capabilities page missing id `{c['id']}`"
        assert c["title"] in text, f"capabilities page missing title {c['title']!r}"


def test_readme_links_existing_setup_doc():
    assert _SETUP_LINK in _readme(), f"README.md missing link {_SETUP_LINK!r}"
    assert _SETUP_DOC.is_file(), f"linked setup doc {_SETUP_DOC} does not exist"


def test_readme_drops_stale_claims():
    assert _stale_claims(_readme()) == []


def test_readme_says_configured_board_owns_work_state():
    """Surface-description reachability (README twin): the README names the configured
    board as the work-state owner and says Plane is optional."""
    text = _readme()
    assert "`BOARD_BACKEND`" in text
    assert "Plane is optional." in text


def test_untouched_rows_byte_identical():
    """SIMULATION.md: surface-description reachability (README twin) - the vault and
    fleet-drain rows stay byte-identical on the capabilities page."""
    lines = _capabilities().splitlines()
    for row in _UNTOUCHED_ROWS:
        assert row in lines, row


def test_readme_states_approval_interface_built():
    """SIMULATION.md: surface-description reachability (README twin) - the README says
    loom's approval interface is built and on by default; the product document records
    the same surface with page approval always on."""
    assert _APPROVAL_BUILT in _flat(_readme())
    assert _MANIFEST_APPROVAL in _flat(_load_doc())


@pytest.mark.parametrize(
    "old",
    [
        "approval interface is still being built",
        "approval interface is being built",
        "approval interface is still in progress",
        "approval interface is in progress",
        "approval\n  interface is still being built",
        "approval interface is built, on by default, and not yet proven by a live run",
    ],
)
def test_returned_approval_being_built_claim_is_refused(old):
    """SIMULATION.md: surface-description reachability (README twin) - an in-memory
    README whose approval line reverts to the old claim is refused, wrapped or not."""
    flat = _flat(_readme())
    assert flat.count(_APPROVAL_BUILT) == 1
    assert _stale_claims(flat.replace(_APPROVAL_BUILT, old)) == [_flat(old)]


@pytest.mark.parametrize(
    ("doc", "new", "old"),
    [
        (_README, _LIVE_RUN,
         "approval path is built and tested, but not yet proven by a live run"),
        (_QUICKSTART_DOC, _LIVE_RUN,
         "approval buttons used below are built and tested, but not yet proven by a live run"),
        (_README, "merged pull request, and when the brief declares use cases a proof naming",
         "merged pull request and a proof naming"),
    ],
)
def test_returned_approve_to_merge_claim_is_refused(doc, new, old):
    """SIMULATION.md: surface-description reachability (README twin) - the README and the
    quick start carry the new wording once, and going back to the old claim is refused."""
    flat = _flat(doc.read_text(encoding="utf-8"))
    assert flat.count(new) == 1
    assert _stale_claims(flat) == []
    assert _stale_claims(flat.replace(new, old)) == [old]


def test_other_being_built_claims_are_not_refused():
    """SIMULATION.md: surface-description reachability (README twin) - the refusal is
    specific to the approval interface."""
    assert _stale_claims("The MCP layer is still being built.") == []


def test_opening_leads_with_one_informed_approval():
    """SIMULATION.md: surface-description reachability (README twin) - the opening carries
    the promise, the ask-again condition, the live-run statement and a working link."""
    assert _missing_from_opening(_readme()) == []
    assert _QUICKSTART_DOC.is_file()


@pytest.mark.parametrize("name", list(_OPENING_STATEMENTS))
def test_statement_moved_out_of_the_opening_is_refused(name):
    """SIMULATION.md: surface-description reachability (README twin) - an in-memory README
    that states it only after the first section heading is refused by name."""
    statement = _OPENING_STATEMENTS[name]
    opening, rest = _readme().split("\n## ", 1)
    moved = f"{_flat(opening).replace(statement, '')}\n## {rest}\n{statement}\n"
    assert statement in _flat(moved)
    assert _missing_from_opening(moved) == [name]


def test_lineage_and_board_text_sit_below_the_opening():
    """SIMULATION.md: surface-description reachability (README twin) - the promise is the
    first prose after the title block; the board settings text is kept, lower down."""
    flat = _flat(_readme())
    before = _readme().split("loom plans and builds", 1)[0]
    assert all(not line or line.lstrip().startswith("<") for line in before.splitlines())
    assert _OPENING_STATEMENTS["promise"] in flat
    end = flat.index(_OPENING_STATEMENTS["quick start link"])
    for kept in ("`BOARD_BACKEND`", "unless `SHIP_APPROVAL=auto`"):
        assert flat.index(kept) > end, kept
