"""catalogd schema — the FULL ecosystem catalog.yaml shape (B46 step 1).

Derived from the two LIVE catalogs (loom + the predecessor, captured 2026-08-21 —
text-shapes doctrine applied to config shapes; trimmed real samples are the
committed test fixtures). Two prior cascade attempts died on the same design
error this module exists to avoid: a closed six-section model with
``extra='forbid'`` cannot parse the real files, and the catalog is
operator-extensible BY DESIGN (the registration rule adds sections as the
ecosystem grows). Staged drift enforcement therefore means: KNOWN sections
parse typed; UNKNOWN top-level keys and unknown per-entry fields are COLLECTED
into loud warnings — never a parse refusal, never silently dropped.

Consumers (sibling slices, gated in the loom lane): ``catalogd check`` doctor
parity, then the shell-doctor cutover.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field

# Health-check types the doctors actually execute today (both repos' shell
# doctors). An unknown type is a WARNING (a future check lands here first),
# never a refusal.
KNOWN_HEALTH_TYPES = frozenset({"http", "launchctl", "heartbeat"})

# Top-level sections with typed models. Everything else -> unknown-key warning.
KNOWN_SECTIONS = frozenset({
    "services", "external", "observability", "external_registrations",
    "resources", "monitors", "repo_governance", "artifacts",
})


class _Tolerant(BaseModel):
    """Known fields typed; extras allowed here and surfaced by collect_warnings
    (never dropped silently, never refused)."""
    model_config = ConfigDict(extra="allow")

    def extra_fields(self) -> dict[str, Any]:
        return dict(self.model_extra or {})


class HealthCheck(_Tolerant):
    type: str
    target: str
    expect: int | None = None
    max_age_sec: int | None = None


class Service(_Tolerant):
    kind: str | None = None
    label: str | None = None
    start: str | None = None
    template: str | None = None
    plist: str | None = None
    home: str | None = None
    logs: list[str] = Field(default_factory=list)
    health: list[HealthCheck] = Field(default_factory=list)
    optional: bool = False
    notes: str | None = None
    purpose: str | None = None
    credentials: str | None = None


class ExternalRegistration(_Tolerant):
    where: str
    registered: str
    must_match: str | None = None
    status: str | None = None


class Observability(_Tolerant):
    logs: list[str] = Field(default_factory=list)
    ledgers: list[str] = Field(default_factory=list)
    databases: list[str] = Field(default_factory=list)
    dashboards: list[str] = Field(default_factory=list)
    ui: list[str] = Field(default_factory=list)


class Monitor(_Tolerant):
    watch: str
    mode: str
    also: list[str] = Field(default_factory=list)


class Catalog(_Tolerant):
    services: dict[str, Service] = Field(default_factory=dict)
    external: dict[str, Service] = Field(default_factory=dict)
    observability: Observability = Field(default_factory=Observability)
    external_registrations: dict[str, ExternalRegistration] = Field(default_factory=dict)
    resources: dict[str, Any] = Field(default_factory=dict)
    monitors: dict[str, Monitor] = Field(default_factory=dict)
    repo_governance: dict[str, Any] = Field(default_factory=dict)
    artifacts: dict[str, Any] = Field(default_factory=dict)


@dataclass(frozen=True)
class LoadResult:
    catalog: Catalog
    warnings: tuple[str, ...] = field(default_factory=tuple)

    @property
    def clean(self) -> bool:
        return not self.warnings


def collect_warnings(catalog: Catalog) -> list[str]:
    """Every tolerated-but-unknown shape, named loudly: unknown top-level keys,
    unknown per-entry fields, unknown health-check types. Deterministic order."""
    warnings: list[str] = []
    for key in sorted(catalog.extra_fields()):
        warnings.append(f"unknown top-level section: {key!r}")
    for section_name in ("services", "external"):
        entries: dict[str, Service] = getattr(catalog, section_name)
        for name in sorted(entries):
            svc = entries[name]
            for f in sorted(svc.extra_fields()):
                warnings.append(f"{section_name}.{name}: unknown field {f!r}")
            for i, hc in enumerate(svc.health):
                if hc.type not in KNOWN_HEALTH_TYPES:
                    warnings.append(
                        f"{section_name}.{name}.health[{i}]: unknown check type {hc.type!r}")
                for f in sorted(hc.extra_fields()):
                    warnings.append(
                        f"{section_name}.{name}.health[{i}]: unknown field {f!r}")
    for name in sorted(catalog.external_registrations):
        reg = catalog.external_registrations[name]
        for f in sorted(reg.extra_fields()):
            warnings.append(f"external_registrations.{name}: unknown field {f!r}")
    for name in sorted(catalog.monitors):
        mon = catalog.monitors[name]
        for f in sorted(mon.extra_fields()):
            warnings.append(f"monitors.{name}: unknown field {f!r}")
    for f in sorted(catalog.observability.extra_fields()):
        warnings.append(f"observability: unknown field {f!r}")
    return warnings


def load_catalog(path: str | Path) -> LoadResult:
    """Parse a catalog.yaml into the typed Catalog plus loud warnings.

    Raises FileNotFoundError on a missing file and TypeError on non-mapping
    YAML — a catalog that is not a mapping is corrupt, not extensible."""
    raw = yaml.safe_load(Path(path).read_text())
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise TypeError(f"catalog root must be a mapping, got {type(raw).__name__}")
    catalog = Catalog.model_validate(raw)
    return LoadResult(catalog=catalog, warnings=tuple(collect_warnings(catalog)))


def _extract_port(url: str) -> int | None:
    """Return the port number from a URL, or None if absent."""
    import re
    m = re.search(r":(\d+)", url)
    return int(m.group(1)) if m else None


def _path_is_served(endpoint: str) -> bool:
    """Return True if the endpoint's path is a registered route in the loom app.

    Falls back to True (assume served) when no module-level app instance is
    available — the caller treats availability as optional."""
    path = endpoint.split("?")[0]
    try:
        import loom.server.app as _mod
        _app = getattr(_mod, "app", None)
        if _app is None:
            return True
        paths = {r.path for r in _app.routes}
        return path in paths
    except ImportError:
        return True


def check_external_registrations(catalog: dict) -> list[str]:
    """Check that every external_registration's `registered` URL matches a
    declared service http-health port, and (when verifiable) a served route.

    Returns a list of error strings; empty means all checks passed."""
    errors: list[str] = []
    registrations = catalog.get("external_registrations", {})
    if isinstance(registrations, dict):
        items = list(registrations.items())
    else:
        items = [(r.get("name", "<unnamed>"), r) for r in registrations]

    services = catalog.get("services", {})
    service_http_ports: set[int] = set()
    svc_iter = services.values() if isinstance(services, dict) else services
    for svc in svc_iter:
        for hc in svc.get("health", []):
            if hc.get("type") == "http":
                p = _extract_port(hc.get("target", ""))
                if p is not None:
                    service_http_ports.add(p)

    for name, reg in items:
        registered = reg.get("registered", "")
        port = _extract_port(registered)
        if port is None:
            errors.append(
                f"external_registrations.{name}: 'registered' URL has no valid port"
            )
            continue
        if port not in service_http_ports:
            errors.append(
                f"external_registrations.{name}: port {port} matches no declared service http target"
            )
            continue
        path = registered.split("?")[0]
        if not _path_is_served(registered):
            errors.append(
                f"external_registrations.{name}: path '{path}' is not a served route"
            )
    return errors


def check_env_registry_cross_index(catalog: dict, env_registry: dict) -> list[str]:
    """Cross-check catalog sections against env-registry resources.

    Returns sorted error strings for names present in one but absent in the other."""
    catalog_names: set[str] = set()
    for section in ("services", "dashboards", "logs", "ledgers"):
        section_data = catalog.get(section, {})
        if isinstance(section_data, dict):
            catalog_names.update(section_data.keys())
        else:
            for entry in section_data:
                n = entry.get("name")
                if n:
                    catalog_names.add(n)

    registry_names: set[str] = set()
    for entry in env_registry.get("resources", []):
        n = entry.get("name")
        if n:
            registry_names.add(n)

    errors: list[str] = []
    for name in sorted(registry_names - catalog_names):
        errors.append(f"env-registry resource '{name}' is not declared in catalog.yaml")
    for name in sorted(catalog_names - registry_names):
        errors.append(f"catalog entry '{name}' is not declared in env-registry.yaml")
    return errors


def check_catalog_coherence(catalog: dict, env_registry_path: str | None = None) -> list[str]:
    """Run check_external_registrations + optional env-registry cross-index."""
    errors = list(check_external_registrations(catalog))
    if env_registry_path:
        import yaml as _yaml
        raw = _yaml.safe_load(Path(env_registry_path).read_text()) or {}
        errors.extend(check_env_registry_cross_index(catalog, raw))
    return errors
