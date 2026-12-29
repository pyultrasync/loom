"""commit-adoption-typed-event: when loom's commit step finds nothing to commit but
the workspace HEAD moved off the pre-step sha (the agent committed the work itself),
loom adopts that HEAD and emits exactly ONE typed `commit_adopted` event carrying the
sha and git's own recorded author. A loom-made commit emits nothing.

SIMULATION coverage: S1-7 (implementer via run_agent in wave_execute) plus the
red-review repair adoption path. Hermetic: real git in tmpdirs with identities set
locally / via `-c` (CI has no global identity), injected clocks, no network.
"""

from __future__ import annotations

import pytest

import loom.core.graph as G
from loom.core.contracts import PlanContract as PC
from loom.core.events import EventLedger, event_commit_adopted
from loom.core.graph import GraphDeps
from loom.core.transports import AgentResult, TokenUsage
from loom.storage import init_db, make_engine
from loom.workspace.git import LOOM_COMMIT_NAME, run_git
from loom.workspace.isolation import Workspace

pytestmark = [pytest.mark.unit, pytest.mark.slow]


@pytest.fixture(autouse=True)
def _pin_check_commands_withheld_env_off(monkeypatch):
    """Pin CHECK_COMMANDS_WITHHELD_ENV off (it defaults on): these tests assert the host-env
    run_lint / import-smoke call shape and event counts of the switch-off path."""
    from loom.config import reset_config
    monkeypatch.setenv("CHECK_COMMANDS_WITHHELD_ENV", "false")
    reset_config()


def _git(repo, *args):
    return run_git(["-C", str(repo), *args])


def _repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Base Person")
    _git(repo, "config", "user.email", "base@example.com")
    (repo / "seed.txt").write_text("seed\n")
    _git(repo, "add", "seed.txt")
    _git(repo, "-c", "user.name=Base Person", "-c", "user.email=base@example.com",
         "commit", "-q", "-m", "seed")
    return repo


def _agent_commit(repo):
    (repo / "a.py").write_text("x = 1\n")
    _git(repo, "-c", "user.name=Agent Person", "-c", "user.email=agent@example.com",
         "add", "-A")
    _git(repo, "-c", "user.name=Agent Person", "-c", "user.email=agent@example.com",
         "commit", "-q", "-m", "agent")


def _drive(monkeypatch, tmp_path, repo, agent_fn):
    monkeypatch.setattr(G, "_pl_transition", lambda *a, **k: None)
    monkeypatch.setattr(G, "_revert_forbidden", lambda *a, **k: [])
    monkeypatch.setattr(G, "_lint_gate", lambda *a, **k: [])
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    ledger = EventLedger(tmp_path / "events.jsonl")
    deps = GraphDeps(
        plane=None, engine=engine, ledger=ledger,
        run_agent=lambda ws, prompt, **kw: (agent_fn(), AgentResult(
            text="ok", usage=TokenUsage(input_tokens=1, output_tokens=1)))[1],
        import_smoke=lambda ws_path, base_sha: None,
        run_gate2=lambda workspace, contract: (0, ""),
        provision=lambda **kw: Workspace(path=repo, branch="main",
                                         mode="worktree", lease_id="L1"),
        sleep=lambda s: None, monotonic=lambda: 0.0, now=lambda: 0.0,
    )
    state = {
        "user_id": "u1", "run_id": "r1", "repo_url": "https://x/y",
        "waves": [["p1"]], "wave_index": 0, "failed_plans": [],
        "plane_refs": {"p1": {"project_id": "P", "issue_id": "I"}},
        "plan_contracts": {"p1": PC(slug="p1", title="t", objective="o",
                                    allowed_files=["a.py"]).model_dump()},
        "log": [],
    }
    result = G._wave_execute(deps, state)
    return result, [r for r in ledger.read() if r["kind"] == event_commit_adopted]


def test_agent_made_commit_is_adopted_with_one_typed_event(monkeypatch, tmp_path):
    """S1-7: the implementer commits its own work, loom's commit step finds a clean
    tree, HEAD is adopted, and exactly one commit_adopted names git's author."""
    repo = _repo(tmp_path)
    seed_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()

    result, events = _drive(monkeypatch, tmp_path, repo, lambda: _agent_commit(repo))

    assert len(events) == 1
    ev = events[0]
    assert ev["run_id"] == "r1"
    assert ev["plan_slug"] == "p1"
    head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    assert ev["detail"]["sha"] == head == result["commit_shas"]["p1"]
    assert ev["detail"]["author_name"] == "Agent Person"
    assert ev["detail"]["author_email"] == "agent@example.com"
    assert ev["detail"]["stage"] == "wave_execute"
    assert ev["detail"]["prior_sha"] == seed_sha


def test_loom_made_commit_emits_no_adoption_event(monkeypatch, tmp_path):
    """S1-7: the implementer only edits; loom commits under its own identity and
    no adoption event is emitted."""
    repo = _repo(tmp_path)

    def _write():
        (repo / "a.py").write_text("x = 1\n")

    _result, events = _drive(monkeypatch, tmp_path, repo, _write)

    assert events == []
    assert _git(repo, "log", "-1", "--format=%an").stdout.strip() == LOOM_COMMIT_NAME


def test_red_review_repair_path_emits_on_adoption_only(tmp_path):
    """S1-7 red-review repair: an agent-made repair commit is adopted with one event
    staged red_review_repair; a loom-made commit (committed=True) adds none."""
    repo = _repo(tmp_path)
    seed_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    ledger = EventLedger(tmp_path / "events.jsonl")
    deps = GraphDeps(
        plane=None, engine=engine, ledger=ledger,
        run_agent=lambda ws, prompt, **kw: AgentResult(
            text="ok", usage=TokenUsage(input_tokens=1, output_tokens=1)),
    )
    _agent_commit(repo)

    def _events():
        return [r for r in ledger.read() if r["kind"] == event_commit_adopted]

    G._note_commit_adoption(deps, {"run_id": "r1"}, "p1", str(repo), False, seed_sha,
                            stage="red_review_repair")
    events = _events()
    assert len(events) == 1
    assert events[0]["detail"]["stage"] == "red_review_repair"
    assert events[0]["detail"]["author_name"] == "Agent Person"

    G._note_commit_adoption(deps, {"run_id": "r1"}, "p1", str(repo), True, seed_sha,
                            stage="red_review_repair")
    assert len(_events()) == 1
