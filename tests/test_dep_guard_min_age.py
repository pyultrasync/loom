"""new-dependency-minimum-age-gate (SIMULATION E-matrix work-failure row, B30 follow-on, WORK
class): a dependency the build NEWLY declares whose first public-registry release is younger than
dep_guard.MIN_DEPENDENCY_AGE_DAYS is refused as a work failure of the PLAN; unknown names and an
unreachable registry only report. Always on, no setting. Hermetic: real git in tmpdirs,
FakePlane, a fake registry or httpx.MockTransport, sockets refused."""

from __future__ import annotations

import json
import socket
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from loom.core import dep_guard
from loom.core.dep_guard import (
    MIN_DEPENDENCY_AGE_DAYS,
    NearMissDependencyError,
    RegistryUnknownPackage,
    RegistryUnreachable,
    TooYoungDependencyError,
    default_registry_lookup,
)
from loom.core.events import (
    EventLedger,
    event_dependency_guard_manifest_skipped,
    event_dependency_registry_unknown,
    event_dependency_registry_unreachable,
    event_dependency_too_young_refused,
)
from loom.core.graph import GraphDeps, _refuse_near_miss_deps
from loom.plane.mapping import gate_state_creates
from loom.plane.schemas import IssueCreate, ProjectCreate
from loom.workspace.git import run_git
from tests.conftest import IDENT
from tests.fakes.plane import FakePlane

pytestmark = pytest.mark.unit

_NOW = 1_800_000_000.0
_DAY = 86400.0

_MANIFESTS: dict[str, tuple[str, Callable[..., str]]] = {
    "pypi": ("pyproject.toml",
             lambda *d: "[project]\ndependencies=[" + ", ".join(json.dumps(x) for x in d) + "]\n"),
    "npm": ("package.json",
            lambda *d: json.dumps({"dependencies": {x: "^1.0.0" for x in d}})),
}


