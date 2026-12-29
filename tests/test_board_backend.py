"""board-backend-setting-resolver — SIMULATION E14 (environment class) and the
B48 no-silent-seams lens: BOARD_BACKEND resolves blank to local (source default),
plane to plane (source operator), and refuses every other value with ONE typed
board_backend_refused event (failure_class environment) before any Plane client
is built — never a silent fallback to plane."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from loom import liveness
from loom.board_backend import BoardBackendRefused, local_board_selected, resolve_board_backend
from loom.config import config, reset_config
from loom.core.events import (
    EventLedger,
    event_board_backend_refused,
    event_board_backend_resolved,
)

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]


def _kinds(rows: list[dict], kind: str) -> list[dict]:
    return [r for r in rows if r["kind"] == kind]


def test_unset_resolves_local_default(tmp_path):
    """E14/B48: a blank setting resolves to local with ONE typed event, source default."""
    ledger = EventLedger(tmp_path / "events.jsonl")
    assert resolve_board_backend("", ledger, run_id="r") == "local"
    rows = ledger.read()
    assert len(rows) == 1
    assert rows[0]["kind"] == event_board_backend_resolved
    assert rows[0]["detail"] == {"value": "local", "source": "default"}


@pytest.mark.parametrize("raw", ["   ", "\t"])
def test_whitespace_resolves_local_default(tmp_path, raw):
    """E14/B48: whitespace-only is blank — local, source default, one event, no raise."""
    ledger = EventLedger(tmp_path / "events.jsonl")
    assert resolve_board_backend(raw, ledger, run_id="r") == "local"
    rows = ledger.read()
    assert len(rows) == 1
    assert rows[0]["kind"] == event_board_backend_resolved
    assert rows[0]["detail"] == {"value": "local", "source": "default"}


def test_explicit_plane_operator(tmp_path):
    """E14/B48: an explicit plane resolves with source operator, distinct from default."""
    ledger = EventLedger(tmp_path / "events.jsonl")
    assert resolve_board_backend("plane", ledger, run_id="r") == "plane"
    rows = ledger.read()
    assert len(rows) == 1
    assert rows[0]["kind"] == event_board_backend_resolved
    assert rows[0]["detail"] == {"value": "plane", "source": "operator"}


def test_unknown_refused_no_fallback(tmp_path):
    """E14/B48: an unknown value raises after ONE typed refusal (environment
    class) and never resolves to plane."""
    ledger = EventLedger(tmp_path / "events.jsonl")
    with pytest.raises(BoardBackendRefused) as exc:
        resolve_board_backend("jira", ledger, run_id="r")
    assert exc.value.value == "jira"
    rows = ledger.read()
    assert len(rows) == 1
    assert rows[0]["kind"] == event_board_backend_refused
    assert rows[0]["detail"] == {
        "value": "jira",
        "accepted": ["local", "plane"],
        "reason": "unknown_board_backend",
        "failure_class": "environment",
    }
    assert _kinds(rows, event_board_backend_resolved) == []


def test_case_is_exact(tmp_path):
    """E14/B48: membership is exact equality — PLANE is refused, not case-folded."""
    ledger = EventLedger(tmp_path / "events.jsonl")
    with pytest.raises(BoardBackendRefused):
        resolve_board_backend("PLANE", ledger, run_id="r")
    rows = ledger.read()
    assert [r["kind"] for r in rows] == [event_board_backend_refused]


def test_config_field_reads_env(monkeypatch):
    """E14/B48: the raw Config field reads BOARD_BACKEND verbatim; blank when unset."""
    try:
        monkeypatch.setenv("BOARD_BACKEND", "jira")
        reset_config()
        assert config().board_backend == "jira"
        monkeypatch.delenv("BOARD_BACKEND")
        reset_config()
        assert config().board_backend == ""
    finally:
        reset_config()


def _boot(monkeypatch, tmp_path) -> list:
    """Mirror of tests/test_bool_settings_report.py::_boot with a recording
    PlaneClient; returns the list of constructed clients."""
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/c.db")
    monkeypatch.setenv("LOOM_SECRET_KEY", "0" * 64)
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "ck.sqlite"))
    monkeypatch.setenv("GITHUB_CLIENT_ID", "test-client-id")
    monkeypatch.setenv("GITHUB_CLIENT_SECRET", "test-client-secret")
    monkeypatch.setattr("loom.config.load_dotenv", lambda: None)
    monkeypatch.setattr(liveness, "record_startup_sha", lambda **_: None)
    built: list = []

    class _RecordingPlaneClient:
        def __init__(self, *_args, **_kwargs) -> None:
            built.append(self)

    monkeypatch.setattr("loom.plane.client.PlaneClient", _RecordingPlaneClient)
    reset_config()
    return built


def test_startup_default_builds_local_board_no_plane_client(monkeypatch, tmp_path):
    """E14/B48: the production boot path with BOARD_BACKEND unset emits one
    resolved event (local, source default), builds the LocalBoard over the app's
    engine once, and never builds a Plane client."""
    monkeypatch.delenv("BOARD_BACKEND", raising=False)
    built = _boot(monkeypatch, tmp_path)
    engines: list = []

    class _RecordingLocalBoard:
        def __init__(self, engine) -> None:
            engines.append(engine)

    monkeypatch.setattr("loom.board_backend.LocalBoard", _RecordingLocalBoard)
    try:
        from loom.server.app import app_from_config
        app_from_config()
    finally:
        reset_config()
    rows = EventLedger(tmp_path / "events.jsonl").read()
    resolved = _kinds(rows, event_board_backend_resolved)
    assert len(resolved) == 1
    assert resolved[0]["detail"] == {"value": "local", "source": "default"}
    assert _kinds(rows, event_board_backend_refused) == []
    assert len(engines) == 1
    assert engines[0] is not None
    assert built == []


def test_startup_explicit_plane_builds_plane_client(monkeypatch, tmp_path):
    """E14/B48: BOARD_BACKEND=plane boots with one resolved event (source
    operator) and builds the Plane client exactly once."""
    monkeypatch.setenv("BOARD_BACKEND", "plane")
    built = _boot(monkeypatch, tmp_path)
    try:
        from loom.server.app import app_from_config
        app_from_config()
    finally:
        reset_config()
    rows = EventLedger(tmp_path / "events.jsonl").read()
    resolved = _kinds(rows, event_board_backend_resolved)
    assert len(resolved) == 1
    assert resolved[0]["detail"] == {"value": "plane", "source": "operator"}
    assert len(built) == 1


def test_startup_unknown_refuses_without_client(monkeypatch, tmp_path):
    """E14/B48: an unknown BOARD_BACKEND refuses start-up with one typed
    refusal and no Plane client is ever constructed."""
    monkeypatch.setenv("BOARD_BACKEND", "jira")
    built = _boot(monkeypatch, tmp_path)
    try:
        from loom.server.app import app_from_config
        with pytest.raises(BoardBackendRefused):
            app_from_config()
    finally:
        reset_config()
    rows = EventLedger(tmp_path / "events.jsonl").read()
    assert len(_kinds(rows, event_board_backend_refused)) == 1
    assert _kinds(rows, event_board_backend_resolved) == []
    assert built == []


@pytest.mark.slow
def test_startup_unknown_exits_nonzero(tmp_path):
    """E14/B48: a real process booting with an unknown BOARD_BACKEND exits
    non-zero; asserted on the return code and the typed ledger, never output."""
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "PYTHONPATH": str(ROOT),
        "LOOM_HOME": str(tmp_path / "loom-home"),
        "DATABASE_URL": f"sqlite:///{tmp_path}/c.db",
        "LOOM_SECRET_KEY": "0" * 64,
        "GRAPH_CHECKPOINT_PATH": str(tmp_path / "ck.sqlite"),
        "GITHUB_CLIENT_ID": "test-client-id",
        "GITHUB_CLIENT_SECRET": "test-client-secret",
        "BOARD_BACKEND": "jira",
    }
    code = ("import loom.config as c; c.load_dotenv = lambda: None; "
            "from loom.server.app import app_from_config; app_from_config()")
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=tmp_path, env=env, capture_output=True, timeout=60, check=False,
    )
    assert proc.returncode != 0
    rows = EventLedger(tmp_path / "events.jsonl").read()
    assert len(_kinds(rows, event_board_backend_refused)) == 1
    assert _kinds(rows, event_board_backend_resolved) == []


def test_explicit_local_operator(tmp_path):
    """E14/B48: an explicit local resolves with source operator in one typed event."""
    ledger = EventLedger(tmp_path / "events.jsonl")
    assert resolve_board_backend("local", ledger, run_id="r") == "local"
    rows = ledger.read()
    assert len(rows) == 1
    assert rows[0]["kind"] == event_board_backend_resolved
    assert rows[0]["detail"] == {"value": "local", "source": "operator"}


def test_local_case_is_exact(tmp_path):
    """E14/B48: LOCAL is refused, not case-folded to local."""
    ledger = EventLedger(tmp_path / "events.jsonl")
    with pytest.raises(BoardBackendRefused):
        resolve_board_backend("LOCAL", ledger, run_id="r")
    assert [r["kind"] for r in ledger.read()] == [event_board_backend_refused]


def test_startup_local_builds_local_board_no_plane_client(monkeypatch, tmp_path):
    """E14/B48: BOARD_BACKEND=local boots with one resolved event (source operator),
    builds the LocalBoard over the app's engine once, and never builds a Plane client."""
    monkeypatch.setenv("BOARD_BACKEND", "local")
    built = _boot(monkeypatch, tmp_path)
    engines: list = []

    class _RecordingLocalBoard:
        def __init__(self, engine) -> None:
            engines.append(engine)

    monkeypatch.setattr("loom.board_backend.LocalBoard", _RecordingLocalBoard)
    try:
        from loom.server.app import app_from_config
        app_from_config()
    finally:
        reset_config()
    rows = EventLedger(tmp_path / "events.jsonl").read()
    resolved = _kinds(rows, event_board_backend_resolved)
    assert len(resolved) == 1
    assert resolved[0]["detail"] == {"value": "local", "source": "operator"}
    assert len(engines) == 1
    assert engines[0] is not None
    assert built == []


@pytest.mark.parametrize("raw", ["", " \t", "local", "plane", "LOCAL", "bogus"])
def test_local_board_selected_shares_resolver_rule(tmp_path, raw):
    """SIMULATION E14 (board-unset-means-local-everywhere): local_board_selected agrees with
    resolve_board_backend on every raw value, so unset means local at every reader."""
    try:
        expected = resolve_board_backend(raw, EventLedger(tmp_path / "e.jsonl"), run_id="r") == "local"
    except BoardBackendRefused:
        expected = False
    assert local_board_selected(raw) is expected
