"""Tests for census_absent_deliverables + the NAMED_DELIVERABLE_GUARD knob.

named-deliverable-diff-guard: a WRITE-mode (create/modify) file_census path a plan
declared that never appears in the run's changed-file set is a partial delivery
that gate2 and the wiring gate both pass. Hermetic — pure-function + config
defaults, no network, no git, no Plane client.
"""
import pytest
from sqlmodel import Session

import loom.core.graph as G
from loom.config import config, reset_config
from loom.core.contracts import FileCensusEntry, PlanContract, census_absent_deliverables
from loom.core.events import EventLedger
from loom.storage import Run, RunStatus, init_db, make_engine

pytestmark = pytest.mark.unit


_WRITE_PATHS = [
    "loom/core/contracts.py",
    "loom/core/events.py",
    "loom/config.py",
    "loom/core/graph.py",
    "docs/BACKLOG.md",
    "tests/test_named_deliverable_diff_guard.py",
    "loom/plan/edges.py",
    "loom/ui/feed.py",
]


def _write_census() -> list[FileCensusEntry]:
    modes = ["create", "modify"]
    return [
        FileCensusEntry(path=p, mode=modes[i % 2])
        for i, p in enumerate(_WRITE_PATHS)
    ]


def test_reported_partial_delivery_flags_the_one_absent_deliverable():
    """A 7-of-8 delivery flags exactly the one dropped write path.

    # SIMULATION: named-deliverable-diff-guard
    """
    census = _write_census()
    changed_files = [p for p in _WRITE_PATHS if p != "docs/BACKLOG.md"]
    absent = census_absent_deliverables(census, changed_files)
    assert absent == ["docs/BACKLOG.md"]
    assert absent  # non-empty return is the gate-refusal signal


def test_all_present_passes():
    """Changed-file superset of every declared write path yields no absences.

    # SIMULATION: named-deliverable-diff-guard
    """
    census = _write_census()
    changed_files = _WRITE_PATHS + ["docs/CHANGELOG.md", "README.md"]
    assert census_absent_deliverables(census, changed_files) == []


def test_non_file_path_action_no_false_positive():
    """read-or-exists entries are not deliverables; empty census yields [].

    # SIMULATION: named-deliverable-diff-guard
    """
    census = [
        FileCensusEntry(path="docs/DESIGN.md", mode="read-or-exists"),
        FileCensusEntry(path="loom/core/graph.py", mode="create"),
    ]
    assert census_absent_deliverables(census, ["loom/core/graph.py"]) == []
    assert census_absent_deliverables([], ["anything"]) == []


_OFF_TOKENS = ["0", "false", "no", "off", "FALSE", " Off "]
_ON_TOKENS = ["", "   ", "true", "1", "on", "yes"]


def test_guard_knob_unset_defaults_on(monkeypatch):
    """Unset NAMED_DELIVERABLE_GUARD defaults True (guard ACTIVE).

    # SIMULATION: named-deliverable-diff-guard
    """
    monkeypatch.delenv("NAMED_DELIVERABLE_GUARD", raising=False)
    try:
        reset_config()
        assert config().named_deliverable_guard is True
    finally:
        reset_config()


@pytest.mark.parametrize("token", _ON_TOKENS)
def test_guard_knob_blank_or_on_reads_on(monkeypatch, token):
    """Blank or on-word NAMED_DELIVERABLE_GUARD reads True.

    # SIMULATION: named-deliverable-diff-guard
    """
    monkeypatch.setenv("NAMED_DELIVERABLE_GUARD", token)
    try:
        reset_config()
        assert config().named_deliverable_guard is True
    finally:
        reset_config()


@pytest.mark.parametrize("token", _OFF_TOKENS)
def test_guard_knob_explicit_off_reads_off(monkeypatch, token):
    """An explicit off-word NAMED_DELIVERABLE_GUARD reads False.

    # SIMULATION: named-deliverable-diff-guard
    """
    monkeypatch.setenv("NAMED_DELIVERABLE_GUARD", token)
    try:
        reset_config()
        assert config().named_deliverable_guard is False
    finally:
        reset_config()


def _ship_absent_deliverable(tmp_path, monkeypatch):
    """Drive _wave_ship for one plan whose modify-mode deliverable is absent."""
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    with Session(engine) as s:
        s.add(Run(run_id="r1", user_id="u1", need="build", repo_url="https://x/y",
                  status=RunStatus.running))
        s.commit()
    transitions = []
    monkeypatch.setattr(G, "_issue_state_name", lambda deps, pid, iid: "Approved")
    monkeypatch.setattr(
        G, "_pl_transition",
        lambda deps, pid, iid, frm, to: transitions.append((iid, frm, to)))
    monkeypatch.setattr(G, "_diff_changed_files", lambda path, base, head: ["loom/other.md"])
    plan = PlanContract(
        slug="p1", title="t", objective="o", allowed_files=["loom/other.md"],
        file_census=[FileCensusEntry(path="docs/BACKLOG.md", mode="modify")])

    class _Plane:
        def create_comment(self, pid, iid, html):
            pass

    ledger = EventLedger(tmp_path / "events.jsonl")
    deps = G.GraphDeps(
        plane=_Plane(), engine=engine, run_agent=lambda *a, **k: None,
        push=lambda lease, url, token, **kw: None,
        run_gate2=lambda workspace, contract: (0, "pass"),
        ship_token=lambda u: "", integrate_local=lambda *a: None,
        head_sha=lambda _: "sha", commit_workspace=lambda *a: True,
        ledger=ledger, sleep=lambda _: None, monotonic=lambda: 0.0, now=lambda: 0.0)
    state = {
        "waves": [["p1"]], "wave_index": 0, "failed_plans": [], "shipped": [],
        "plane_refs": {"p1": {"project_id": "P", "issue_id": "I"}},
        "plan_contracts": {"p1": plan.model_dump()},
        "worktree_paths": {"p1": {"path": str(tmp_path / "wt"), "branch": "impl/p1",
                                  "mode": "worktree", "lease_id": "L1"}},
        "base_shas": {"p1": "base"}, "commit_shas": {"p1": "head"},
        "run_id": "r1", "user_id": "u1", "repo_url": "/local",
    }
    result = G._wave_ship(deps, state)
    absent = [r for r in ledger.read() if r["kind"] == G.event_ship_deliverable_absent]
    return result, transitions, absent


def test_guard_active_when_unset_refuses_absent_deliverable(tmp_path, monkeypatch):
    """With the knob unset (default-on), an absent deliverable refuses ship.

    # SIMULATION: named-deliverable-diff-guard
    """
    monkeypatch.delenv("NAMED_DELIVERABLE_GUARD", raising=False)
    try:
        reset_config()
        result, transitions, absent = _ship_absent_deliverable(tmp_path, monkeypatch)
        assert result["failed_plans"] == ["p1"]
        assert result["shipped"] == []
        assert ("I", "Approved", "Blocked") in transitions
        assert [r["detail"]["deliverable"] for r in absent] == ["docs/BACKLOG.md"]
    finally:
        reset_config()


def test_guard_explicit_off_is_inert(tmp_path, monkeypatch):
    """NAMED_DELIVERABLE_GUARD=false: the guard is inert and the plan ships.

    # SIMULATION: named-deliverable-diff-guard
    """
    monkeypatch.setenv("NAMED_DELIVERABLE_GUARD", "false")
    try:
        reset_config()
        result, _transitions, absent = _ship_absent_deliverable(tmp_path, monkeypatch)
        assert result["shipped"] == ["p1"]
        assert result["failed_plans"] == []
        assert absent == []
    finally:
        reset_config()