@pytest.fixture(autouse=True)
def _no_sockets(monkeypatch):
    def _refuse(*_a, **_k):
        raise AssertionError("real network call attempted")

    monkeypatch.setattr(socket.socket, "connect", _refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", _refuse)
    monkeypatch.setattr(socket, "getaddrinfo", _refuse)
    monkeypatch.setattr(socket, "create_connection", _refuse)


def _git(repo: Path, *args: str) -> str:
    return run_git(["-C", str(repo), *args]).stdout


def _commit(repo: Path, msg: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, *IDENT, "commit", "-q", "-m", msg)
    return _git(repo, "rev-parse", "HEAD").strip()


def _repo(root: Path, files: dict[str, str]) -> tuple[Path, str]:
    run_git(["init", "-q", "--initial-branch=main", str(root)])
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    return root, _commit(root, "base")


def _plane_issue() -> tuple[FakePlane, str, str]:
    plane = FakePlane()
    pid = plane.create_project(ProjectCreate(name="depage", identifier="DPA")).id
    for sc in gate_state_creates():
        plane.create_state(pid, sc)
    impl = next(s.id for s in plane.list_states(pid).results if s.name == "Implementing")
    iid = plane.create_issue(pid, IssueCreate(name="p1", state=impl)).id
    return plane, pid, iid


def _issue_state(plane: FakePlane, pid: str, iid: str) -> str:
    sid = plane.get_issue(pid, iid).state
    return next(s.name for s in plane.list_states(pid).results if s.id == sid)


class FakeRegistry:
    """THE fake registry seam: canned first-release timestamps or exceptions by name."""

    def __init__(self, answers: dict[str, float | Exception]) -> None:
        self.answers = answers
        self.calls: list[tuple[str, str]] = []

    def __call__(self, ecosystem: str, name: str) -> float:
        self.calls.append((ecosystem, name))
        answer = self.answers[name]
        if isinstance(answer, Exception):
            raise answer
        return answer


def _guard(tmp_path: Path, eco: str, answers: dict[str, float | Exception],
           new_dep: str = "zzq-fresh-lib"):
    manifest, render = _MANIFESTS[eco]
    repo, base_sha = _repo(tmp_path / "repo", {manifest: render("zzq-old-base")})
    (repo / manifest).write_text(render("zzq-old-base", new_dep))
    plane, pid, iid = _plane_issue()
    ledger = EventLedger(tmp_path / "events.jsonl")
    fake = FakeRegistry(answers)
    deps = GraphDeps(plane=plane, engine=None, run_agent=lambda *a, **k: None, ledger=ledger,
                     registry_lookup=fake, now=lambda: _NOW)
    result = _refuse_near_miss_deps(deps, {"run_id": "r1"}, str(repo), base_sha, "p1",
                                    pid, iid, "Implementing")
    return result, ledger, fake, plane, pid, iid


def _rows(ledger: EventLedger, kind: str) -> list[dict]:
    return [r for r in ledger.read() if r["kind"] == kind]


@pytest.mark.parametrize("eco", ["pypi", "npm"])
def test_young_new_dependency_refused(tmp_path, eco):
    """E-matrix work-failure row (B30): a new dependency first released 2 days ago is refused
    as WORK: one too-young event, one work_failure, issue Blocked."""
    result, ledger, _fake, plane, pid, iid = _guard(
        tmp_path, eco, {"zzq-fresh-lib": _NOW - 2 * _DAY})
    assert isinstance(result, TooYoungDependencyError)
    rows = _rows(ledger, event_dependency_too_young_refused)
    assert len(rows) == 1
    assert rows[0]["detail"]["package"] == "zzq-fresh-lib"
    assert rows[0]["detail"]["age_days"] == 2
    assert rows[0]["detail"]["min_age_days"] == MIN_DEPENDENCY_AGE_DAYS
    failures = _rows(ledger, "work_failure")
    assert len(failures) == 1
    assert failures[0]["detail"]["reason"] == "too_young_dependency"
    assert _issue_state(plane, pid, iid) == "Blocked"


@pytest.mark.parametrize("eco", ["pypi", "npm"])
def test_old_new_dependency_passes(tmp_path, eco):
    """E-matrix work-failure row (B30): a new dependency older than the minimum passes."""
    result, ledger, *_ = _guard(
        tmp_path, eco, {"zzq-fresh-lib": _NOW - (MIN_DEPENDENCY_AGE_DAYS + 30) * _DAY})
    assert result is None
    assert _rows(ledger, event_dependency_too_young_refused) == []
    assert _rows(ledger, "work_failure") == []


@pytest.mark.parametrize("eco", ["pypi", "npm"])
def test_base_declared_never_looked_up(tmp_path, eco):
    """E-matrix work-failure row (B30): only NEW names reach the registry; a base-declared
    name is never looked up (a lookup of it would KeyError in the fake)."""
    result, _ledger, fake, *_ = _guard(
        tmp_path, eco, {"zzq-fresh-lib": _NOW - (MIN_DEPENDENCY_AGE_DAYS + 30) * _DAY})
    assert result is None
    assert fake.calls == [(eco, "zzq-fresh-lib")]


@pytest.mark.parametrize("eco", ["pypi", "npm"])
def test_unknown_package_reports_not_refused(tmp_path, eco):
    """E-matrix work-failure row (B30): an unknown name emits one registry_unknown event and
    is not refused."""
    result, ledger, *_ = _guard(tmp_path, eco, {"zzq-fresh-lib": RegistryUnknownPackage("not_found")})
    assert result is None
    rows = _rows(ledger, event_dependency_registry_unknown)
    assert len(rows) == 1
    assert rows[0]["detail"]["package"] == "zzq-fresh-lib"
    assert _rows(ledger, event_dependency_too_young_refused) == []
    assert _rows(ledger, "work_failure") == []


@pytest.mark.parametrize("eco", ["pypi", "npm"])
def test_unreachable_registry_reports_not_refused(tmp_path, eco):
    """E-matrix work-failure row (B30): an unreachable registry emits one registry_unreachable
    event and is not refused."""
    result, ledger, *_ = _guard(
        tmp_path, eco, {"zzq-fresh-lib": RegistryUnreachable("ConnectTimeout")})
    assert result is None
    assert len(_rows(ledger, event_dependency_registry_unreachable)) == 1
    assert _rows(ledger, event_dependency_too_young_refused) == []
    assert _rows(ledger, "work_failure") == []


def test_near_miss_takes_precedence_no_lookup(tmp_path):
    """E-matrix work-failure row (B30): a near miss is refused as before and the registry is
    never consulted."""
    result, _ledger, fake, *_ = _guard(tmp_path, "pypi", {}, new_dep="reqeusts")
    assert isinstance(result, NearMissDependencyError)
    assert fake.calls == []


def test_min_age_constant_is_read(tmp_path, monkeypatch):
    """E-matrix work-failure row (B30): the module constant, not a literal, gates the age."""
    monkeypatch.setattr(dep_guard, "MIN_DEPENDENCY_AGE_DAYS", 1)
    result, *_ = _guard(tmp_path, "pypi", {"zzq-fresh-lib": _NOW - 2 * _DAY})
    assert result is None


def test_event_kinds_distinct():
    """E-matrix work-failure row (B30): the four dependency-guard event kinds are distinct."""
    assert len({event_dependency_too_young_refused, event_dependency_registry_unknown,
                event_dependency_registry_unreachable,
                event_dependency_guard_manifest_skipped}) == 4


def test_graph_deps_default_is_real_lookup():
    """E-matrix work-failure row (B30): with no fake injected, GraphDeps uses the real lookup."""
    assert GraphDeps.__dataclass_fields__["registry_lookup"].default is default_registry_lookup


def test_first_release_from_payload():
    """E-matrix work-failure row (B30): first-release parsing for pypi and npm payloads."""
    pypi = {"releases": {
        "1.0": [{"upload_time_iso_8601": "2020-01-02T00:00:00.000000Z"}],
        "0.1": [{"upload_time_iso_8601": "2019-05-01T00:00:00Z"}],
        "0.0": []}}
    assert dep_guard._first_release_from_payload("pypi", pypi) == \
        datetime(2019, 5, 1, tzinfo=UTC).timestamp()
    npm = {"time": {"created": "2021-03-04T05:06:07.890Z"}}
    assert dep_guard._first_release_from_payload("npm", npm) == \
        datetime(2021, 3, 4, 5, 6, 7, 890000, tzinfo=UTC).timestamp()
    assert dep_guard._first_release_from_payload("pypi", {"releases": {}}) is None
    assert dep_guard._first_release_from_payload("pypi", {}) is None
    assert dep_guard._first_release_from_payload("npm", {}) is None


def test_default_lookup_status_mapping():
    """E-matrix work-failure row (B30): the real lookup maps 404 -> unknown, other non-200 and
    transport errors -> unreachable, 200 -> timestamp (MockTransport, no sockets)."""
    def _status(code: int) -> httpx.MockTransport:
        return httpx.MockTransport(lambda _req: httpx.Response(code))

    with pytest.raises(RegistryUnknownPackage):
        default_registry_lookup("pypi", "zzq-x", transport=_status(404))
    with pytest.raises(RegistryUnreachable):
        default_registry_lookup("pypi", "zzq-x", transport=_status(503))

    def _timeout(_req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("t")

    with pytest.raises(RegistryUnreachable):
        default_registry_lookup("npm", "zzq-x", transport=httpx.MockTransport(_timeout))

    seen: list[str] = []

    def _ok(req: httpx.Request) -> httpx.Response:
        seen.append(str(req.url))
        return httpx.Response(200, json={"time": {"created": "2021-03-04T05:06:07Z"}})

    ts = default_registry_lookup("npm", "@babel/core", transport=httpx.MockTransport(_ok))
    assert ts == datetime(2021, 3, 4, 5, 6, 7, tzinfo=UTC).timestamp()
    assert seen == ["https://registry.npmjs.org/@babel%2Fcore"]
