"""Program CLI commands share the server's BOARD_BACKEND resolution and board factory.

SIMULATION E14. `python -m loom.plan` run/persist/status/execute/tick resolve the board
through loom.board_backend.resolve_board_backend + build_board when no board is
injected: BOARD_BACKEND=local works end to end with zero Plane calls, and a blank or
`plane` setting still builds the module's PlaneClient.
"""

from __future__ import annotations

import re
from pathlib import Path

import httpx
import pytest
from sqlmodel import Session, select

import loom.plan.__main__ as M
from loom.config import reset_config
from loom.core.events import (
    EventLedger,
    event_board_backend_refused,
    event_board_backend_resolved,
)
from loom.local_board import LocalBoard, LocalBoardIssue, LocalBoardProject
from loom.plan.contracts import IssueSpec, ProgramBrief, ProgramPlan
from loom.plan.edges import upsert_program_node
from loom.plan.persist import approved_plan_path, write_approved_plan
from loom.plane.client import PlaneClient
from loom.storage import init_db, make_engine

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _pin_require_brief_checkout_off(monkeypatch):
    """REQUIRE_BRIEF_CHECKOUT defaults on (2026-11-16 rule); these briefs carry no target
    checkout, so the switch is pinned off per test to keep the checkout-less path."""
    from loom.config import reset_config
    monkeypatch.setenv("REQUIRE_BRIEF_CHECKOUT", "false")
    reset_config()


class PlaneTripwire(BaseException):
    """BaseException so no `except Exception` on the CLI path can swallow it."""


@pytest.fixture
def plane_tripwire(monkeypatch):
    calls: list[str] = []

    def trip(name):
        def _tripped(*a, **k):
            calls.append(name)
            raise PlaneTripwire(name)

        return _tripped

    monkeypatch.setattr(PlaneClient, "__init__", trip("PlaneClient.__init__"))
    monkeypatch.setattr(PlaneClient, "_request", trip("PlaneClient._request"))
    monkeypatch.setattr(
        httpx.HTTPTransport,
        "handle_request",
        trip("httpx.HTTPTransport.handle_request"),
    )
    return calls


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "ck.sqlite"))
    monkeypatch.setenv("LOOM_PROGRAM_LEASE_DIR", str(tmp_path / "leases"))
    monkeypatch.setenv("PLANE_BASE_URL", "http://plane.invalid")
    monkeypatch.setenv("PLANE_API_TOKEN", "")
    monkeypatch.setenv("PLANE_WORKSPACE_SLUG", "")
    reset_config()
    yield
    reset_config()


def _brief() -> ProgramBrief:
    return ProgramBrief(
        goal="local board cli",
        config_answers={"program": "lb-prog", "repo": "acme/widget", "user_id": "u1"},
    )


def _plan() -> ProgramPlan:
    return ProgramPlan(
        brief=_brief(),
        issues=[
            IssueSpec(
                title="only node",
                need="do it",
                complexity="standard",
                model_hint="opus",
                priority="high",
                acceptance=["a1"],
                estimate_pts=1,
                scope_tag="s",
                advances=["uc-1"],
            )
        ],
        edges=[],
    )


def _brief_file(tmp_path: Path) -> Path:
    p = tmp_path / "brief.json"
    p.write_text(_brief().model_dump_json())
    return p


def _engine(tmp_path: Path, name: str = "loom.db"):
    engine = make_engine(f"sqlite:///{tmp_path / name}")
    init_db(engine)
    return engine


class _Recorder:
    def __init__(self):
        self.calls = 0

    def __call__(self, _prompt):
        self.calls += 1
        raise AssertionError("no model call expected")


def _no_battery(*_a, **_k):
    raise AssertionError("battery authoring must not run")


def _resolved(rows):
    return [r for r in rows if r["kind"] == event_board_backend_resolved]


def _refused(rows):
    return [r for r in rows if r["kind"] == event_board_backend_refused]


