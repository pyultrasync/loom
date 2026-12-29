"""plan-drop-reason-events: every graph plan drop into
failed_plans emits ONE typed plan_dropped {reason, drop_kind}, the dropping node returns
plan_drop_reasons, and the gate-failed FailureRecord.error_tail lists each failed plan with
its reason.

SIMULATION observability lens (B48). Hermetic: real tmpdirs, THE fakes for Plane/agent,
injected clocks and sleeps, no network, no real CLI."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from loom.config import reset_config
from loom.core import graph as G
from loom.core.contracts import PlanContract
from loom.core.events import EventLedger, event_plan_dropped
from loom.core.graph import GraphDeps, LintRepairExhausted, _wave_execute
from loom.core.graph_main import main
from loom.core.transports import AgentResult, TokenUsage
from loom.plane.mapping import gate_state_creates
from loom.plane.schemas import IssueCreate, ProjectCreate
from loom.storage import init_db, make_engine
from loom.workspace.isolation import Workspace
from tests.fakes.plane import FakePlane
from tests.test_graph_gates import FakeAgent, _make_deps, _seed_run

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _pin_unchanged_workspace_decision_off(monkeypatch):
    """Pin UNCHANGED_WORKSPACE_DECISION off (it defaults on): these tests drive fake
    implementers that leave the workspace unchanged and assert the switch-off path."""
    from loom.config import reset_config
    monkeypatch.setenv("UNCHANGED_WORKSPACE_DECISION", "false")
    reset_config()


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "ckpt.sqlite"))
    monkeypatch.delenv("FROZEN_FILES_GUARD", raising=False)
    monkeypatch.setenv("TERMINAL_STATUS_FROM_OUTCOME", "false")
    monkeypatch.setattr(G, "provision_locked_env", lambda *_a, **_k: None)  # exact ledger bytes
    reset_config()
    yield monkeypatch
    reset_config()


def _switch(env, knob: str, on: bool) -> None:
    env.setenv(knob, "true" if on else "false")
    reset_config()


def _drop_rows(ledger: EventLedger) -> list[dict]:
    return [r for r in ledger.read() if r["kind"] == event_plan_dropped]


class _RecordingAgent:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def __call__(self, workspace, prompt, *, model, **kwargs) -> AgentResult:
        self.calls.append(prompt)
        return AgentResult(text="done", usage=TokenUsage(input_tokens=1, output_tokens=1))


def _plane_issue() -> tuple[FakePlane, str, str]:
    plane = FakePlane()
    pid = plane.create_project(ProjectCreate(name="drops", identifier="DRP")).id
    for sc in gate_state_creates():
        plane.create_state(pid, sc)
    impl = next(s.id for s in plane.list_states(pid).results if s.name == "Implementing")
    iid = plane.create_issue(pid, IssueCreate(name="p1", state=impl)).id
    return plane, pid, iid


def _state(pid: str, iid: str, *, allowed: list[str], brief: dict | None = None) -> dict:
    state = {
        "user_id": "u1", "run_id": "r1", "repo_url": "/local",
        "waves": [["p1"]], "wave_index": 0, "failed_plans": [],
        "plane_refs": {"p1": {"project_id": pid, "issue_id": iid}},
        "plan_contracts": {"p1": PlanContract(
            slug="p1", title="t", objective="o", allowed_files=allowed).model_dump()},
        "log": [],
    }
    if brief is not None:
        state["brief"] = brief
    return state


def _deps(root: Path, ledger: EventLedger, plane, provision) -> GraphDeps:
    engine = make_engine(f"sqlite:///{root / 'loom.db'}")
    init_db(engine)
    return GraphDeps(
        plane=plane, engine=engine, run_agent=_RecordingAgent(), ledger=ledger,
        provision=provision, run_lint=lambda cmd, cwd: (0, ""),
        import_smoke=lambda ws_path, base_sha: None, head_sha=lambda path: "sha",
        commit_workspace=lambda path, message: True,
        sleep=lambda s: None, monotonic=lambda: 0.0, now=lambda: 0.0)


def _run_lint_exhaustion(root: Path, monkeypatch) -> tuple[dict, EventLedger]:
    """_wave_execute with the lint gate raising LintRepairExhausted for p1."""
    root.mkdir(parents=True, exist_ok=True)
    wt = root / "wt"
    wt.mkdir(exist_ok=True)

    def _raise(*a, **k):
        raise LintRepairExhausted("p1", "E1 bad")

    monkeypatch.setattr(G, "_lint_gate", _raise)
    monkeypatch.setattr(G, "_pl_transition", lambda *a, **k: None)
    ledger = EventLedger(root / "events.jsonl", now=lambda: 0.0)
    plane = SimpleNamespace(create_comment=lambda pid, iid, html: None)
    deps = _deps(root, ledger, plane, lambda **kw: Workspace(
        path=wt, branch="impl/p1", mode="worktree", lease_id="L1"))
    out = _wave_execute(deps, _state("P", "I", allowed=["a.py"]))
    return out, ledger


def _refuse_provision(**kw):
    raise AssertionError("provision must not be reached for a refused plan")


def _run_frozen_refusal(root: Path) -> tuple[dict, EventLedger]:
    """_wave_execute with a plan scope naming a frozen file (FROZEN_FILES_GUARD on)."""
    root.mkdir(parents=True, exist_ok=True)
    plane, pid, iid = _plane_issue()
    ledger = EventLedger(root / "events.jsonl", now=lambda: 0.0)
    deps = _deps(root, ledger, plane, _refuse_provision)
    out = _wave_execute(deps, _state(
        pid, iid, allowed=["loom/x.py"],
        brief={"program": "prog", "use_cases": [], "frozen_files": ["loom/x.py"]}))
    return out, ledger


def test_lint_repair_exhaustion_one_event(tmp_path, env):
    """SIMULATION observability lens (B48): a lint-exhaustion drop emits exactly ONE typed
    plan_dropped carrying its reason token and drop kind, and the node returns the reason."""
    out, ledger = _run_lint_exhaustion(tmp_path / "run", env)
    rows = _drop_rows(ledger)
    assert len(rows) == 1
    assert rows[0]["plan_slug"] == "p1"
    assert rows[0]["detail"] == {"reason": "lint_repair_exhausted",
                                 "drop_kind": "repair_exhausted"}
    assert out["plan_drop_reasons"] == {"p1": "lint_repair_exhausted"}
    assert "p1" in out["failed_plans"]


def test_frozen_check_refusal_one_event(tmp_path, env):
    """SIMULATION observability lens (B48): a frozen-file plan refusal emits exactly ONE
    typed plan_dropped with the check_refused drop kind."""
    _switch(env, "FROZEN_FILES_GUARD", True)
    out, ledger = _run_frozen_refusal(tmp_path / "run")
    rows = _drop_rows(ledger)
    assert len(rows) == 1
    assert rows[0]["plan_slug"] == "p1"
    assert rows[0]["detail"] == {"reason": "frozen_file_in_plan_scope",
                                 "drop_kind": "check_refused"}
    assert out["plan_drop_reasons"] == {"p1": "frozen_file_in_plan_scope"}
    assert "p1" in out["failed_plans"]


def _gate_failed_main(root: Path, monkeypatch, result: dict) -> tuple[int, EventLedger]:
    """main() over a fake graph whose result is gate-failed; ledger has a fixed clock."""
    root.mkdir(parents=True, exist_ok=True)
    fake_graph = MagicMock()
    fake_graph.invoke.return_value = result
    fake_graph.get_state.side_effect = Exception("no checkpoint")
    monkeypatch.setattr("loom.core.graph_main.build_graph", lambda deps: fake_graph)
    deps, _, _, engine = _make_deps(root, FakeAgent([]))
    deps.ledger = EventLedger(root / "fixed-events.jsonl", now=lambda: 0.0)
    _seed_run(engine)
    rc = main(["--run", "r1"], deps=deps)
    return rc, deps.ledger


def _gate_failed_result(*, with_reasons: bool) -> dict:
    result = {"roadmap": {"plans": [{"slug": "p1", "allowed_files": ["a.py"]},
                                    {"slug": "p2", "allowed_files": ["b.py"]}]},
              "shipped": [], "failed_plans": ["p1", "p2"], "parked": {}}
    if with_reasons:
        result["plan_drop_reasons"] = {"p1": "lint_repair_exhausted", "p2": "gate2_refused"}
    return result


def _run_failures(ledger: EventLedger) -> list[dict]:
    return [r for r in ledger.read() if r["kind"] == "run_failure"]


def test_gate_failed_record_lists_each_plan_reason(tmp_path, env):
    """SIMULATION observability lens (B48): the gate-failed run's
    FailureRecord.error_tail names each failed plan with its typed reason, in
    failed_plans order."""
    rc, ledger = _gate_failed_main(tmp_path / "run", env,
                                   _gate_failed_result(with_reasons=True))
    assert rc == 1
    fails = _run_failures(ledger)
    assert len(fails) == 1
    assert fails[0]["detail"]["error_tail"] == "p1: lint_repair_exhausted; p2: gate2_refused"
