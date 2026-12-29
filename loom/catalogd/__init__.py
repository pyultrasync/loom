"""catalogd — typed catalog.yaml schema + (sibling slices) check/doctor parity."""
from .schema import (
    Catalog,
    ExternalRegistration,
    HealthCheck,
    LoadResult,
    Monitor,
    Observability,
    Service,
    check_catalog_coherence,
    check_env_registry_cross_index,
    collect_warnings,
    load_catalog,
)

__all__ = [
    "Catalog",
    "ExternalRegistration",
    "HealthCheck",
    "LoadResult",
    "Monitor",
    "Observability",
    "Service",
    "check_catalog_coherence",
    "check_env_registry_cross_index",
    "collect_warnings",
    "load_catalog",
]


def run_checks(catalog_path: str, env_registry_path: str | None = None) -> list[str]:
    """Load catalog.yaml and run all coherence checks; return error strings."""
    from pathlib import Path

    import yaml
    try:
        raw = yaml.safe_load(Path(catalog_path).read_text())
    except FileNotFoundError:
        return [f"catalog file '{catalog_path}' not found"]
    except yaml.YAMLError as exc:
        return [f"catalog file '{catalog_path}' is not valid YAML: {exc}"]
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        return [f"catalog file '{catalog_path}' root is not a mapping"]
    return check_catalog_coherence(raw, env_registry_path)
