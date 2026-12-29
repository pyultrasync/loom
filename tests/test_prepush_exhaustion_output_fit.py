"""prepush-exhaustion-output-bound (DARK, PREPUSH_EXHAUSTION_OUTPUT_FIT): on pre-push repair
exhaustion the prepush_gate_exhausted ledger detail, the work-failure record and the Blocked
board comment carry the gate output fitted to REPAIR_OUTPUT_FIT_LIMIT; the gate's returned
output is unchanged; one typed prepush_exhaustion_output_fitted event per cut sink. Off ==
byte-identical sinks.

SIMULATION coverage: prepush-exhaustion-output-bound. Hermetic: a real sqlite engine, THE
shared run_lint/run_agent fakes, a real EventLedger in tmp_path, injected clocks, no network.
"""

from __future__ import annotations

from html import unescape
from pathlib import Path

import pytest
from sqlmodel import Session

import loom.core.graph as G
from loom.config import config, reset_config
from loom.core.contracts import PlanContract
from loom.core.events import EventLedger, event_prepush_exhaustion_output_fitted
from loom.core.graph import GraphDeps, _prepush_gate, _wave_ship
from loom.core.output_fit import FIT_MARKER_PREFIX, fit_gate_output
from loom.storage import Run, RunStatus, init_db, make_engine
from loom.workspace.isolation import Workspace
from tests.fakes.prepush_gate import FakeRunLint, RecordingAgent

pytestmark = pytest.mark.unit

LIMIT = 4000
FAILED_LINES = [f"FAILED tests/test_m.py::test_n{i} - AssertionError\n" for i in range(20)]
SUMMARY = "=== 20 failed, 5 passed in 1.23s ===\n"
PYTEST_BIG = ("".join("E   " + "x" * 80 + "\n" for _ in range(600))
              + "=== short test summary info ===\n" + "".join(FAILED_LINES) + SUMMARY)
SMALL = "FAILED tests/test_m.py::test_a - boom\n"
COMMENT_HEAD = "<p><b>work failure at prepush gate</b></p><p>"
COMMENT_TAIL = "</p>"


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "ckpt.sqlite"))
    monkeypatch.delenv("PREPUSH_EXHAUSTION_OUTPUT_FIT", raising=False)
    monkeypatch.delenv("REPAIR_OUTPUT_FIT", raising=False)
    monkeypatch.delenv("REPAIR_OUTPUT_FIT_LIMIT", raising=False)
    monkeypatch.delenv("SHIP_PREPUSH_BATTERY_COMMANDS", raising=False)
    monkeypatch.setenv("REPAIR_OUTPUT_FIT_LIMIT", str(LIMIT))
    reset_config()
    yield monkeypatch
    reset_config()


def _switch(env, on: bool) -> None:
    env.setenv("PREPUSH_EXHAUSTION_OUTPUT_FIT", "true" if on else "false")
    reset_config()


def _seed_run(engine):
    with Session(engine) as session:
        session.add(Run(run_id="r1", user_id="u1", need="build",
                        repo_url="/local", status=RunStatus.running))
        session.commit()


def _ship_state(wt_path: str) -> dict:
    return {
        "waves": [["p1"]], "wave_index": 0, "failed_plans": [], "shipped": [],
        "plane_refs": {"p1": {"project_id": "P", "issue_id": "I"}},
        "plan_contracts": {"p1": PlanContract(
            slug="p1", title="t", objective="o", allowed_files=["a.py"]).model_dump()},
        "worktree_paths": {"p1": {"path": wt_path, "branch": "impl/p1",
                                  "mode": "worktree", "lease_id": "L1"}},
        "base_shas": {"p1": "base"}, "commit_shas": {"p1": "head"},
        "run_id": "r1", "user_id": "u1", "repo_url": "/local",
    }


def _ship(tmp_path, monkeypatch, out: str):
    """Run _wave_ship with a gate that stays red with ``out`` until exhaustion."""
    wt_path = str(tmp_path / "wt")
    Path(wt_path).mkdir(parents=True)
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    _seed_run(engine)
    push_calls, transitions, comments = [], [], []
    monkeypatch.setattr(G, "_issue_state_name", lambda deps, pid, iid: "Approved")
    monkeypatch.setattr(G, "_pl_transition",
                        lambda deps, pid, iid, frm, to: transitions.append((iid, frm, to)))
    monkeypatch.setattr(G, "_diff_changed_files", lambda path, base, head: [])
    monkeypatch.setattr(G, "_discover_full_gate_cmds", lambda ws: [["pytest"]])

    class _Plane:
        def create_comment(self, pid, iid, html):
            comments.append((iid, html))

    deps = GraphDeps(
        plane=_Plane(), engine=engine, run_agent=RecordingAgent(),
        run_lint=FakeRunLint(lambda c, w, k: (1, out)),
        push=lambda lease, url, token, **kw: push_calls.append(url),
        run_gate2=lambda workspace, contract: (0, ""),
        ship_token=lambda u: "", integrate_local=lambda *a: None,
        commit_workspace=lambda path, message: True, head_sha=lambda path: "s",
        sleep=lambda s: None, monotonic=lambda: 0.0, now=lambda: 0.0,
        ledger=EventLedger(tmp_path / "run-events.jsonl", now=lambda: 0.0),
    )
    result = _wave_ship(deps, _ship_state(wt_path))
    assert push_calls == []
    assert result["failed_plans"] == ["p1"]
    assert ("I", "Approved", "Blocked") in transitions
    return deps, comments


