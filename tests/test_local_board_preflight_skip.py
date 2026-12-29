"""local-board-backend-wired — under BOARD_BACKEND=local the two run-path Plane preflights
(check_run_credentials' Plane token, check_plane_reachable) are SKIPPED with a typed
reason, and create_run records one typed plane_preflight_skipped row. SIMULATION E14
(an environment with no Plane is not blamed on the work) and the B48 no-silent-seams
lens. The default path is locked byte-identical. Hermetic: probes are lambdas, repo is a
local path, real sqlite tmp engine, fake spawn."""

import pytest

from loom.config import reset_config
from loom.core.events import EventLedger, event_plane_preflight_skipped
from loom.core.preflight import PLANE_TOKEN_HINT, check_plane_reachable, check_run_credentials
from loom.runner import Runner
from loom.server.runs import create_run
from loom.storage import init_db, make_engine
from tests.conftest import FakeClock

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("PLAN_PLANE_REACHABILITY_PREFLIGHT", "true")
    monkeypatch.setenv("PLANE_WORKSPACE_SLUG", "loom")
    monkeypatch.setenv("PLANE_API_TOKEN", "")
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "ck.sqlite"))
    monkeypatch.delenv("BOARD_BACKEND", raising=False)
    reset_config()
    yield
    reset_config()


def _local(monkeypatch):
    monkeypatch.setenv("BOARD_BACKEND", "local")
    reset_config()


class _FakeProc:
    pid = 7301

    def poll(self):
        return None


def _runner():
    clock = FakeClock()
    return Runner(per_user_max_parallel=4, max_parallel_agents=8,
                  spawn=lambda argv: _FakeProc(), killpg=lambda pgid, sig: None,
                  sleep=clock.sleep, monotonic=clock.monotonic)


def _engine(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    return engine


def _skips(tmp_path) -> list[dict]:
    rows = EventLedger(tmp_path / "events.jsonl").read()
    return [r for r in rows if r["kind"] == event_plane_preflight_skipped]


def test_reachability_local_never_probes(monkeypatch):
    """E14/B48: BOARD_BACKEND=local returns skipped_local_board without probing."""
    _local(monkeypatch)

    def _probe():
        raise AssertionError("probe must not run under the local board")

    reach = check_plane_reachable(dry_run=False, probe=_probe)
    assert reach.verdict == "skipped_local_board"
    assert reach.board_backend == "local"


@pytest.mark.usefixtures("plane_board")
def test_reachability_default_probes_once():
    """E14/B48 regression lock: with BOARD_BACKEND=plane the probe runs exactly once."""
    calls: list[int] = []
    reach = check_plane_reachable(dry_run=False, probe=lambda: calls.append(1))
    assert reach.verdict == "reachable"
    assert calls == [1]
    assert reach.board_backend == ""


def test_run_credentials_local_skips_plane_token(monkeypatch):
    """E14/B48: under local a blank PLANE_API_TOKEN is not missing; the skip is typed."""
    _local(monkeypatch)
    result = check_run_credentials(None, "u", "/tmp/repo", get_secret=lambda *a, **k: None)
    assert result.ok is True
    assert result.missing == []
    assert result.plane_check_skipped == "local_board_backend"


@pytest.mark.usefixtures("plane_board")
def test_run_credentials_default_unchanged():
    """E14/B48 regression lock: with BOARD_BACKEND=plane the missing Plane token is still reported."""
    result = check_run_credentials(None, "u", "/tmp/repo", get_secret=lambda *a, **k: None)
    assert [m.name for m in result.missing] == ["plane_api_token"]
    assert result.plane_check_skipped == ""


def test_create_run_local_emits_typed_skip(monkeypatch, tmp_path):
    """E14/B48: create_run under local writes ONE typed plane_preflight_skipped row."""
    _local(monkeypatch)
    run_id = create_run(_engine(tmp_path), _runner(), user_id="u", repo_url="/tmp/repo",
                        need="x", now=lambda: 10.0)
    skips = _skips(tmp_path)
    assert len(skips) == 1
    assert skips[0]["run_id"] == run_id
    assert skips[0]["detail"] == {"preflight": "run_credentials_plane_token",
                                  "reason": "local_board_backend", "board_backend": "local"}


@pytest.mark.usefixtures("plane_board")
def test_create_run_default_emits_no_skip(monkeypatch, tmp_path):
    """E14/B48 regression lock: with BOARD_BACKEND=plane create_run writes no skip row."""
    monkeypatch.setenv("PLANE_WORKSPACE_SLUG", "")
    reset_config()
    create_run(_engine(tmp_path), _runner(), user_id="u", repo_url="/tmp/repo",
               need="x", now=lambda: 10.0)
    assert _skips(tmp_path) == []


def test_run_credentials_unset_skips_plane_token():
    """E14 (board-unset-means-local-everywhere): BOARD_BACKEND unset and no PLANE_API_TOKEN
    passes the run preflight through the typed local-board skip."""
    result = check_run_credentials(None, "u", "/tmp/repo", get_secret=lambda *a, **k: None)
    assert result.ok is True
    assert result.missing == []
    assert result.plane_check_skipped == "local_board_backend"


def test_reachability_unset_never_probes():
    """E14 (board-unset-means-local-everywhere): BOARD_BACKEND unset and no PLANE_API_TOKEN
    passes the planning preflight as skipped_local_board without probing."""

    def _probe():
        raise AssertionError("probe must not run when the board setting is unset")

    reach = check_plane_reachable(dry_run=False, probe=_probe)
    assert reach.verdict == "skipped_local_board"
    assert reach.board_backend == "local"


@pytest.mark.usefixtures("plane_board")
def test_run_credentials_explicit_plane_refusal_unchanged():
    """E14/B48 regression lock: BOARD_BACKEND=plane with no PLANE_API_TOKEN is refused with
    the same missing credential and hint as before."""
    result = check_run_credentials(None, "u", "/tmp/repo", get_secret=lambda *a, **k: None)
    assert result.ok is False
    assert [(m.name, m.hint) for m in result.missing] == [("plane_api_token", PLANE_TOKEN_HINT)]
