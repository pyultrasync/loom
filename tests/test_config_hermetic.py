"""Regression doctrine: ambient-env-dependent tests must stay impossible.

Lived incident (2026-08-02): config() used to call load_dotenv() lazily, so a
.env file (e.g. a provisioned clone's SHIP_APPROVAL=auto) re-entered the
environment AFTER a test fixture's monkeypatch.delenv — the human-gate test saw
auto, runs went done instead of awaiting_approval, and two innocent delegated
runs were quarantined. config() must therefore never touch .env; only the
explicit entrypoint hook load_env() may."""

import pytest

import loom.config as config_mod
from loom.config import config, load_env, reset_config

pytestmark = pytest.mark.unit


def test_config_never_loads_dotenv(monkeypatch):
    def _boom() -> None:  # pragma: no cover - failure path
        raise AssertionError("config() must not read .env — entrypoints only")

    monkeypatch.setattr(config_mod, "load_dotenv", _boom)
    reset_config()
    try:
        cfg = config()  # env-pure: must not raise via the poisoned loader
        assert cfg.ship_approval  # touched a field; construction completed
    finally:
        reset_config()


def test_load_env_is_the_entrypoint_hook(monkeypatch):
    called = {"n": 0}
    monkeypatch.setattr(config_mod, "load_dotenv", lambda: called.__setitem__("n", called["n"] + 1))
    load_env()
    assert called["n"] == 1