def _assert_local_status(program_id, engine, capsys, n_issues):
    # Persisting writes no program_nodes rows (the executor stamps them at launch), so
    # stamp one queued row per saved board issue; status then reads each verdict back
    # through LocalBoard.get_issue.
    with Session(engine) as session:
        issues = session.exec(
            select(LocalBoardIssue).where(LocalBoardIssue.project_id == program_id)).all()
        assert len(issues) == n_issues
        for issue in issues:
            upsert_program_node(session, program_id=program_id, issue_id=issue.id,
                                need="do it", status="queued", pr_url="",
                                now=lambda: 1.0)
    assert M.main(["status", "--program", program_id], engine=engine) == 0
    out = capsys.readouterr().out
    assert len([ln for ln in out.splitlines() if ln.startswith("node=")]) == n_issues
    assert "verdict=unavailable" not in out


def test_local_board_run_then_status_no_plane(tmp_path, monkeypatch, capsys, plane_tripwire):
    """SIMULATION E14: BOARD_BACKEND=local `run` saves the program on LocalBoard and
    `status` reads it back, with zero Plane calls."""
    monkeypatch.setenv("BOARD_BACKEND", "local")
    reset_config()
    engine = _engine(tmp_path)
    monkeypatch.setattr(M, "run_planning", lambda *_a, **_k: _plan())
    monkeypatch.setattr(M, "run_battery_authoring", _no_battery)
    rec = _Recorder()
    ledger = EventLedger(tmp_path / "run-events.jsonl")

    code = M.main(["run", "--brief", str(_brief_file(tmp_path))],
                  transport=rec, engine=engine, ledger=ledger)
    assert code == 0
    out = capsys.readouterr().out
    [program_id] = re.findall(r"^program_id: (\S+)$", out, flags=re.MULTILINE)
    LocalBoard(engine).get_project(program_id)
    resolved = _resolved(ledger.read())
    assert len(resolved) == 1
    assert resolved[0]["detail"]["value"] == "local"

    _assert_local_status(program_id, engine, capsys, len(_plan().issues))
    assert rec.calls == 0
    assert plane_tripwire == []


def test_local_board_persist_then_status_no_plane(tmp_path, monkeypatch, capsys, plane_tripwire):
    """SIMULATION E14: BOARD_BACKEND=local `persist --plan` saves the approved plan on
    LocalBoard and `status` reads it back, with zero Plane calls."""
    monkeypatch.setenv("BOARD_BACKEND", "local")
    reset_config()
    artifact = write_approved_plan(_plan())
    engine = _engine(tmp_path, "fresh.db")

    assert M.main(["persist", "--plan", str(artifact)], engine=engine) == 0
    out = capsys.readouterr().out
    [program_id] = re.findall(r"^program_id: (\S+)$", out, flags=re.MULTILINE)
    LocalBoard(engine).get_project(program_id)

    _assert_local_status(program_id, engine, capsys, len(_plan().issues))
    assert plane_tripwire == []


class _Result:
    success = True

    def model_dump_json(self, **_k):
        return "{}"


@pytest.mark.parametrize("command", ["execute", "tick"])
def test_execute_and_tick_build_local_board(tmp_path, monkeypatch, command, plane_tripwire):
    """SIMULATION E14: BOARD_BACKEND=local `execute` and `tick` drive the program on a
    LocalBoard built by the shared factory, with zero Plane calls."""
    monkeypatch.setenv("BOARD_BACKEND", "local")
    reset_config()
    engine = _engine(tmp_path)
    captured: list = []

    def _capture(_engine, plane_client, *_a, **_k):
        captured.append(plane_client)
        return _Result()

    monkeypatch.setattr(M, "execute_program", _capture)
    monkeypatch.setattr(M, "program_tick_drive", _capture)
    ledger = EventLedger(tmp_path / "events.jsonl")

    code = M.main(
        [command, "--program", "p-local", "--brief", str(_brief_file(tmp_path))],
        engine=engine, runner=object(), launch=lambda *_a, **_k: None, ledger=ledger,
    )
    assert code == 0
    [board] = captured
    assert isinstance(board, LocalBoard)
    resolved = _resolved(ledger.read())
    assert len(resolved) == 1
    assert resolved[0]["detail"]["value"] == "local"
    assert plane_tripwire == []


