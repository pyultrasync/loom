"""owner-resume-blocked-run-cli: `python -m loom.plan resume-blocked` resumes a run paused
on a Blocked issue through loom.owner_resume → graph._resume_issue (SIMULATION E8, §5.2).

Hermetic: the real E8 push-denied pause path from tests/test_graph_gates.py (THE FakePlane
via _make_deps, tmp-path engine + checkpoint), the CLI driven in-process with injected
board/engine/ledger — no network, no real clock, no sleeps.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from loom import owner_resume as orz
from loom.config import reset_config
from loom.core.events import EventLedger, event_run_owner_resume_refused, event_run_owner_resumed
from loom.core.graph_main import main as graph_main
from loom.plan.__main__ import main as plan_main
from loom.plane.schemas import IssueUpdate
from tests.test_graph_gates import (
    FakeAgent,
    FlakyPush,
    _auto,
    _issue_state,
    _make_deps,
    _pid,
    _plan,
    _roadmap_json,
    _run_row,
    _seed_run,
    _transition_names,
)

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _pin_unchanged_workspace_decision_off(monkeypatch):
    """Pin UNCHANGED_WORKSPACE_DECISION off (it defaults on): these tests drive fake
    implementers that leave the workspace unchanged and assert the switch-off path."""
    from loom.config import reset_config
    monkeypatch.setenv("UNCHANGED_WORKSPACE_DECISION", "false")
    reset_config()


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "ckpt.sqlite"))
    monkeypatch.delenv("SHIP_APPROVAL", raising=False)
    monkeypatch.delenv("CI_POLL_DEADLINE_SEC", raising=False)
    monkeypatch.setenv("OWNER_RESUME_BLOCKED", "false")
    reset_config()
    yield monkeypatch
    reset_config()


def _switch_on(env) -> None:
    env.setenv("OWNER_RESUME_BLOCKED", "true")
    reset_config()


def _paused(tmp_path: Path, env):
    """The E8 walkthrough up to the pause: push denied → issue Blocked, return_state Approved."""
    _auto(env)
    push = FlakyPush()
    deps, plane, _, engine = _make_deps(
        tmp_path, FakeAgent([_roadmap_json(_plan("p1", ["a.py"]))]), push=push)
    _seed_run(engine)
    assert graph_main(["--run", "r1"], deps=deps) == 0
    run = _run_row(engine)
    (issue_id,) = run.pause_state.keys()
    assert run.pause_state[issue_id]["return_state"] == "Approved"
    assert _issue_state(plane, _pid(plane), issue_id) == "Blocked"
    return deps, plane, engine, issue_id


def _ledger(tmp_path: Path) -> EventLedger:
    return EventLedger(tmp_path / "state" / "events.jsonl")


def _cli(plane, engine, ledger, issue_id: str, actor: str = "u1") -> int:
    return plan_main(
        ["resume-blocked", "--run", "r1", "--issue", issue_id, "--actor", actor],
        plane_client=plane, engine=engine, ledger=ledger)


def _records(ledger: EventLedger, kind: str) -> list[dict]:
    return [r for r in ledger.read() if r["kind"] == kind]


@pytest.mark.usefixtures("plane_board")
@pytest.mark.slow
def test_cli_owner_resume_restores_return_state_and_clears_entry(tmp_path, env):
    """E8 §5.2: the owner's CLI resume moves Blocked → recorded return_state (Approved)
    through _resume_issue, deletes the pause entry, records one run_owner_resumed; the
    graph's own --resume then ships the issue."""
    deps, plane, engine, issue_id = _paused(tmp_path, env)
    _switch_on(env)
    ledger = _ledger(tmp_path)

    assert _cli(plane, engine, ledger, issue_id) == 0

    pid = _pid(plane)
    assert _issue_state(plane, pid, issue_id) == "Approved"
    assert _run_row(engine).pause_state == {}
    assert ("Blocked", "Approved") in _transition_names(plane)
    (rec,) = _records(ledger, event_run_owner_resumed)
    assert rec["run_id"] == "r1"
    assert rec["detail"]["issue_id"] == issue_id
    assert rec["detail"]["actor"] == "u1"
    assert rec["detail"]["source"] == orz.SOURCE_CLI
    assert rec["detail"]["return_state"] == "Approved"
    assert _records(ledger, event_run_owner_resume_refused) == []

    assert graph_main(["--resume", "r1"], deps=deps) == 0
    assert _issue_state(plane, pid, issue_id) == "Shipped"


