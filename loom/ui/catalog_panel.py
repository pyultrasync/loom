"""loom.ui.catalog_panel — B12 coverage model: catalog.yaml -> typed tile entries.

Pure-logic layer of the catalog coverage panel (DASHBOARD-SPEC B12). NO HTTP route,
template, or rendering — that is the sibling plan b12-catalog-coverage-page. This
module loads the repo's catalog.yaml, enumerates EVERY top-level section into typed
TileEntry rows (nothing silently dropped), and resolves each entry's status by
merging health results parsed from the existing scripts/catalog-doctor.sh output.

The doctor is NOT a JSON tool: scripts/catalog-doctor.sh prints one text line per
check as ``  [TAG] name: kind target detail`` (TAG in OK/WARN/FAIL, plus [DRIFT]
lines and a trailing ``catalog-doctor: ...`` summary). We parse that real text shape.

The honesty invariant: when no probe result is available for an entry — no probe
provider, the provider returns None (doctor absent/unrunnable), or no doctor line
names the entry — the status is the distinct DECLARED_UNPROBED value, NEVER conflated
with HEALTHY. Green-washing is prevented here at the data layer, not the CSS layer.

The doctor invoker is an injected callable seam (``probe: () -> str | None``): the
page plan passes the real subprocess invoker in production; the hermetic suite passes
a fake returning a captured sample of the doctor's real text output shape. This
module never invokes a subprocess or the network itself.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

import yaml


class CoverageStatus(str, Enum):
    """Closed set of tile statuses. DECLARED_UNPROBED is a distinct value from
    HEALTHY, assigned whenever no probe result exists for an entry."""

    HEALTHY = "healthy"
    WARN = "warn"
    UNHEALTHY = "unhealthy"
    DECLARED_UNPROBED = "declared-unprobed"


#: Doctor bracketed TAG -> status, by exact equality on the token (no substring
#: heuristic). [DRIFT] lines (a running job not in catalog) count as UNHEALTHY.
_TAG_STATUS: dict[str, CoverageStatus] = {
    "OK": CoverageStatus.HEALTHY,
    "WARN": CoverageStatus.WARN,
    "FAIL": CoverageStatus.UNHEALTHY,
    "DRIFT": CoverageStatus.UNHEALTHY,
}

#: Worst-wins precedence when one name has several doctor lines (a service declares
#: several health checks): any FAIL/DRIFT -> UNHEALTHY, else any WARN -> WARN.
_SEVERITY: dict[CoverageStatus, int] = {
    CoverageStatus.HEALTHY: 0,
    CoverageStatus.WARN: 1,
    CoverageStatus.UNHEALTHY: 2,
}

#: scripts/catalog-doctor.sh emits stale-registration warnings as
#: ``[WARN] external registration <name>: ...`` — strip this prefix to recover the
#: external_registrations key.
_REG_PREFIX = "external registration "


@dataclass(frozen=True)
class TileEntry:
    """One catalog item: its section, key, a short human detail, and resolved status."""

    section: str
    name: str
    detail: str
    status: CoverageStatus


def parse_doctor_output(text: str) -> dict[str, CoverageStatus]:
    """Parse catalog-doctor.sh stdout into ``{name: worst-status}``.

    Each probed line is ``  [TAG] name: ...`` (scripts/catalog-doctor.sh check()).
    We split on the first ``]`` for the tag and the following ``:`` for the name.
    Lines with an unrecognized tag, no ``:``, or the trailing ``catalog-doctor: ...``
    summary are ignored. Worst status wins per name via _SEVERITY.
    """
    out: dict[str, CoverageStatus] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line.startswith("[") or "]" not in line:
            continue
        tag, rest = line[1:].split("]", 1)
        status = _TAG_STATUS.get(tag.strip())
        if status is None:
            continue
        rest = rest.strip()
        if ":" not in rest:
            continue
        name = rest.split(":", 1)[0].strip()
        if name.startswith(_REG_PREFIX):
            name = name[len(_REG_PREFIX):].strip()
        prev = out.get(name)
        if prev is None or _SEVERITY[status] > _SEVERITY[prev]:
            out[name] = status
    return out


def _detail(value: object) -> str:
    """A short human detail for a catalog item across the file's heterogeneous
    shapes: dict services/external/registrations, list observability groups, and
    plain-string resources."""
    if isinstance(value, dict):
        for key in ("notes", "registered", "target"):
            got = value.get(key)
            if got:
                return str(got)
        return ""
    if isinstance(value, list):
        return ", ".join(str(v) for v in value)
    return str(value)


def load_catalog_entries(
    catalog_path: str | Path,
    *,
    probe: Callable[[], str | None] | None = None,
) -> list[TileEntry]:
    """Load catalog.yaml at ``catalog_path`` and return one TileEntry per declared
    item across EVERY top-level section, in file order, nothing dropped.

    Status is resolved from ``probe`` (the injected doctor invoker): when probe is
    None, or probe() returns None (doctor absent/unrunnable), or no doctor line names
    the entry, the status is DECLARED_UNPROBED. Otherwise the parsed worst-status
    wins. A None/empty or non-dict section (empty or missing) contributes no entries
    and never raises.
    """
    doc = yaml.safe_load(Path(catalog_path).read_text()) or {}
    statuses: dict[str, CoverageStatus] = {}
    if probe is not None:
        output = probe()
        if output is not None:
            statuses = parse_doctor_output(output)
    entries: list[TileEntry] = []
    for section, body in doc.items():
        if not isinstance(body, dict):
            continue
        for name, value in body.items():
            entries.append(
                TileEntry(
                    section=str(section),
                    name=str(name),
                    detail=_detail(value),
                    status=statuses.get(str(name), CoverageStatus.DECLARED_UNPROBED),
                )
            )
    return entries