def _sinks(deps, comments) -> tuple[str, str, str]:
    events = deps.ledger.read()
    ledger = next(e["detail"]["output"] for e in events if e["kind"] == "prepush_gate_exhausted")
    work = next(e["detail"]["error"] for e in events if e["kind"] == "work_failure")
    html = next(h for _, h in comments if h.startswith(COMMENT_HEAD))
    assert html.endswith(COMMENT_TAIL)
    board = unescape(html[len(COMMENT_HEAD):-len(COMMENT_TAIL)])
    return ledger, work, board


def _fitted_events(deps) -> list[dict]:
    return [e for e in deps.ledger.read() if e["kind"] == event_prepush_exhaustion_output_fitted]


def test_config_default_on(env):
    """prepush-exhaustion-output-bound: unset/blank reads on, explicit off spellings read
    off."""
    assert config().prepush_exhaustion_output_fit is True
    for blank in ("", "  "):
        env.setenv("PREPUSH_EXHAUSTION_OUTPUT_FIT", blank)
        reset_config()
        assert config().prepush_exhaustion_output_fit is True
    for off in ("false", "0", "no", "off", "OFF"):
        env.setenv("PREPUSH_EXHAUSTION_OUTPUT_FIT", off)
        reset_config()
        assert config().prepush_exhaustion_output_fit is False


def test_unset_oversized_bounds_all_three_sinks(tmp_path, env):
    """prepush-exhaustion-output-bound: default-on, so with the switch unset every sink is
    fitted."""
    deps, comments = _ship(tmp_path, env, PYTEST_BIG)
    expected = fit_gate_output(PYTEST_BIG, LIMIT)
    assert all(s == expected for s in _sinks(deps, comments))
    assert len(_fitted_events(deps)) == 3


def test_on_oversized_bounds_all_three_sinks(tmp_path, env):
    """prepush-exhaustion-output-bound: switch on + oversized output → every sink is
    fit_gate_output(PYTEST_BIG, LIMIT) (marker, all FAILED lines, <= LIMIT) and one typed
    fitted event per sink."""
    _switch(env, True)
    deps, comments = _ship(tmp_path, env, PYTEST_BIG)
    expected = fit_gate_output(PYTEST_BIG, LIMIT)
    for sink in _sinks(deps, comments):
        assert len(sink) <= LIMIT
        assert sink.startswith(FIT_MARKER_PREFIX)
        assert all(line in sink for line in FAILED_LINES)
        assert sink == expected
    fitted = _fitted_events(deps)
    assert len(fitted) == 3
    assert {e["detail"]["sink"] for e in fitted} == {"ledger", "work_failure", "board_comment"}


def test_on_small_output_byte_identical(tmp_path, env):
    """prepush-exhaustion-output-bound: switch on + output under the limit → sinks
    byte-identical, no fitted event."""
    _switch(env, True)
    deps, comments = _ship(tmp_path, env, SMALL)
    assert all(sink == SMALL for sink in _sinks(deps, comments))
    assert _fitted_events(deps) == []


def test_off_oversized_unbounded_inertness_lock(tmp_path, env):
    """prepush-exhaustion-output-bound: switch explicitly off → oversized output reaches
    every sink unchanged, no fitted event (inertness regression lock)."""
    _switch(env, False)
    deps, comments = _ship(tmp_path, env, PYTEST_BIG)
    assert all(sink == PYTEST_BIG for sink in _sinks(deps, comments))
    assert _fitted_events(deps) == []


@pytest.mark.parametrize("on", [True, False])
def test_gate_returned_output_unchanged(tmp_path, env, on):
    """prepush-exhaustion-output-bound: _prepush_gate's returned output is the raw gate
    output whether the switch is on or off."""
    _switch(env, on)
    env.setattr(G, "_discover_full_gate_cmds", lambda ws: [["pytest"]])
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    deps = GraphDeps(
        plane=None, engine=engine, run_agent=RecordingAgent(),
        run_lint=FakeRunLint(lambda c, w, k: (1, PYTEST_BIG)),
        run_gate2=lambda workspace, contract: (0, ""),
        head_sha=lambda path: "sha", commit_workspace=lambda path, message: True,
        sleep=lambda s: None, monotonic=lambda: 0.0, now=lambda: 0.0,
        ledger=EventLedger(tmp_path / "run-events.jsonl", now=lambda: 0.0),
    )
    wt = tmp_path / "wt"
    wt.mkdir()
    ws = Workspace(path=wt, branch="impl/x", mode="worktree", lease_id="L1")
    plan = PlanContract(slug="p1", title="t", objective="o", allowed_files=["a.py"])
    passed, sha, output, _logs = _prepush_gate(
        deps, {"user_id": "u1", "run_id": "r1"}, ws, plan, "p1",
        {"project_id": "P", "issue_id": "I"})
    assert passed is False and sha is None
    assert output == PYTEST_BIG