@pytest.mark.parametrize(("raw", "source"), [("plane", "operator")])
def test_explicit_plane_resolves_to_plane_board(tmp_path, monkeypatch, raw, source):
    """SIMULATION E14: an explicit `plane` BOARD_BACKEND resolves to plane and `status`
    builds exactly one client through this module's PlaneClient seam."""
    monkeypatch.setenv("BOARD_BACKEND", raw)
    reset_config()
    built: list = []

    class _RecordingPlane:
        def __init__(self):
            built.append(self)

        def get_issue(self, *_a, **_k):
            raise AssertionError("no nodes: get_issue is never called")

    monkeypatch.setattr("loom.plan.__main__.PlaneClient", _RecordingPlane)
    engine = _engine(tmp_path)
    ledger = EventLedger(tmp_path / "events.jsonl")

    assert M.main(["status", "--program", "none"], engine=engine, ledger=ledger) == 0
    assert len(built) == 1
    resolved = _resolved(ledger.read())
    assert len(resolved) == 1
    assert resolved[0]["detail"] == {"value": "plane", "source": source}


def test_blank_board_setting_resolves_local_default(tmp_path, monkeypatch, plane_tripwire):
    """SIMULATION E14: a blank BOARD_BACKEND resolves to local (source default) and
    `status` runs with zero Plane calls."""
    monkeypatch.setenv("BOARD_BACKEND", "")
    reset_config()
    ledger = EventLedger(tmp_path / "events.jsonl")
    assert M.main(["status", "--program", "none"], engine=_engine(tmp_path), ledger=ledger) == 0
    resolved = _resolved(ledger.read())
    assert len(resolved) == 1
    assert resolved[0]["detail"] == {"value": "local", "source": "default"}
    assert plane_tripwire == []


def _no_planning(*_a, **_k):
    raise AssertionError("planning must not run")


def test_unknown_board_setting_refuses_before_planning(
        tmp_path, monkeypatch, capsys, plane_tripwire):
    """SIMULATION E14: an unknown BOARD_BACKEND refuses `run` with one typed
    environment-class event before any model call, artifact or board write."""
    monkeypatch.setenv("BOARD_BACKEND", "bogus")
    reset_config()
    engine = _engine(tmp_path)
    monkeypatch.setattr(M, "run_planning", _no_planning)
    monkeypatch.setattr(M, "run_battery_authoring", _no_battery)
    rec = _Recorder()
    ledger = EventLedger(tmp_path / "run-events.jsonl")

    code = M.main(["run", "--brief", str(_brief_file(tmp_path))],
                  transport=rec, engine=engine, ledger=ledger)
    assert code == 1
    assert rec.calls == 0
    rows = ledger.read()
    [refused] = _refused(rows)
    assert refused["detail"]["reason"] == "unknown_board_backend"
    assert refused["detail"]["failure_class"] == "environment"
    assert _resolved(rows) == []
    assert not approved_plan_path("lb-prog").exists()
    with Session(engine) as session:
        assert session.exec(select(LocalBoardProject)).all() == []
    assert plane_tripwire == []
    assert "unknown_board_backend" in capsys.readouterr().err


@pytest.mark.parametrize("command", ["status", "persist"])
def test_unknown_board_setting_refuses_status_and_persist(
        tmp_path, monkeypatch, command, plane_tripwire):
    """SIMULATION E14: an unknown BOARD_BACKEND refuses `status` and `persist` with
    exit 1 and a typed board_backend_refused event, building no board."""
    monkeypatch.setenv("BOARD_BACKEND", "bogus")
    reset_config()
    engine = _engine(tmp_path)
    if command == "status":
        ledger = EventLedger(tmp_path / "status-events.jsonl")
        code = M.main(["status", "--program", "none"], engine=engine, ledger=ledger)
    else:
        artifact = write_approved_plan(_plan())
        # persist always writes to the default ledger beside the checkpoint.
        ledger = EventLedger(tmp_path / "events.jsonl")
        code = M.main(["persist", "--plan", str(artifact)], engine=engine)
    assert code == 1
    rows = ledger.read()
    assert len(_refused(rows)) == 1
    assert _resolved(rows) == []
    assert plane_tripwire == []


