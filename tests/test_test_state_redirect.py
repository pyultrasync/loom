"""Tests for the suite-wide test-state redirect in tests/conftest.py.

SIMULATION R1 (server restart mid-run): the liveness beat, deploy lock and run logs the
restart path depends on must never be written into the checkout's work/state by a test.
The autouse fixture redirects them, with the checkpoint path, under one per-session dir.
"""
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from loom import liveness
from loom.config import config
from loom.runner import runner as runner_mod
from loom.server.app import create_app
from loom.storage import make_engine
from tests.conftest import PRODUCTION_STATE_PATHS
from tests.fakes.oauth import FakeOAuthProvider

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[1]
KEY = "test-secret-key-of-sufficient-entropy-length-0123456789"


def test_redirected_state_paths_outside_checkout(loom_test_state_dir):
    """SIMULATION R1: every cwd-relative state path resolves under the per-session state
    dir, never inside the checkout."""
    for p in (liveness.beat_path("server"), liveness.deploy_lock_path(), runner_mod.RUN_LOGS_DIR):
        assert not p.resolve().is_relative_to(_ROOT)
        assert p.resolve().is_relative_to(loom_test_state_dir.resolve())


def test_checkpoint_redirect_unchanged(loom_test_state_dir):
    """SIMULATION R1: the existing checkpoint redirect still points at the same state dir."""
    assert config().graph_checkpoint_path == loom_test_state_dir / "checkpoints.sqlite"


def test_server_lifespan_beat_lands_in_redirect(tmp_path, loom_test_state_dir):
    """SIMULATION R1: the server lifespan beat writes to the redirected liveness dir and
    leaves the checkout's beat file untouched. The /healthz round-trip lets the beat task's
    first write run; lifespan exit cancels its parked sleep, so there is no real wait."""
    checkout_beat = _ROOT / PRODUCTION_STATE_PATHS["LIVENESS_DIR"] / "server"
    before = checkout_beat.stat().st_mtime_ns if checkout_beat.exists() else None
    app = create_app(provider=FakeOAuthProvider(), engine=make_engine(f"sqlite:///{tmp_path}/t.db"),
                     secret_key=KEY, cookie_secure=False)
    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200
    assert (checkout_beat.stat().st_mtime_ns if checkout_beat.exists() else None) == before
    redirected = loom_test_state_dir / "liveness" / "server"
    assert redirected.exists()
    float(redirected.read_text().strip())


def test_production_state_paths_unchanged_and_match_catalog(monkeypatch):
    """SIMULATION R1: production resolution stays cwd-relative and the server beat path is
    the one the catalog heartbeat checks watch; only the test harness redirects it."""
    assert PRODUCTION_STATE_PATHS == {
        "LIVENESS_DIR": Path("work/state/liveness"),
        "DEPLOY_LOCK_PATH": Path("work/state/deploy.lock"),
        "RUN_LOGS_DIR": Path("work/state/run_logs"),
    }
    catalog = yaml.safe_load((_ROOT / "catalog.yaml").read_text())
    targets = [c["target"] for svc in catalog["services"].values()
               for c in svc.get("health", []) if c["type"] == "heartbeat"]
    assert targets
    assert all(t == str(PRODUCTION_STATE_PATHS["LIVENESS_DIR"] / "server") for t in targets)
    monkeypatch.setattr(liveness, "LIVENESS_DIR", PRODUCTION_STATE_PATHS["LIVENESS_DIR"])
    monkeypatch.setattr(liveness, "DEPLOY_LOCK_PATH", PRODUCTION_STATE_PATHS["DEPLOY_LOCK_PATH"])
    assert liveness.beat_path("server") == Path("work/state/liveness/server")
    assert liveness.deploy_lock_path() == Path("work/state/deploy.lock")
