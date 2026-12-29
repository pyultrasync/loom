"""Hermetic paused-env-run-with-refs-report tests (SIMULATION E13/E14): the DARK
RECONCILER_PAUSED_REFS_REPORT switch widens the once-only resume_shape_uninterpretable
report to a resource_paused run with NO resume_after, NO typed pending_gate kind and
board issue refs (the ship-stage environment pause) — report-only, never a resume.
"""

import json
from pathlib import Path

import pytest
from sqlmodel import Session

from loom.config import config, reset_config
from loom.core import events, reconciler
from loom.core.events import MERGE_POLICY_HOLD_KIND
from loom.plane.mapping import GATE_STATES, SEEDED_STATES
from loom.plane.schemas import IssueCreate, ProjectCreate, StateCreate
from loom.runner import Runner
from loom.storage import Run, RunStatus, init_db, make_engine
from tests.conftest import FakeClock
from tests.fakes.plane import FakePlane

pytestmark = pytest.mark.unit

_PAUSE_REASON = "environment failure at ship: github api 422: A pull request already exists"


# ── local fakes + harness (tests/test_reconciler.py shapes — no conftest edits) ─


class FakeProc:
    def __init__(self, pid=1, returncode=None):
        self.pid = pid
        self._returncode = returncode

    def poll(self):
        return self._returncode


class FakeSpawn:
    def __init__(self, proc=None):
        self._proc = proc or FakeProc()
        self.calls = []

    def __call__(self, argv):
        self.calls.append(argv)
        return self._proc


@pytest.fixture
def checkpoint_dir(tmp_path: Path, monkeypatch) -> Path:
    """Point graph_checkpoint_path into the tmpdir so the events ledger stays hermetic."""
    state = tmp_path / "state"
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(state / "checkpoints.sqlite"))
    reset_config()
    yield state
    reset_config()


def _make_engine(tmp_path: Path, name: str = "loom.db"):
    engine = make_engine(f"sqlite:///{tmp_path / name}")
    init_db(engine)
    return engine


def _make_runner(spawn: FakeSpawn, clock: FakeClock):
    calls: list = []
    return Runner(
        per_user_max_parallel=4,
        max_parallel_agents=8,
        spawn=spawn,
        killpg=lambda pgid, sig: calls.append((pgid, sig)),
        sleep=clock.sleep,
        monotonic=clock.monotonic,
    )


def _make_plane():
    """FakePlane project with the full gate-state set; returns name→id map."""
    plane = FakePlane()
    project = plane.create_project(ProjectCreate(name="proj", identifier="LOOM"))
    for name, group in GATE_STATES:
        if name not in SEEDED_STATES:
            plane.create_state(project.id, StateCreate(name=name, group=group, color="#888888"))
    ids = {s.name: s.id for s in plane.list_states(project.id).results}
    return plane, project, ids


def _get_run(engine, run_id: str) -> Run:
    with Session(engine) as session:
        return session.get(Run, run_id)


def _events(state_dir: Path) -> list[dict]:
    path = state_dir / "events.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _loud(state_dir: Path, run_id: str) -> list[dict]:
    return [r for r in _events(state_dir)
            if r.get("kind") == events.event_resume_shape_uninterpretable
            and r.get("run_id") == run_id]


@pytest.fixture
def _ship_env_run(tmp_path: Path, checkpoint_dir: Path):
    """The ship-stage environment pause shape: issue Blocked, Run resource_paused with
    pending_gate=None (graph_main persists `pending_gate=(resume_gate or None)`)."""

    def build(pending_gate=None):
        engine = _make_engine(tmp_path)
        clock = FakeClock()
        clock.t = 1000.0
        plane, project, ids = _make_plane()
        issue = plane.create_issue(project.id, IssueCreate(name="work", state=ids["Blocked"]))
        pause_state = {issue.id: {"return_state": "Approved", "reason": _PAUSE_REASON,
                                  "ts": 1.0}}
        with Session(engine) as session:
            session.add(Run(run_id="s1", user_id="u", status=RunStatus.resource_paused,
                            pending_gate=pending_gate, pause_state=pause_state,
                            attempts=0, updated_ts=0.0))
            session.commit()
        spawn = FakeSpawn()
        runner = _make_runner(spawn, clock)

        def tick():
            reconciler.tick(engine, runner, plane, now=clock.monotonic,
                            wall_now=lambda: 1000.0,
                            refs_for=lambda _rid: [(project.id, issue.id)])

        return {"engine": engine, "plane": plane, "project": project, "issue": issue,
                "ids": ids, "spawn": spawn, "tick": tick, "pause_state": pause_state,
                "state_dir": checkpoint_dir}

    return build


def _switch_on(monkeypatch) -> None:
    monkeypatch.setenv("RECONCILER_PAUSED_REFS_REPORT", "true")
    reset_config()


def _switch_off(monkeypatch) -> None:
    monkeypatch.setenv("RECONCILER_PAUSED_REFS_REPORT", "false")
    reset_config()


