"""The scheduler dry-run entrypoint loads the settings file before reading config.

SIMULATION nearest matrix row: scenario 5.

Regression: ``python -m loom.plan.scheduler <program_id>`` skipped ``load_env``, so
config() fell back to the default PLANE_BASE_URL and the dry-run reported a
misleading not-found against the wrong Plane. These tests lock the call and the
precedence (process env beats the settings file). load_dotenv is redirected to a
tmp_path file so the real repo .env is never read.
"""

import io

import dotenv
import pytest

import loom.config as config_mod
import loom.plan.scheduler as S
from loom.config import config, reset_config
from loom.storage import init_db, make_engine
from tests.fakes.plane import FakePlane

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _fresh_config():
    reset_config()
    yield
    reset_config()


@pytest.fixture
def engine(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path}/sched.db")
    init_db(engine)
    return engine


@pytest.fixture
def seen_url(monkeypatch):
    monkeypatch.setenv("BOARD_BACKEND", "plane")
    reset_config()
    seen = []

    def factory(*_a, **_k):
        seen.append(config().plane_base_url)
        return FakePlane()

    monkeypatch.setattr("loom.plane.client.PlaneClient", factory)
    return seen


def _settings_file(monkeypatch, tmp_path, url):
    env_file = tmp_path / ".env"
    env_file.write_text(f"PLANE_BASE_URL={url}\n")
    monkeypatch.setattr(config_mod, "load_dotenv", lambda: dotenv.load_dotenv(env_file))


def test_scheduler_main_loads_env(monkeypatch, engine):
    """SIMULATION nearest matrix row: scenario 5 — main() calls load_env once."""
    calls = []
    monkeypatch.setattr(S, "load_env", lambda: calls.append(True))
    assert S.main(["prog-x"], engine=engine, plane_client=FakePlane(), out=io.StringIO()) == 0
    assert calls == [True]


def test_scheduler_main_reads_plane_url_from_settings_file(monkeypatch, tmp_path, engine, seen_url):
    """SIMULATION nearest matrix row: scenario 5 — the settings-file PLANE_BASE_URL
    reaches the PlaneClient construction path."""
    # setenv first so monkeypatch records the original and teardown removes the
    # key dotenv writes.
    monkeypatch.setenv("PLANE_BASE_URL", "placeholder")
    monkeypatch.delenv("PLANE_BASE_URL")
    _settings_file(monkeypatch, tmp_path, "http://settings-file-plane:9999")
    assert S.main(["prog-x"], engine=engine, out=io.StringIO()) == 0
    assert seen_url == ["http://settings-file-plane:9999"]


def test_scheduler_env_plane_url_beats_settings_file(monkeypatch, tmp_path, engine, seen_url):
    """SIMULATION nearest matrix row: scenario 5 — process env wins over the
    settings file (load_dotenv without override)."""
    monkeypatch.setenv("PLANE_BASE_URL", "http://env-plane:1")
    _settings_file(monkeypatch, tmp_path, "http://settings-file-plane:9999")
    assert S.main(["prog-x"], engine=engine, out=io.StringIO()) == 0
    assert seen_url == ["http://env-plane:1"]
