"""new-dependency-near-miss-refusal (B30 slice; SIMULATION E-matrix work-failure row, the
E14-adjacent WORK class): a dependency name the build NEWLY declares that is a near miss of a
well-known name is refused as a work failure of the PLAN before any check, commit or push.
Unjudgeable manifests are skipped loudly with a typed event. Always on, no setting.
Hermetic: real git in tmpdirs, FakePlane, injected seams, no network."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from loom.config import config, reset_config
from loom.core import dep_guard
from loom.core.contracts import PlanContract
from loom.core.dep_guard import (
    NearMiss,
    NearMissDependencyError,
    near_miss_additions,
    resembles,
    workspace_near_misses,
)
from loom.core.events import EventLedger, event_dependency_guard_manifest_skipped
from loom.core.graph import GraphDeps, _wave_execute
from loom.core.transports import AgentResult, TokenUsage
from loom.plane.mapping import gate_state_creates
from loom.plane.schemas import IssueCreate, ProjectCreate
from loom.storage import init_db, make_engine
from loom.workspace.git import run_git
from loom.workspace.isolation import Workspace
from tests.conftest import IDENT
from tests.fakes.plane import FakePlane

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _pin_check_commands_withheld_env_off(monkeypatch):
    """Pin CHECK_COMMANDS_WITHHELD_ENV off (it defaults on): these tests assert the host-env
    run_lint / import-smoke call shape and event counts of the switch-off path."""
    from loom.config import reset_config
    monkeypatch.setenv("CHECK_COMMANDS_WITHHELD_ENV", "false")
    reset_config()

_PY = "pyproject.toml"


def _pyproject(*deps: str) -> str:
    return "[project]\ndependencies=[" + ", ".join(json.dumps(d) for d in deps) + "]\n"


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


# ── pure classification ─────────────────────────────────────────────


def test_near_miss_flagged():
    """E-matrix work-failure row (B30): newly declared near misses are flagged, sorted."""
    out = near_miss_additions(_pyproject("httpx"),
                              _pyproject("httpx", "reqeusts>=2", "requets"), _PY)
    assert out == [NearMiss(_PY, "reqeusts", "requests"), NearMiss(_PY, "requets", "requests")]


def test_exact_well_known_not_flagged():
    """E-matrix work-failure row (B30): exact well-known names (any PEP 503 spelling) never flag,
    even when one edit from another well-known name."""
    post = _pyproject("requests", "Requests", "python_dateutil", "scapy")
    assert near_miss_additions(None, post, _PY) == []
    assert resembles("scapy", "pypi") is None
    assert resembles("preact", "npm") is None


def test_unrelated_not_flagged():
    """E-matrix work-failure row (B30): unrelated names are not flagged."""
    assert near_miss_additions(None, _pyproject("loomkit", "my-internal-lib"), _PY) == []


def test_base_declared_never_flagged():
    """E-matrix work-failure row (B30): a name declared at base is never flagged."""
    assert near_miss_additions(_pyproject("reqeusts"), _pyproject("reqeusts"), _PY) == []


def test_delimiter_only_variant_flagged():
    """E-matrix work-failure row (B30): a delimiter-only variant is a near miss."""
    assert resembles("pythondateutil", "pypi") == "python-dateutil"


def test_short_well_known_ignored():
    """E-matrix work-failure row (B30): well-known names under 5 chars are ignored."""
    assert near_miss_additions(None, _pyproject("rufff"), _PY) == []


def test_requirements_forms():
    """E-matrix work-failure row (B30): requirements.txt comments/options/URLs skipped."""
    text = ("# a comment\n"
            "-r other.txt\n"
            "--index-url x\n"
            "git+https://example.invalid/pkg.git\n"
            "httpx  # fine\n"
            'reqeusts[socks]>=2; python_version>"3"  # c\n')
    assert near_miss_additions(None, text, "requirements.txt") == [
        NearMiss("requirements.txt", "reqeusts", "requests")]


def test_pyproject_optional_and_groups():
    """E-matrix work-failure row (B30): optional-dependencies and dependency-groups are read;
    {include-group} entries are ignored."""
    text = ("[project]\nname = \"demo\"\ndependencies = []\n"
            "[project.optional-dependencies]\nweb = [\"flaks\"]\n"
            "[dependency-groups]\ndev = [\"pytset\"]\n"
            "all = [{include-group = \"dev\"}]\n")
    assert near_miss_additions(None, text, _PY) == [
        NearMiss(_PY, "flaks", "flask"), NearMiss(_PY, "pytset", "pytest")]


def test_package_json_sections():
    """E-matrix work-failure row (B30): package.json dev/peer sections; base absent."""
    text = json.dumps({"name": "x", "devDependencies": {"raect": "^18"},
                       "peerDependencies": {"lodahs": "^4"}})
    assert near_miss_additions(None, text, "package.json") == [
        NearMiss("package.json", "lodahs", "lodash"), NearMiss("package.json", "raect", "react")]


# ── workspace reader skips loudly ───────────────────────────────────


def test_unparseable_manifest_skipped_loudly(tmp_path):
    """E-matrix work-failure row (B30): an unparseable manifest is SKIPPED with exactly one
    typed dependency_guard_manifest_skipped event (reason unparseable), never raised."""
    repo, base = _repo(tmp_path / "r", {_PY: _pyproject("httpx")})
    (repo / _PY).write_text("not = [valid")
    events: list[tuple[str, dict]] = []
    assert workspace_near_misses(str(repo), base,
                                 emit=lambda k, d: events.append((k, d))) == []
    assert len(events) == 1
    kind, detail = events[0]
    assert kind == event_dependency_guard_manifest_skipped
    assert detail["reason"] == "unparseable"
    assert detail["manifest"] == _PY


def test_unresolvable_base_skipped(tmp_path):
    """E-matrix work-failure row (B30): an unresolvable base sha skips with one typed event."""
    repo, _ = _repo(tmp_path / "r", {_PY: _pyproject("httpx")})
    events: list[tuple[str, dict]] = []
    assert workspace_near_misses(str(repo), "sha-p1",
                                 emit=lambda k, d: events.append((k, d))) == []
    assert [(k, d["reason"]) for k, d in events] == [
        (event_dependency_guard_manifest_skipped, "base_unresolved")]


def test_error_names_both():
    """E-matrix work-failure row (B30): the refusal names declared and resembled names."""
    err = NearMissDependencyError([NearMiss(_PY, "reqeusts", "requests")])
    assert "reqeusts" in str(err) and "requests" in str(err)
    assert err.as_detail() == [
        {"manifest": _PY, "declared": "reqeusts", "resembles": "requests"}]


# ── run level (_wave_execute) ───────────────────────────────────────

_BASE_PYPROJECT = ('[project]\nname = "demo"\nversion = "0.1.0"\n'
                   'dependencies = ["httpx>=0.27"]\n\n[tool.ruff]\nline-length = 100\n')


class _DepAgent:
    def __init__(self, dep: str) -> None:
        self.dep = dep
        self.calls = 0

    def __call__(self, workspace, prompt, *, model, **kwargs) -> AgentResult:
        self.calls += 1
        f = Path(workspace.path) / _PY
        f.write_text(_BASE_PYPROJECT.replace('["httpx>=0.27"]', f'["httpx>=0.27", "{self.dep}"]'))
        return AgentResult(text="done", usage=TokenUsage(input_tokens=1, output_tokens=1))


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "ckpt.sqlite"))
    reset_config()
    yield monkeypatch
    reset_config()


def _plane_issue() -> tuple[FakePlane, str, str]:
    plane = FakePlane()
    pid = plane.create_project(ProjectCreate(name="depguard", identifier="DPG")).id
    for sc in gate_state_creates():
        plane.create_state(pid, sc)
    impl = next(s.id for s in plane.list_states(pid).results if s.name == "Implementing")
    iid = plane.create_issue(pid, IssueCreate(name="p1", state=impl)).id
    return plane, pid, iid


def _issue_state(plane: FakePlane, pid: str, iid: str) -> str:
    sid = plane.get_issue(pid, iid).state
    return next(s.name for s in plane.list_states(pid).results if s.id == sid)


def _run(tmp_path, dep: str):
    wt, _ = _repo(tmp_path / "wt", {_PY: _BASE_PYPROJECT, ".gitignore": ".venv/\n"})
    ruff = wt / ".venv" / "bin" / "ruff"
    ruff.parent.mkdir(parents=True, exist_ok=True)
    ruff.write_text("placeholder\n")

    def _provision(**kw):
        return Workspace(path=wt, branch="impl/p1", mode="worktree", lease_id="L1")

    lint: list = []
    smoke: list = []
    commits: list = []
    pushes: list = []
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    plane, pid, iid = _plane_issue()
    ledger = EventLedger(tmp_path / "events.jsonl")
    deps = GraphDeps(
        plane=plane, engine=engine, run_agent=_DepAgent(dep), ledger=ledger,
        provision=_provision,
        run_lint=lambda cmd, cwd, **kw: (lint.append(cmd), (0, ""))[1],
        import_smoke=lambda ws_path, base_sha: smoke.append((ws_path, base_sha)),
        commit_workspace=lambda ws_path, msg: (commits.append(msg), True)[1],
        push=lambda *a, **kw: pushes.append(a),
        registry_lookup=lambda ecosystem, name: -1e9,  # fake: released long before now=0
        sleep=lambda s: None, monotonic=lambda: 0.0, now=lambda: 0.0)
    state = {
        "user_id": "u1", "run_id": "r1", "repo_url": "/local",
        "waves": [["p1"]], "wave_index": 0, "failed_plans": [],
        "plane_refs": {"p1": {"project_id": pid, "issue_id": iid}},
        "plan_contracts": {"p1": PlanContract(
            slug="p1", title="t", objective="o", allowed_files=[_PY]).model_dump()},
        "brief": {"program": "prog", "use_cases": []}, "log": [],
    }
    out = _wave_execute(deps, state)
    return out, ledger, plane, pid, iid, lint, smoke, commits, pushes


def _work_failures(ledger: EventLedger) -> list[dict]:
    return [r for r in ledger.read() if r["kind"] == "work_failure"]


@pytest.mark.slow
def test_run_near_miss_refused_before_checks_and_push(tmp_path, env):
    """E-matrix work-failure row (B30): a newly declared near miss fails the PLAN as work
    before any check command, commit or push; the issue lands in Blocked."""
    out, ledger, plane, pid, iid, lint, smoke, commits, pushes = _run(tmp_path, "reqeusts>=2")
    assert "p1" in out["failed_plans"]
    assert lint == []
    assert smoke == []
    assert commits == []
    assert pushes == []
    failures = _work_failures(ledger)
    assert len(failures) == 1
    assert failures[0]["detail"]["reason"] == "near_miss_dependency"
    assert failures[0]["detail"]["near_misses"] == [
        {"manifest": _PY, "declared": "reqeusts", "resembles": "requests"}]
    text = out["task_results"]["p1"]["text"]
    assert "reqeusts" in text and "requests" in text
    assert _issue_state(plane, pid, iid) == "Blocked"


@pytest.mark.slow
def test_run_well_known_dependency_continues(tmp_path, env):
    """E-matrix work-failure row (B30): a well-known new dependency proceeds to the checks."""
    out, ledger, *_rest = _run(tmp_path, "requests>=2")
    _plane, _pid, _iid, lint, smoke, _commits, _pushes = _rest
    assert "p1" not in out["failed_plans"]
    assert lint != []
    assert len(smoke) == 1
    assert _work_failures(ledger) == []


def test_guard_has_no_setting():
    """E-matrix work-failure row (B30): the guard is always on: no config field, no env read."""
    names = [n for n in dir(config()) if "near_miss" in n or "dep_guard" in n]
    assert names == []
    src = Path(dep_guard.__file__).read_text(encoding="utf-8")
    assert "os.environ" not in src
    assert "getenv" not in src
