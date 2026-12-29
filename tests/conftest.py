"""Shared fixtures: real git repos in tmpdirs (hermetic — git is local-only)."""

from pathlib import Path

import pytest

from loom import liveness
from loom.config import reset_config
from loom.core.config_doctor import config_env_reads, registry_knobs
from loom.runner import runner as runner_mod
from loom.workspace.git import run_git

_ROOT = Path(__file__).resolve().parents[1]
# Every loom setting name: the env-registry `knobs:` map plus every name config.py reads via
# an _env*() helper (the registry has a known read-but-undeclared gap, config_doctor
# undeclared_reader_report). Derived, never hand-listed, so a new knob is covered on add.
REGISTERED_SETTING_NAMES: frozenset[str] = frozenset(
    registry_knobs(_ROOT / "env-registry.yaml")
) | frozenset(config_env_reads(_ROOT / "loom" / "config.py"))

# The setting the suite pins to a per-session tmp state dir (events.jsonl and every
# state file resolve beside its parent) so no test writes into the checkout's work/state.
TEST_STATE_SETTING = "GRAPH_CHECKPOINT_PATH"

# The database setting the suite pins to a fresh per-test tmp SQLite file, so a code path that
# opens DATABASE_URL with no injected engine (the default-on halted-program-name preplan
# refusal) never creates or reads a cwd loom.db.
TEST_DATABASE_SETTING = "DATABASE_URL"

# State paths that resolve against the cwd rather than through config (read lazily per call:
# liveness.beat_path / liveness.deploy_lock_path / runner._spawn_group_leader). Each is
# redirected under the same per-session state dir as TEST_STATE_SETTING.
_STATE_PATH_REDIRECTS = (
    (liveness, "LIVENESS_DIR", "liveness"),
    (liveness, "DEPLOY_LOCK_PATH", "deploy.lock"),
    (runner_mod, "RUN_LOGS_DIR", "run_logs"),
)
# Production values captured at import, before any fixture patches them, so tests can
# pin that production resolution is unchanged.
PRODUCTION_STATE_PATHS: dict[str, Path] = {
    attr: getattr(mod, attr) for mod, attr, _ in _STATE_PATH_REDIRECTS
}

IDENT =["-c", "user.name=loom-test", "-c", "user.email=t@loom.test", "-c", "commit.gpgsign=false"]


def commit_all(repo: Path, msg: str) -> None:
    run_git(["-C", str(repo), "add", "-u"])
    run_git(["-C", str(repo), *IDENT, "commit", "-m", msg])


@pytest.fixture
def origin(tmp_path: Path) -> Path:
    """A bare 'remote' with one commit on main — stands in for GitHub."""
    bare = tmp_path / "origin.git"
    run_git(["init", "--bare", "--initial-branch=main", str(bare)])
    seed = tmp_path / "seed"
    run_git(["init", "--initial-branch=main", str(seed)])
    (seed / "README.md").write_text("seed\n")
    run_git(["-C", str(seed), "add", "README.md"])
    run_git(["-C", str(seed), *IDENT, "commit", "-m", "seed"])
    run_git(["-C", str(seed), "remote", "add", "origin", str(bare)])
    run_git(["-C", str(seed), "push", "origin", "main"])
    return bare


@pytest.fixture
def home(tmp_path: Path) -> Path:
    return tmp_path / "loom-home"


class FakeClock:
    """Injectable sleep/monotonic pair — waits complete instantly in tests."""

    def __init__(self) -> None:
        self.t = 0.0

    def monotonic(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += seconds


@pytest.fixture(scope="session")
def loom_test_state_dir(tmp_path_factory) -> Path:
    """Per-session (per-xdist-worker) state dir every test resolves by default."""
    return tmp_path_factory.mktemp("loom-state")


@pytest.fixture(autouse=True)
def _isolate_registered_settings(monkeypatch, loom_test_state_dir, tmp_path_factory):
    """Suite-wide: unset every registered loom setting before each test so an exported
    deployment .env never reaches a test; a test's own monkeypatch.setenv still wins
    (it runs after this). monkeypatch restores the env on teardown; reset_config drops
    the cached Config on both sides. The cwd-relative liveness, deploy-lock and run-log paths
    are redirected under the same per-session state dir."""
    for name in REGISTERED_SETTING_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(TEST_STATE_SETTING, str(loom_test_state_dir / "checkpoints.sqlite"))
    monkeypatch.setenv(TEST_DATABASE_SETTING,
                       f"sqlite:///{tmp_path_factory.mktemp('db')}/loom.db")
    monkeypatch.delenv("LOOM_DEPLOY_LOCK", raising=False)
    for mod, attr, leaf in _STATE_PATH_REDIRECTS:
        monkeypatch.setattr(mod, attr, loom_test_state_dir / leaf)
    for stale in loom_test_state_dir.glob("persist-record-*.json"):
        stale.unlink()
    reset_config()
    yield
    reset_config()


@pytest.fixture
def plane_board(monkeypatch):
    """Name the Plane board explicitly (BOARD_BACKEND=plane): unset now resolves to local
    (board-unset-means-local-everywhere), so a test of Plane-board behaviour must say so."""
    monkeypatch.setenv("BOARD_BACKEND", "plane")
    reset_config()