def test_dry_run_unknown_board_setting_refuses_like_saving_run(
        tmp_path, monkeypatch, capsys, plane_tripwire):
    """SIMULATION E14: an unknown BOARD_BACKEND refuses a `run --dry-run` with the same
    typed event, detail and stderr as the saving run, before any model call."""
    monkeypatch.setenv("BOARD_BACKEND", "bogus")
    reset_config()
    monkeypatch.setattr(M, "run_planning", _no_planning)
    monkeypatch.setattr(M, "run_battery_authoring", _no_battery)
    engine = _engine(tmp_path)

    save_rec = _Recorder()
    save_ledger = EventLedger(tmp_path / "save.jsonl")
    save_code = M.main(["run", "--brief", str(_brief_file(tmp_path))],
                       transport=save_rec, engine=engine, ledger=save_ledger)
    save_err = capsys.readouterr().err
    [save_refused] = _refused(save_ledger.read())

    dry_rec = _Recorder()
    dry_ledger = EventLedger(tmp_path / "dry.jsonl")
    dry_code = M.main(["run", "--brief", str(_brief_file(tmp_path)), "--dry-run"],
                      transport=dry_rec, engine=engine, ledger=dry_ledger)
    dry_err = capsys.readouterr().err
    [dry_refused] = _refused(dry_ledger.read())

    assert save_code == 1
    assert dry_code == 1
    assert dry_refused["kind"] == save_refused["kind"] == event_board_backend_refused
    assert dry_refused["detail"] == save_refused["detail"]
    assert dry_refused["detail"]["reason"] == "unknown_board_backend"
    assert dry_err == save_err
    assert _resolved(dry_ledger.read()) == []
    assert dry_rec.calls == 0
    assert save_rec.calls == 0
    assert plane_tripwire == []


@pytest.mark.parametrize("raw", ["local", "plane"])
def test_dry_run_accepted_board_setting_reaches_planning(
        tmp_path, monkeypatch, plane_tripwire, raw):
    """SIMULATION E14: an accepted BOARD_BACKEND resolves once on `run --dry-run` and
    planning proceeds, with no refusal and zero Plane calls."""
    monkeypatch.setenv("BOARD_BACKEND", raw)
    reset_config()
    planned: list = []

    def _planning(*a, **k):
        planned.append((a, k))
        return _plan()

    monkeypatch.setattr(M, "run_planning", _planning)
    monkeypatch.setattr(M, "run_battery_authoring", _no_battery)
    ledger = EventLedger(tmp_path / "events.jsonl")

    code = M.main(["run", "--brief", str(_brief_file(tmp_path)), "--dry-run"],
                  transport=_Recorder(), engine=_engine(tmp_path), ledger=ledger)
    assert code == 0
    assert len(planned) == 1
    [r] = _resolved(ledger.read())
    assert r["detail"] == {"value": raw, "source": "operator"}
    assert _refused(ledger.read()) == []
    assert plane_tripwire == []


def test_dry_run_blank_board_setting_proceeds_as_local(tmp_path, monkeypatch, plane_tripwire):
    """SIMULATION E14: a blank BOARD_BACKEND resolves to the local default on
    `run --dry-run` and planning proceeds, with no refusal and zero Plane calls."""
    monkeypatch.setenv("BOARD_BACKEND", "")
    reset_config()
    planned: list = []

    def _planning(*a, **k):
        planned.append((a, k))
        return _plan()

    monkeypatch.setattr(M, "run_planning", _planning)
    monkeypatch.setattr(M, "run_battery_authoring", _no_battery)
    ledger = EventLedger(tmp_path / "events.jsonl")

    code = M.main(["run", "--brief", str(_brief_file(tmp_path)), "--dry-run"],
                  transport=_Recorder(), engine=_engine(tmp_path), ledger=ledger)
    assert code == 0
    assert len(planned) == 1
    [r] = _resolved(ledger.read())
    assert r["detail"] == {"value": "local", "source": "default"}
    assert _refused(ledger.read()) == []
    assert plane_tripwire == []
