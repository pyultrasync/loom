"""ship-red-repair-near-miss-dep-guard (S1 step 12; SIMULATION E-matrix work-failure row (B30)):
a ship red-check repair round that NEWLY declares a dependency which is a near miss of a
well-known name is refused with the typed ship_repair.REFUSED_NEAR_MISS_DEP token, records one
work failure naming both names, moves the issue to Blocked and is never pushed. A well-known
new dependency is still pushed. Always on, no setting. Hermetic: real git in tmpdirs,
FakePlane, injected seams, no network."""

from __future__ import annotations

import socket
from pathlib import Path

import pytest

from loom.config import config, reset_config
from loom.core import graph, ship, ship_repair
from loom.core.contracts import PlanContract
from loom.core.events import (
    EventLedger,
    event_dependency_too_young_refused,
    event_ship_red_repair_exhausted,
)
from loom.core.graph import GraphDeps
from loom.core.transports import AgentResult, TokenUsage
from loom.plane.mapping import gate_state_creates
from loom.plane.schemas import IssueCreate, ProjectCreate
from loom.storage import init_db, make_engine
from loom.workspace.isolation import Workspace
from tests.fakes.plane import FakePlane
from tests.test_dep_guard import _PY, _commit, _git, _issue_state, _repo

pytestmark = [pytest.mark.unit, pytest.mark.slow]

_BASE = '[project]\nname = "demo"\nversion = "0.1.0"\ndependencies = ["httpx>=0.27"]\n'


@pytest.fixture(autouse=True)
def _no_sockets(monkeypatch):
    def _refuse(*_a, **_k):
        raise AssertionError("real network call attempted")

    monkeypatch.setattr(socket.socket, "connect", _refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", _refuse)
    monkeypatch.setattr(socket, "getaddrinfo", _refuse)
    monkeypatch.setattr(socket, "create_connection", _refuse)


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "ckpt.sqlite"))
    # Near-miss-dep scope: pin the default-on repair-head guard off.
    monkeypatch.setenv("REPAIR_HEAD_GUARD", "false")
    reset_config()
    yield monkeypatch
    reset_config()


class _FakeRegistry:
    def __init__(self, answers):
        self.answers = answers
        self.calls: list[tuple[str, str]] = []

    def __call__(self, ecosystem, name) -> float:
        self.calls.append((ecosystem, name))
        return self.answers[name]


def _setup(tmp_path: Path, dep: str, first_release: dict[str, float] | None = None):
    wt, base = _repo(tmp_path / "wt", {_PY: _BASE})
    plane = FakePlane()
    pid = plane.create_project(ProjectCreate(name="redrepair", identifier="RRN")).id
    for sc in gate_state_creates():
        plane.create_state(pid, sc)
    approved = next(s.id for s in plane.list_states(pid).results if s.name == "Approved")
    iid = plane.create_issue(pid, IssueCreate(name="p1", state=approved)).id

    def agent(workspace, prompt, *, model, **kw) -> AgentResult:
        (Path(workspace.path) / _PY).write_text(
            _BASE.replace('["httpx>=0.27"]', f'["httpx>=0.27", "{dep}"]'))
        return AgentResult(text="done", usage=TokenUsage(input_tokens=1, output_tokens=1))

    pushes: list = []
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    deps = GraphDeps(
        plane=plane, engine=engine, run_agent=agent,
        ledger=EventLedger(tmp_path / "events.jsonl"),
        run_lint=lambda cmd, cwd, **kw: (0, ""),
        commit_workspace=lambda p, m: (_commit(Path(p), m), True)[1],
        push=lambda *a, **kw: pushes.append(1),
        # THE fake registry seam: released ~31y before now=0
        registry_lookup=_FakeRegistry(first_release if first_release is not None
                                      else {"requests": -1e9, "reqeusts": -1e9}),
        sleep=lambda s: None, monotonic=lambda: 0.0, now=lambda: 0.0)
    ws = Workspace(path=wt, branch="loom/p1", mode="worktree", lease_id="L1")
    plan = PlanContract(slug="p1", title="t", objective="o", allowed_files=[_PY])
    ref = {"project_id": pid, "issue_id": iid}
    state = {"run_id": "r1", "user_id": "u1"}

    def round_(blocked):
        return graph._ship_red_repair_round(deps, state, ws, plan, "p1", ref, blocked,
                                            prior_sha=base)

    return round_, deps, plane, pid, iid, wt, base, pushes


def _work_failures(deps: GraphDeps) -> list[dict]:
    return [r for r in deps.ledger.read() if r["kind"] == "work_failure"]


def test_red_repair_near_miss_refused_names_both(tmp_path, env):
    """S1 step 12 / E-matrix work-failure row (B30): a near-miss dependency added by the
    repair round is refused with the typed token, names both, and Blocks the issue."""
    round_, deps, plane, pid, iid, _wt, _base, _pushes = _setup(tmp_path, "reqeusts>=2")
    sha, reason, detail = round_(ship.CIBlocked("red"))
    assert sha is None
    assert reason == ship_repair.REFUSED_NEAR_MISS_DEP
    assert "reqeusts" in detail and "requests" in detail
    assert _issue_state(plane, pid, iid) == "Blocked"
    failures = _work_failures(deps)
    assert len(failures) == 1
    assert failures[0]["detail"]["reason"] == "near_miss_dependency"
    assert failures[0]["detail"]["near_misses"] == [
        {"manifest": _PY, "declared": "reqeusts", "resembles": "requests"}]