# ── tests ─────────────────────────────────────────────────────────────────────


def test_default_on(monkeypatch) -> None:
    """SIMULATION E13/E14: the switch is default-on — unset or blank is on, only an
    explicit off word (false/0/no/off) turns it off."""
    monkeypatch.delenv("RECONCILER_PAUSED_REFS_REPORT", raising=False)
    reset_config()
    assert config().reconciler_paused_refs_report is True
    for raw in ("", " "):
        monkeypatch.setenv("RECONCILER_PAUSED_REFS_REPORT", raw)
        reset_config()
        assert config().reconciler_paused_refs_report is True
    for raw in ("false", "0", "no", "off", " False "):
        monkeypatch.setenv("RECONCILER_PAUSED_REFS_REPORT", raw)
        reset_config()
        assert config().reconciler_paused_refs_report is False
    reset_config()


@pytest.mark.usefixtures("plane_board")
def test_unset_reports_once(_ship_env_run, monkeypatch) -> None:
    """SIMULATION E13/E14: with the switch unset (default-on) the referenced env pause
    is reported exactly once; nothing is resumed or transitioned."""
    monkeypatch.delenv("RECONCILER_PAUSED_REFS_REPORT", raising=False)
    reset_config()
    h = _ship_env_run()
    h["tick"]()
    loud = _loud(h["state_dir"], "s1")
    assert len(loud) == 1
    assert loud[0]["detail"]["reason"] == reconciler._PAUSED_REFS_REASON
    assert _get_run(h["engine"], "s1").status == RunStatus.resource_paused
    assert h["spawn"].calls == []


@pytest.mark.usefixtures("plane_board")
def test_switch_on_reports_once_with_options(_ship_env_run, monkeypatch) -> None:
    """SIMULATION E13/E14: switch on — the referenced env pause is named ONCE with its
    issue refs and the operator's resume options; nothing is resumed or transitioned."""
    _switch_on(monkeypatch)
    h = _ship_env_run()
    h["tick"]()

    loud = _loud(h["state_dir"], "s1")
    assert len(loud) == 1
    detail = loud[0]["detail"]
    assert detail["reason"] == reconciler._PAUSED_REFS_REASON
    assert detail["resume_options"] == list(reconciler._PAUSED_REFS_RESUME_OPTIONS)
    assert detail["issue_refs"] == [{"project_id": h["project"].id,
                                     "issue_id": h["issue"].id}]
    assert "pending_gate_keys" in detail
    assert "pause_state_keys" in detail
    run = _get_run(h["engine"], "s1")
    assert run.status == RunStatus.resource_paused
    assert run.pending_gate["resume_shape_uninterpretable_flagged"] is True
    assert h["spawn"].calls == []


@pytest.mark.usefixtures("plane_board")
def test_switch_on_no_repeat(_ship_env_run, monkeypatch) -> None:
    """SIMULATION E13/E14: the flag dedupes — further ticks never re-report."""
    _switch_on(monkeypatch)
    h = _ship_env_run()
    h["tick"]()
    h["tick"]()
    h["tick"]()
    assert len(_loud(h["state_dir"], "s1")) == 1


@pytest.mark.usefixtures("plane_board")
def test_switch_on_with_resume_after_untouched(_ship_env_run, monkeypatch) -> None:
    """SIMULATION E13/E14: a pause WITH resume_after is the B48 path — never reported."""
    _switch_on(monkeypatch)
    h = _ship_env_run(pending_gate={"resume_after": 10**12})
    h["tick"]()

    assert _events(h["state_dir"]) == []
    run = _get_run(h["engine"], "s1")
    assert run.pending_gate == {"resume_after": 10**12}
    assert run.status == RunStatus.resource_paused
    assert run.pause_state == h["pause_state"]
    assert h["plane"].get_issue(h["project"].id, h["issue"].id).state == h["ids"]["Blocked"]
    assert h["spawn"].calls == []


@pytest.mark.usefixtures("plane_board")
def test_switch_on_typed_hold_kind_not_reported(_ship_env_run, monkeypatch) -> None:
    """SIMULATION E13/E14: a typed hold (merge-policy kind) keeps its own voice."""
    _switch_on(monkeypatch)
    h = _ship_env_run(pending_gate={"kind": MERGE_POLICY_HOLD_KIND})
    h["tick"]()

    assert _loud(h["state_dir"], "s1") == []
    assert _get_run(h["engine"], "s1").pending_gate == {"kind": MERGE_POLICY_HOLD_KIND}


@pytest.mark.usefixtures("plane_board")
def test_switch_off_inert(_ship_env_run, monkeypatch) -> None:
    """SIMULATION E13/E14: switch off — the referenced run stays exactly as at HEAD."""
    _switch_off(monkeypatch)
    h = _ship_env_run()
    h["tick"]()
    h["tick"]()
    h["tick"]()

    assert _events(h["state_dir"]) == []
    run = _get_run(h["engine"], "s1")
    assert run.pending_gate is None
    assert run.status == RunStatus.resource_paused
