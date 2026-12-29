"""b38 network canary gate — the admission-time reachability probe.

SIMULATION E13/E14 (resource pause — the substrate/network is down): a run that
targets an unreachable https repo host is stopped AT THE DOOR with a typed,
resource-classified NetworkUnavailable naming the host, before any DB row or
token spend; a local-path repo has no host and is exempt (the opener is never
invoked). The offline->online recovery is edge-logged exactly once.
"""

from urllib.error import HTTPError, URLError

import pytest
from sqlmodel import Session, select

from loom.config import reset_config
from loom.core import network_gate
from loom.core.failures import classify_failure
from loom.core.network_gate import NetworkUnavailable, check_network_reachable
from loom.runner import Runner
from loom.server.runs import GRAPH_RUN_ARGV, create_run
from loom.storage import Run, RunStatus, init_db, make_engine
from tests.conftest import FakeClock

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _reset_edge_flag():
    network_gate._reset_state()
    yield
    network_gate._reset_state()


class FakeProc:
    def __init__(self, pid=7100):
        self.pid = pid

    def poll(self):
        return None


class FakeSpawn:
    def __init__(self):
        self.calls = []

    def __call__(self, argv):
        self.calls.append(argv)
        return FakeProc()


def _make_engine(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    return engine


def _make_runner(spawn):
    clock = FakeClock()
    return Runner(
        per_user_max_parallel=4,
        max_parallel_agents=8,
        spawn=spawn,
        killpg=lambda pgid, sig: None,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
    )


def _boom(url, *, timeout):
    raise AssertionError(f"opener must NOT be called: {url}")


def test_reachable_host_returns_silently():
    """SIMULATION E13/E14: a reachable host lets admission proceed — no raise, and
    the host (not the full path) is what is probed with the 5s default timeout."""
    seen = []
    check_network_reachable(
        "https://github.com/o/r",
        opener=lambda url, *, timeout: seen.append((url, timeout)),
    )
    assert seen == [("https://github.com", 5.0)]


def test_connection_refused_raises_typed_with_host():
    """SIMULATION E13/E14: a connection-refused probe -> NetworkUnavailable(host)."""
    def refused(url, *, timeout):
        raise URLError("Connection refused")

    with pytest.raises(NetworkUnavailable) as exc:
        check_network_reachable("https://github.com/o/r", opener=refused)
    assert exc.value.host == "github.com"
    assert "github.com" in str(exc.value)


def test_timeout_raises_typed():
    """SIMULATION E13/E14: a timeout probe -> NetworkUnavailable, one verdict (no retry)."""
    def slow(url, *, timeout):
        raise TimeoutError("timed out")

    with pytest.raises(NetworkUnavailable):
        check_network_reachable("https://github.com/o/r", opener=slow)


def test_http_status_counts_as_reachable():
    """A host that answers with any HTTP status (even 4xx via HTTPError) is
    reachable — only a connection-level failure is offline."""
    def answered(url, *, timeout):
        raise HTTPError(url, 403, "Forbidden", {}, None)

    check_network_reachable("https://github.com/o/r", opener=answered)  # no raise


def test_local_path_never_invokes_opener():
    """A local filesystem repo has no host — the opener is never called."""
    check_network_reachable("/tmp/repo", opener=_boom)  # _boom asserts if called


def test_edge_triggered_logging_offline_then_online_once():
    """SIMULATION E13/E14: the offline->online transition is logged EXACTLY once,
    never per reachable call."""
    logs = []
    state = {"reachable": False}

    def opener(url, *, timeout):
        if not state["reachable"]:
            raise URLError("Connection refused")

    def log(*args):
        logs.append(args)

    with pytest.raises(NetworkUnavailable):
        check_network_reachable("https://github.com/o/r", opener=opener, log=log)
    assert logs == []  # a failing probe does not log a recovery
    state["reachable"] = True
    check_network_reachable("https://github.com/o/r", opener=opener, log=log)
    assert len(logs) == 1  # offline->online logged once
    check_network_reachable("https://github.com/o/r", opener=opener, log=log)
    assert len(logs) == 1  # still online — no per-call spam


def test_classify_failure_maps_network_unavailable_to_resource():
    """The typed rejection integrates with the §6.1 taxonomy as `resource`."""
    assert classify_failure(NetworkUnavailable("github.com")) == "resource"


@pytest.mark.usefixtures("plane_board")
def test_create_run_local_path_never_probes(tmp_path):
    """SIMULATION E13/E14: create_run with a local repo never invokes the opener
    and enqueues normally."""
    reset_config()
    engine = _make_engine(tmp_path)
    spawn = FakeSpawn()
    runner = _make_runner(spawn)

    run_id = create_run(
        engine, runner, user_id="u", repo_url="/tmp/repo", need="x",
        now=lambda: 10.0, opener=_boom,
    )

    with Session(engine) as session:
        assert session.get(Run, run_id).status == RunStatus.queued
    assert spawn.calls == [GRAPH_RUN_ARGV(run_id)]


def test_create_run_https_offline_rejects_before_any_db_row(tmp_path):
    """SIMULATION E13/E14: create_run with an unreachable https host raises
    NetworkUnavailable and writes NO DB row and spawns nothing."""
    reset_config()
    engine = _make_engine(tmp_path)
    spawn = FakeSpawn()
    runner = _make_runner(spawn)

    def refused(url, *, timeout):
        raise URLError("Connection refused")

    with pytest.raises(NetworkUnavailable):
        create_run(
            engine, runner, user_id="u", repo_url="https://github.com/o/r",
            need="x", now=lambda: 10.0, opener=refused,
        )

    with Session(engine) as session:
        assert session.exec(select(Run)).all() == []
    assert spawn.calls == []