def test_red_repair_near_miss_never_pushed(tmp_path, env):
    """S1 step 12 / E-matrix work-failure row (B30): the refused repaired head is never
    pushed; the exhausted event carries the typed reason and both names."""
    round_, _deps, _plane, _pid, _iid, _wt, base, pushes = _setup(tmp_path, "reqeusts>=2")
    emitted: list[tuple[str, dict]] = []

    def wait(_sha):
        raise ship.CIBlocked("red")

    with pytest.raises(ship.CIBlocked):
        ship_repair.wait_green_with_repair(
            base, wait=wait, repair=round_, push=lambda: pushes.append(1),
            emit=lambda k, d: emitted.append((k, d)), max_rounds=1)
    assert pushes == []
    exhausted = [d for k, d in emitted if k == event_ship_red_repair_exhausted]
    assert len(exhausted) == 1
    assert exhausted[0]["reason"] == ship_repair.REFUSED_NEAR_MISS_DEP
    assert "reqeusts" in exhausted[0]["output"] and "requests" in exhausted[0]["output"]


def test_red_repair_well_known_dep_pushes_repaired_head(tmp_path, env):
    """S1 step 12 / E-matrix work-failure row (B30): a well-known new dependency is not
    refused; the repaired head is pushed and goes green."""
    round_, deps, plane, pid, iid, wt, base, pushes = _setup(tmp_path, "requests>=2")
    calls = {"n": 0}

    def wait(_sha):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ship.CIBlocked("red")

    out = ship_repair.wait_green_with_repair(
        base, wait=wait, repair=round_, push=lambda: pushes.append(1),
        emit=lambda k, d: None, max_rounds=1)
    assert out == _git(wt, "rev-parse", "HEAD").strip()
    assert out != base
    assert pushes == [1]
    assert _work_failures(deps) == []
    assert _issue_state(plane, pid, iid) == "Approved"


def test_near_miss_token_typed_and_no_setting():
    """S1 step 12 / E-matrix work-failure row (B30): the refusal token is a distinct typed
    constant and the guard sits behind no setting."""
    assert ship_repair.REFUSED_NEAR_MISS_DEP not in {
        ship_repair.EXHAUSTED_ROUNDS, ship_repair.REFUSED_NO_CHANGE,
        ship_repair.REFUSED_PREPUSH}
    assert [n for n in dir(config()) if "near_miss" in n or "red_repair_dep" in n] == []


def _too_young_rows(deps: GraphDeps) -> list[dict]:
    return [r for r in deps.ledger.read() if r["kind"] == event_dependency_too_young_refused]


def test_red_repair_too_young_dep_refused_typed_never_pushed(tmp_path, env):
    """SIMULATION E-matrix work-failure row (B30): a repair round that newly declares a
    dependency first released 2 days ago is refused with the typed too-young token, records
    one work failure and one too-young event, moves the issue to Blocked and is never
    pushed."""
    round_, deps, plane, pid, iid, _wt, base, pushes = _setup(
        tmp_path, "zzq-fresh-lib>=1", {"zzq-fresh-lib": -2 * 86400.0})
    emitted: list[tuple[str, dict]] = []

    def wait(_sha):
        raise ship.CIBlocked("red")

    with pytest.raises(ship.CIBlocked):
        ship_repair.wait_green_with_repair(
            base, wait=wait, repair=round_, push=lambda: pushes.append(1),
            emit=lambda k, d: emitted.append((k, d)), max_rounds=1)
    assert pushes == []
    exhausted = [d for k, d in emitted if k == event_ship_red_repair_exhausted]
    assert len(exhausted) == 1
    assert exhausted[0]["reason"] == ship_repair.REFUSED_TOO_YOUNG_DEP
    failures = _work_failures(deps)
    assert len(failures) == 1
    assert failures[0]["detail"]["reason"] == "too_young_dependency"
    young = _too_young_rows(deps)
    assert len(young) == 1
    assert young[0]["detail"]["package"] == "zzq-fresh-lib"
    assert young[0]["detail"]["age_days"] == 2
    assert _issue_state(plane, pid, iid) == "Blocked"


def test_red_repair_well_known_dep_judged_by_registry(tmp_path, env):
    """SIMULATION E-matrix work-failure row (B30): a well-known new dependency passes the
    repair round because the age gate judged it via the registry seam, not because the gate
    was bypassed."""
    round_, deps, _plane, _pid, _iid, _wt, _base, _pushes = _setup(tmp_path, "requests>=2")
    sha, reason, _output = round_(ship.CIBlocked("red"))
    assert sha is not None
    assert reason == ""
    assert deps.registry_lookup.calls == [("pypi", "requests")]
    assert _too_young_rows(deps) == []


def test_too_young_token_distinct():
    """SIMULATION E-matrix work-failure row (B30): the too-young refusal token is a distinct
    typed constant."""
    assert ship_repair.REFUSED_TOO_YOUNG_DEP not in {
        ship_repair.EXHAUSTED_ROUNDS, ship_repair.REFUSED_NO_CHANGE,
        ship_repair.REFUSED_PREPUSH, ship_repair.REFUSED_NEAR_MISS_DEP}
