"""Budget-pause tests (SIMULATION E10 — quota_paused disposition).

Hermetic: tmp-path engines + checkpoint DBs, THE fakes (FakePlane), injected
run_agent/sleep/monotonic/now — no network, no real subprocess, no real clock.

test_run_pauses_at_node_boundary_when_over_cap:
    A run whose recorded spend already exceeds the effective cap is stopped by
    the between-node budget guard BEFORE vp executes. The run row lands in
    quota_paused; run_agent is never called; no failure record is written.

test_resume_after_cap_raise_runs_to_completion:
    A run whose spend is well below the cap completes normally (status=done,
    zero failure records) — demonstrating the guard is a no-op when spend < cap
    (i.e. the operator has raised the cap or it was always sufficient).
"""

from __future__ import annotations

import pytest
from sqlmodel import Session

from loom.config import config, reset_config
from loom.core.contracts import RoadmapContract
from loom.core.events import EventLedger
from loom.core.graph import GraphDeps
from loom.core.graph_main import main
from loom.core.transports import AgentResult, TokenUsage
from loom.storage import Run, RunStatus, init_db, make_engine, record_quota
from loom.workspace.isolation import Workspace
from tests.fakes.plane import FakePlane

pytestmark = pytest.mark.unit

REPO_URL = "https://github.com/acme/demo"


# ── fixtures ──────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH",
                       str(tmp_path / "state" / "ckpt.sqlite"))
    monkeypatch.delenv("RUN_BUDGET_TOKENS", raising=False)
    reset_config()
    yield monkeypatch
    reset_config()


# ── helpers ───────────────────────────────────────────────────────────


def _make_engine(tmp_path, name: str = "loom.db"):
    engine = make_engine(f"sqlite:///{tmp_path / name}")
    init_db(engine)
    return engine


def _seed_run(engine, run_id: str, user_id: str = "u1") -> None:
    with Session(engine) as session:
        session.add(Run(run_id=run_id, user_id=user_id, need="build",
                        repo_url=REPO_URL, status=RunStatus.queued))
        session.commit()


def _run_row(engine, run_id: str) -> Run:
    with Session(engine) as session:
        return session.get(Run, run_id)


def _ledger_records(ledger: EventLedger) -> list[dict]:
    return ledger.read()


def _make_deps(tmp_path, engine, run_agent, *, ledger=None):
    if ledger is None:
        ledger = EventLedger(tmp_path / "events.jsonl", now=lambda: 1.0)
    return GraphDeps(
        plane=FakePlane(),
        engine=engine,
        run_agent=run_agent,
        push=lambda *a, **kw: None,
        run_gate2=lambda workspace, contract: (0, ""),
        ledger=ledger,
        provision=lambda **kw: Workspace(
            path=tmp_path / "wt", branch="", mode="worktree", lease_id=""),
        head_sha=lambda p: "sha1",
        commit_workspace=lambda p, m: True,
        integrate_local=lambda p, u, s: None,
        ship_token=lambda user_id: "",
        sleep=lambda seconds: None,
        monotonic=lambda: 1.0,
        now=lambda: 1000.0,
    )


# ── tests ─────────────────────────────────────────────────────────────


def test_run_pauses_at_node_boundary_when_over_cap(tmp_path, env):
    """SIMULATION E10 — budget guard fires before vp, pausing the run.

    Spend 1000 tokens pre-seeded, cap set to 900. The between-node guard at
    the 'vp' boundary detects spend >= cap and raises RunBudgetExceeded before
    the vp node body runs. graph_main catches it and writes quota_paused.
    run_agent must NOT be called (vp never started).
    """
    engine = _make_engine(tmp_path)
    _seed_run(engine, "r1")

    with Session(engine) as session:
        record_quota(session, user_id="u1", run_id="r1",
                     input_tokens=500, output_tokens=500, now=lambda: 1.0)

    env.setenv("RUN_BUDGET_TOKENS", "900")
    reset_config()

    agent_calls: list = []

    def run_agent(workspace, prompt, *, model, **kwargs) -> AgentResult:
        agent_calls.append((model, prompt))
        return AgentResult(text="", usage=TokenUsage(input_tokens=0, output_tokens=0))

    ledger = EventLedger(tmp_path / "events.jsonl", now=lambda: 1.0)
    deps = _make_deps(tmp_path, engine, run_agent, ledger=ledger)

    result = main(["--run", "r1"], deps=deps)
    assert result == 0

    row = _run_row(engine, "r1")
    assert row.status == RunStatus.quota_paused
    assert row.pending_gate == {
        "kind": "budget",
        "spend": 1000,
        "cap": 900,
        "boundary": "vp",
    }

    assert agent_calls == [], "run_agent must not be called — guard fires before vp"

    bad_kinds = {"work_failure", "run_failure"}
    assert all(r["kind"] not in bad_kinds for r in _ledger_records(ledger)), \
        "no failure records should be written on budget-pause"


def test_resume_after_cap_raise_runs_to_completion(tmp_path, env):
    """SIMULATION E10 — cap raised well above spend: run completes normally.

    Spend 200 tokens pre-seeded, cap set to 100000. The budget guard is a
    no-op; the empty-plans roadmap means no waves are scheduled, so the graph
    reaches status=done with zero failure records.
    """
    engine = _make_engine(tmp_path, "loom2.db")
    _seed_run(engine, "r2")

    with Session(engine) as session:
        record_quota(session, user_id="u1", run_id="r2",
                     input_tokens=100, output_tokens=100, now=lambda: 1.0)

    env.setenv("RUN_BUDGET_TOKENS", "100000")
    reset_config()

    empty_roadmap = RoadmapContract(need="build", plans=[]).model_dump_json()

    def run_agent(workspace, prompt, *, model, **kwargs) -> AgentResult:
        text = empty_roadmap if model == config().vp_model else "done"
        return AgentResult(text=text, usage=TokenUsage(input_tokens=1, output_tokens=1))

    ledger = EventLedger(tmp_path / "events2.jsonl", now=lambda: 1.0)
    deps = _make_deps(tmp_path, engine, run_agent, ledger=ledger)

    result = main(["--run", "r2"], deps=deps)
    assert result == 0

    row = _run_row(engine, "r2")
    assert row.status == RunStatus.done

    bad_kinds = {"work_failure", "run_failure"}
    assert all(r["kind"] not in bad_kinds for r in _ledger_records(ledger)), \
        "no failure records on a successful run"
