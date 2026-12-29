"""Tests for catalogd check parity with the shell catalog-doctor.

SIMULATION matrix IDs: (no explicit ID — parity is a new slice; cite the
census in catalogd check as the single enforcement path).
"""
from pathlib import Path

import pytest
import yaml

from loom.catalogd import run_checks
from loom.catalogd.schema import (
    _extract_port,
    _path_is_served,
    check_env_registry_cross_index,
    check_external_registrations,
)

pytestmark = pytest.mark.unit


def _write_catalog(tmp_path: Path, d: dict) -> Path:
    path = tmp_path / "catalog.yaml"
    path.write_text(yaml.safe_dump(d))
    return path


def _write_env_registry(tmp_path: Path, d: dict) -> Path:
    path = tmp_path / "env-registry.yaml"
    path.write_text(yaml.safe_dump(d))
    return path


def test_extract_port():
    assert _extract_port("http://localhost:8080/cb") == 8080
    assert _extract_port("http://localhost/cb") is None


def test_path_is_served():
    app_mod = pytest.importorskip("loom.server.app")
    if not hasattr(app_mod, "app"):
        pytest.skip("loom.server.app has no module-level 'app' instance")
    assert _path_is_served("http://localhost:8000/healthz")
    assert not _path_is_served("http://localhost:8000/no-such-route-xyzzy")


def test_check_external_registrations_port_not_in_services():
    catalog = {
        "services": {
            "api": {
                "health": [
                    {"type": "http", "target": "http://localhost:8000/healthz", "expect": 200}
                ]
            }
        },
        "external_registrations": {
            "plane-webhook": {"registered": "http://localhost:8080/callback"}
        },
    }
    errors = check_external_registrations(catalog)
    assert len(errors) == 1
    assert "matches no declared service" in errors[0]


def test_check_external_registrations_no_port():
    catalog = {
        "services": {
            "api": {
                "health": [
                    {"type": "http", "target": "http://localhost:8000/healthz", "expect": 200}
                ]
            }
        },
        "external_registrations": {
            "bad-reg": {"registered": "http://localhost/callback"}
        },
    }
    errors = check_external_registrations(catalog)
    assert len(errors) == 1
    assert "no valid port" in errors[0]


def test_check_external_registrations_all_good():
    catalog = {
        "services": {
            "api": {
                "health": [
                    {"type": "http", "target": "http://localhost:8000/healthz", "expect": 200}
                ]
            }
        },
        "external_registrations": {
            "good-reg": {"registered": "http://localhost:8000/healthz"}
        },
    }
    errors = check_external_registrations(catalog)
    assert errors == []


def test_check_env_registry_cross_index_missing_in_catalog():
    catalog = {"services": {"api": {}}}
    env_registry = {"resources": [{"name": "api"}, {"name": "other"}]}
    errors = check_env_registry_cross_index(catalog, env_registry)
    assert len(errors) == 1
    assert "'other' is not declared in catalog.yaml" in errors[0]


def test_check_env_registry_cross_index_missing_in_registry():
    catalog = {"services": {"api": {}, "extra": {}}}
    env_registry = {"resources": [{"name": "api"}]}
    errors = check_env_registry_cross_index(catalog, env_registry)
    assert len(errors) == 1
    assert "'extra' is not declared in env-registry.yaml" in errors[0]


def test_check_env_registry_cross_index_matching():
    catalog = {"services": {"api": {}}}
    env_registry = {"resources": [{"name": "api"}]}
    errors = check_env_registry_cross_index(catalog, env_registry)
    assert errors == []


def test_run_checks_catalog_missing(tmp_path):
    errors = run_checks(str(tmp_path / "gone.yaml"))
    assert len(errors) == 1
    assert "not found" in errors[0]


def test_run_checks_invalid_yaml(tmp_path):
    path = tmp_path / "catalog.yaml"
    path.write_text("{ bad yaml")
    errors = run_checks(str(path))
    assert any("not valid YAML" in e for e in errors)


def test_run_checks_empty_catalog(tmp_path):
    path = tmp_path / "catalog.yaml"
    path.write_text("")
    errors = run_checks(str(path))
    assert errors == []


def test_run_checks_env_registry_absent(tmp_path):
    catalog = {
        "services": {
            "api": {
                "health": [
                    {"type": "http", "target": "http://localhost:8000/healthz", "expect": 200}
                ]
            }
        },
    }
    path = _write_catalog(tmp_path, catalog)
    errors = run_checks(str(path))
    assert errors == []
