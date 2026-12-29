"""SIMULATION.md: E14 (environment/provisioning gap) — setup document-of-record claims guard.

docs/SETUP.md tags every inline code span with one of path/make/launchd/knob/cmd.
These tests check every tagged reference against the tree so a stale setup
claim fails here instead of on a fresh machine. Stdlib plus yaml only; the
loom package is never imported.
"""

from __future__ import annotations

import plistlib
import re
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parent.parent
_DOC = _ROOT / "docs" / "SETUP.md"
_PREFIXES = ("path", "make", "launchd", "knob", "cmd")
_SECTIONS = (
    "## 1. Prerequisites",
    "## 2. Outside accounts and registrations",
    "## 3. Configuration",
    "## 4. Starting the services",
    "## 5. Verification",
)
_FLOORS = {"path": 8, "make": 2, "launchd": 2, "knob": 10}


def _strip_fences(text: str) -> str:
    """Drop fenced code blocks (and the fence lines themselves)."""
    out: list[str] = []
    in_fence = False
    for line in text.splitlines():
        if line.strip().startswith("```"):
            in_fence = not in_fence
            continue
        if not in_fence:
            out.append(line)
    return "\n".join(out)


def _spans(text: str) -> list[str]:
    return re.findall(r"`([^`\n]+)`", _strip_fences(text))


def _classify(spans: list[str]) -> tuple[dict[str, list[str]], list[str]]:
    refs: dict[str, list[str]] = {}
    untagged: list[str] = []
    for span in spans:
        prefix, sep, value = span.partition(":")
        if sep and prefix in _PREFIXES and value.strip():
            refs.setdefault(prefix, []).append(value.strip())
        else:
            untagged.append(span)
    return refs, untagged


def _make_targets() -> set[str]:
    targets: set[str] = set()
    for line in (_ROOT / "Makefile").read_text().splitlines():
        if line.startswith(("\t", " ", "#")) or ":" not in line or ":=" in line:
            continue
        targets.update(line.split(":", 1)[0].split())
    return targets


def _launchd_labels() -> set[str]:
    labels: set[str] = set()
    for plist in sorted((_ROOT / "deploy" / "launchd").glob("*.plist")):
        with plist.open("rb") as fh:
            labels.add(plistlib.load(fh)["Label"])
    return labels


def _knobs() -> set[str]:
    data = yaml.safe_load((_ROOT / "env-registry.yaml").read_text()) or {}
    return set(data.get("knobs") or {})


def _missing(refs: dict[str, list[str]]) -> list[str]:
    missing: list[str] = []
    missing += [f"path:{x}" for x in refs.get("path", []) if not (_ROOT / x).exists()]
    make_targets = _make_targets()
    missing += [f"make:{x}" for x in refs.get("make", []) if x not in make_targets]
    labels = _launchd_labels()
    missing += [f"launchd:{x}" for x in refs.get("launchd", []) if x not in labels]
    knobs = _knobs()
    missing += [f"knob:{x}" for x in refs.get("knob", []) if x not in knobs]
    return missing


def _floor_failures(refs: dict[str, list[str]]) -> list[str]:
    failures: list[str] = []
    for cat, floor in _FLOORS.items():
        n = len(refs.get(cat, []))
        if n < floor:
            failures.append(f"{cat}: {n} < floor {floor}")
    return failures


def test_doc_exists_with_ordered_sections() -> None:
    """The five section headings appear verbatim and in strictly increasing order."""
    lines = _DOC.read_text().splitlines()
    last = -1
    for heading in _SECTIONS:
        assert heading in lines, f"docs/SETUP.md is missing heading: {heading!r}"
        idx = lines.index(heading)
        assert idx > last, f"docs/SETUP.md heading out of order: {heading!r}"
        last = idx


def test_every_code_span_is_tagged() -> None:
    _refs, untagged = _classify(_spans(_DOC.read_text()))
    assert untagged == [], f"untagged code spans in docs/SETUP.md: {untagged}"


def test_every_reference_exists_in_tree() -> None:
    refs, _untagged = _classify(_spans(_DOC.read_text()))
    missing = _missing(refs)
    assert missing == [], f"docs/SETUP.md names references absent from the tree: {missing}"


def test_reference_count_floors() -> None:
    refs, _untagged = _classify(_spans(_DOC.read_text()))
    assert _floor_failures(refs) == []


def test_gutted_doc_fails_floor() -> None:
    """Degenerate: a document with no spans fails every floor category."""
    failures = _floor_failures(_classify(_spans("# x\n"))[0])
    assert failures
    for cat in ("path", "make", "launchd", "knob"):
        assert any(f.startswith(f"{cat}:") for f in failures), cat


def test_missing_reference_is_named() -> None:
    """Absent references are listed as category:value in the fixed order."""
    result = _missing(
        {
            "path": ["no/such/file.md"],
            "knob": ["NO_SUCH_KNOB"],
            "make": ["no-such-target"],
            "launchd": ["com.loom.nope"],
        }
    )
    assert result == [
        "path:no/such/file.md",
        "make:no-such-target",
        "launchd:com.loom.nope",
        "knob:NO_SUCH_KNOB",
    ]


def test_fenced_and_untagged_spans() -> None:
    """Fenced blocks are skipped; a bare span is reported as untagged."""
    refs, untagged = _classify(_spans("`foo`\n```\n`path:x`\n```\n`cmd:ls`"))
    assert untagged == ["foo"]
    assert refs == {"cmd": ["ls"]}


def test_extractors_read_real_sources() -> None:
    """The extractors read the real Makefile, plists and registry, not empty sets."""
    targets = _make_targets()
    assert "serve" in targets
    assert "deploy-restart" in targets
    assert {"com.loom.server", "com.loom.watchdog"} <= _launchd_labels()
    assert "PLANE_API_TOKEN" in _knobs()


_NO_PLANE_HEADING = "## 6. Running without Plane"
_NO_PLANE_SPANS = (
    "cmd:BOARD_BACKEND=local",
    "knob:BOARD_BACKEND",
    "knob:ESCALATION_ANSWER",
    "knob:OWNER_RESUME_BLOCKED",
)


def test_no_plane_section_names_backend_and_switches() -> None:
    """SIMULATION.md E14: the no-Plane section sets BOARD_BACKEND=local and tags each switch."""
    lines = _DOC.read_text().splitlines()
    assert _NO_PLANE_HEADING in lines, f"docs/SETUP.md is missing heading: {_NO_PLANE_HEADING!r}"
    start = lines.index(_NO_PLANE_HEADING) + 1
    end = next((i for i in range(start, len(lines)) if lines[i].startswith("## ")), len(lines))
    section = "\n".join(lines[start:end])
    spans = set(_spans(section))
    missing = [s for s in _NO_PLANE_SPANS if s not in spans]
    assert missing == [], f"no-Plane section lacks tagged spans: {missing}"
    assert "on by default" in section