@pytest.mark.slow
def test_cli_non_owner_refused(tmp_path, env):
    """E8 §5.2: a non-owner actor is refused (typed not_run_owner); the issue stays
    Blocked and the pause entry is untouched."""
    _, plane, engine, issue_id = _paused(tmp_path, env)
    _switch_on(env)
    ledger = _ledger(tmp_path)

    assert _cli(plane, engine, ledger, issue_id, actor="u2") == 1

    assert _issue_state(plane, _pid(plane), issue_id) == "Blocked"
    assert _run_row(engine).pause_state[issue_id]["return_state"] == "Approved"
    refused = _records(ledger, event_run_owner_resume_refused)
    assert [r["detail"]["reason"] for r in refused] == [orz.REFUSE_NOT_OWNER]
    assert refused[0]["detail"]["actor"] == "u2"
    assert refused[0]["detail"]["source"] == "cli"
    assert _records(ledger, event_run_owner_resumed) == []


@pytest.mark.slow
def test_cli_switch_off_regression_lock(tmp_path, env):
    """E8 §5.2 regression lock: OWNER_RESUME_BLOCKED set false → exit 1 with no board,
    engine or ledger change (byte-identical)."""
    deps, plane, engine, issue_id = _paused(tmp_path, env)
    ledger = _ledger(tmp_path)
    ledger_path = tmp_path / "state" / "events.jsonl"

    def _snapshot():
        return (
            _issue_state(plane, _pid(plane), issue_id),
            dict(_run_row(engine).pause_state),
            len(plane.events),
            ledger_path.read_text(encoding="utf-8") if ledger_path.exists() else None,
            deps.ledger.read(),
        )

    before = _snapshot()
    assert _cli(plane, engine, ledger, issue_id) == 1
    assert _snapshot() == before
    for kind in (event_run_owner_resumed, event_run_owner_resume_refused):
        assert _records(ledger, kind) == []
        assert [r for r in deps.ledger.read() if r["kind"] == kind] == []


def test_issue_moved_out_of_blocked_by_hand_refused(tmp_path, env):
    """E8 §5.2: an issue hand-moved out of Blocked is refused (typed issue_not_blocked
    with the observed state); the pause entry is left in place."""
    _, plane, engine, issue_id = _paused(tmp_path, env)
    _switch_on(env)
    ledger = _ledger(tmp_path)
    pid = _pid(plane)
    approved = {s.name: s.id for s in plane.list_states(pid).results}["Approved"]
    plane.update_issue(pid, issue_id, IssueUpdate(state=approved))

    assert _cli(plane, engine, ledger, issue_id) == 1

    (rec,) = _records(ledger, event_run_owner_resume_refused)
    assert rec["detail"]["reason"] == orz.REFUSE_NOT_BLOCKED
    assert rec["detail"]["observed_state"] == "Approved"
    assert issue_id in _run_row(engine).pause_state


@pytest.mark.slow
def test_issue_not_paused_refused(tmp_path, env):
    """E8 §5.2: an issue the run is not paused on is refused (typed not_paused_on_issue);
    the real paused issue stays Blocked."""
    _, plane, engine, issue_id = _paused(tmp_path, env)
    _switch_on(env)
    ledger = _ledger(tmp_path)

    assert _cli(plane, engine, ledger, "nope") == 1

    (rec,) = _records(ledger, event_run_owner_resume_refused)
    assert rec["detail"]["reason"] == orz.REFUSE_NOT_PAUSED
    assert _issue_state(plane, _pid(plane), issue_id) == "Blocked"
