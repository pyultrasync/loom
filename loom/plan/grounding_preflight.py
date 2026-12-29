"""Deterministic, zero-token grounding pre-check.

Pure filesystem+textual verification of the factual claims a ProgramBrief makes
about its target repo: every backtick-quoted token in goal/constraints/use-cases is
classified (repo path | dotted module | function-or-command name) and verified
against the handed checkout on disk; explicit must-exist / does-not-exist
assertions are checked for truth. Emits one typed GroundingFinding per mismatch
carrying the exact claim string and concrete repo evidence, so the ~ten wasted
program-4 planning rounds are caught by code, not a planner round later. NO
model/LLM/network call. Standalone at HEAD; a sibling plan
(wire-grounding-preflight-refusal) wires it into planner invocation. Pure: reads
only checkout_root (no ambient cwd), emits nothing (the caller emits events).
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

from loom.plan.contracts import ProgramBrief

#: The ONE regex — over genuinely unstructured brief prose (determinism doctrine
#: permits regex only for free text): every backtick-delimited token.
_BACKTICK_RE = re.compile(r"`([^`]+)`")

#: Extensions a bare (slash-less) token is treated as a repo PATH by.
_PATH_EXTS = (".py", ".md", ".json", ".yaml", ".yml", ".toml", ".sh", ".html", ".txt", ".cfg")

#: A dotted-module token: >=2 identifier segments, no spaces/parens.
_DOTTED_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)+$")

#: `-m <module>` inside a command token.
_DASH_M_RE = re.compile(r"-m\s+([A-Za-z_][\w.]*)")

#: Pinned existence-assertion phrases (exact lowercase substring on the segment).
_NEG_PHRASES = ("does not exist", "do not exist", "must not exist", "should not exist")
_POS_PHRASES = ("must exist", "must already exist", "should exist")

Kind = Literal[
    "missing_path", "missing_module", "unfindable_name",
    "false_must_exist", "false_does_not_exist",
]


class GroundingFinding(BaseModel):
    """One repo-contradicted claim: the exact backtick token, the dotted brief-field
    path it appeared in, its kind, and concrete repo evidence (path checked / search
    performed / what was found)."""

    model_config = ConfigDict(extra="forbid")

    claim: str
    field: str
    kind: Kind
    evidence: str


def _dotted_to_rel(dotted: str, root: Path) -> str | None:
    base = dotted.replace(".", "/")
    for cand in (f"{base}.py", f"{base}/__init__.py"):
        if (root / cand).is_file():
            return cand
    return None


def _find_name(token: str, root: Path) -> tuple[bool, int]:
    """Deterministic filesystem walk: True iff `token` appears verbatim in any *.py
    file under root. Returns (found, files_scanned); on a hit the count is partial
    (unused in evidence), on a miss it is the full, deterministic total."""
    scanned = 0
    for p in sorted(root.rglob("*.py")):
        scanned += 1
        try:
            if token in p.read_text(encoding="utf-8"):
                return True, scanned
        except (OSError, UnicodeDecodeError):
            continue
    return False, scanned


def _present(token: str, root: Path) -> tuple[str, bool, str]:
    """Return (kind_tag in {'path','module','name'}, present, evidence) for one token."""
    t = token.strip()
    if " " in t:  # command line
        m = _DASH_M_RE.search(t)
        if m:
            mod = m.group(1)
            rel = _dotted_to_rel(mod, root)
            return ("module", rel is not None,
                    f"module {mod!r}: {rel or 'no ' + mod.replace('.', '/') + '.py|/__init__.py'}")
        return ("name", True, "external command line — not a repo artifact")
    if "/" in t or t.endswith(_PATH_EXTS):
        rel = t.rstrip("/")
        exists = (root / rel).exists()
        return ("path", exists, f"path {rel!r} {'exists' if exists else 'not found'} under checkout")
    if _DOTTED_RE.match(t) and (root / t.split(".")[0]).exists():
        rel = _dotted_to_rel(t, root)
        return ("module", rel is not None, f"module {t!r}: {rel or 'unresolved on disk'}")
    found, scanned = _find_name(t, root)
    return ("name", found,
            f"name {t!r}: {'found in repo' if found else f'no match in {scanned} .py file(s)'}")


def _polarity(text: str) -> str:
    low = text.lower()
    if any(p in low for p in _NEG_PHRASES):
        return "neg"
    if any(p in low for p in _POS_PHRASES):
        return "pos"
    return "none"


def _segments(brief: ProgramBrief) -> list[tuple[str, str]]:
    """Ordered (field_path, text) claim-bearing segments — deterministic order."""
    segs: list[tuple[str, str]] = [("goal", brief.goal)]
    for i, c in enumerate(brief.constraints):
        segs.append((f"constraints[{i}]", c))
    for i, uc in enumerate(brief.use_cases):
        segs.append((f"use_cases[{i}].scenario", uc.scenario))
        segs.append((f"use_cases[{i}].expected_outcome", uc.expected_outcome))
    return segs


_MISSING_KIND = {"path": "missing_path", "module": "missing_module", "name": "unfindable_name"}


def check_grounding(brief: ProgramBrief, checkout_root: str | Path) -> list[GroundingFinding]:
    """Pure, zero-token grounding check. Returns one GroundingFinding per claim the
    checkout contradicts, in deterministic (field-order, match-order) sequence. No
    model/network call; reads only checkout_root (no ambient cwd)."""
    root = Path(checkout_root)
    findings: list[GroundingFinding] = []
    for field, text in _segments(brief):
        pol = _polarity(text)
        for m in _BACKTICK_RE.finditer(text):
            token = m.group(1).strip()
            if not token:
                continue
            kind_tag, present, evidence = _present(token, root)
            if pol == "neg":
                if present:
                    findings.append(GroundingFinding(
                        claim=token, field=field, kind="false_does_not_exist", evidence=evidence))
            elif pol == "pos":
                if not present:
                    findings.append(GroundingFinding(
                        claim=token, field=field, kind="false_must_exist", evidence=evidence))
            elif not present:
                findings.append(GroundingFinding(
                    claim=token, field=field, kind=_MISSING_KIND[kind_tag], evidence=evidence))
    return findings
