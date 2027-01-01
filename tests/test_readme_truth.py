"""README facts.

SIMULATION.md: surface-description reachability (README twin) - every capability in
the docs/PRODUCT.md manifest is named in docs/CAPABILITIES-AND-LIMITS.md by title and
backticked id, the README links that page and the setup document of record, the README's
example brief loads, its results are those of docs/RESULTS.md, and the links resolve.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from loom.plan.contracts import ProgramBrief
from loom.ui.programs_router import STATUS_AWAITING_COMPLETION
from tests.test_product_surface import _load_doc, _load_manifest
from tests.test_setup_doc import _strip_fences

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[1]
_README = _ROOT / "README.md"
_CAPABILITIES = _ROOT / "docs" / "CAPABILITIES-AND-LIMITS.md"
_QUICKSTART = _ROOT / "docs" / "QUICKSTART.md"
_RESULTS = _ROOT / "docs" / "RESULTS.md"
_CAPABILITIES_LINK = "](docs/CAPABILITIES-AND-LIMITS.md)"
_SETUP_LINK = "](docs/SETUP.md)"
_SETUP_DOC = _ROOT / "docs" / "SETUP.md"


def _flat(text: str) -> str:
    """Collapse whitespace so a claim wrapped over two lines still matches."""
    return " ".join(text.split())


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


def test_readme_example_brief_loads():
    """The JSON brief shown in the README is one the program planner accepts."""
    block = re.search(r"```json\n(.*?)```", _readme(), re.DOTALL)
    assert block
    ProgramBrief.model_validate(json.loads(block[1]))


def test_readme_results_match_the_results_page():
    """The test count, the time to merge and the pull request number are the recorded ones."""
    readme, results = _flat(_readme()), _flat(_RESULTS.read_text(encoding="utf-8"))
    for shown, recorded in (
        (r"The (\d+) tests passed", r"(\d+) passed"),
        (r"(\d+ minutes \d+ seconds) after the approval",) * 2,
        (r"pull request: (OWNER/REPO#\d+)",) * 2,
    ):
        assert re.search(shown, readme)[1] == re.search(recorded, results)[1]


def _section(page: str, heading: str) -> str:
    """The text under one `## ` heading. Fenced `## ` lines are not headings, so a section ends
    only at a `## ` line outside a fence."""
    body: list[str] = []
    inside = in_fence = False
    for line in page.splitlines():
        if line.startswith("```"):
            in_fence = not in_fence
        elif line.startswith("## ") and not in_fence:
            inside = line == f"## {heading}"
            continue
        if inside:
            body.append(line)
    assert body, f"no section {heading!r}"
    return "\n".join(body)


def _anchors(page: str) -> set[str]:
    """GitHub's heading anchors: lower case, punctuation dropped, spaces to hyphens, and -1,
    -2 and so on for a repeated heading."""
    seen: dict[str, int] = {}
    anchors: set[str] = set()
    for heading in re.findall(r"^#{1,6} (.+)$", _strip_fences(page), flags=re.MULTILINE):
        slug = re.sub(r"[^\w\- ]", "", heading.strip().lower()).replace(" ", "-")
        count = seen.get(slug, 0)
        seen[slug] = count + 1
        anchors.add(f"{slug}-{count}" if count else slug)
    return anchors


def _broken_links(page: Path, text: str) -> list[str]:
    """The link targets in `text`, read as the content of `page`, that do not resolve. A web
    address is checked for its form only, with no network."""
    broken: list[str] = []
    for target in re.findall(r"\]\(([^)\s]+)\)", _strip_fences(text)):
        parts = urlsplit(target)
        if parts.scheme:
            ok = parts.scheme == "https" and bool(parts.netloc)
        else:
            path = page.parent / parts.path if parts.path else page
            ok = path.is_file() and (
                not parts.fragment
                or parts.fragment in _anchors(path.read_text(encoding="utf-8")))
        if not ok:
            broken.append(target)
    return broken


@pytest.mark.parametrize(
    "page", [_README, _RESULTS, _CAPABILITIES, _QUICKSTART], ids=lambda p: p.name)
def test_page_links_resolve(page):
    text = page.read_text(encoding="utf-8")
    assert "](" in text
    assert _broken_links(page, text) == []


def test_broken_links_are_refused():
    good = "[a](#proof-file) [b](../README.md#safety) [c](https://example.com/x)"
    bad = ["no-such-page.md", "../README.md#no-such-heading", "#no-such-heading", "https:///x"]
    text = good + "".join(f" [d]({target})" for target in bad)
    assert _broken_links(_RESULTS, text) == bad


def test_anchors_follow_github_rules():
    page = "# A `b`: c-d, e?\n## Same\n```text\n## fenced\n```\n## Same\n"
    assert _anchors(page) == {"a-b-c-d-e", "same", "same-1"}


def test_capabilities_page_points_at_results_and_states_the_two_facts():
    """The evidence pointer names the results page, and the page names each repair that can
    change the commit after approval and the label the program page shows until the proof."""
    text = _capabilities()
    assert "](RESULTS.md#measured-results)" in text
    steps = _flat(_section(text, "Steps in detail"))
    for fact in ("second review", "lint and test repair", "frozen-file guard",
                 "failed CI check", STATUS_AWAITING_COMPLETION):
        assert fact in steps, fact
