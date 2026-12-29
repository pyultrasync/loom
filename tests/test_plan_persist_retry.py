"""loom-plan-durable-persist-retry — write-ahead approved-plan artifact + persist-only
CLI re-entry. Hermetic: in-tmpdir SQLite, recorded PlaneClient fixtures / a raising stub
client, GRAPH_CHECKPOINT_PATH pointed at tmp_path. SIMULATION nearest row: scenario 5
(the program-planner substrate).
"""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlmodel import Session, select

from loom.config import config, reset_config
from loom.core.events import EventLedger, event_approved_plan_durable_write
from loom.plan.__main__ import main
from loom.plan.contracts import ProgramPlan
from loom.plan.edges import IssueEdge
from loom.plan.persist import approved_plan_path, read_approved_plan, write_approved_plan
from loom.storage import init_db, make_engine
from tests.test_plan_cli import _approved_json, _brief_file, _plan_json, _transport
from tests.test_plan_persist import _client, _handler

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _pin_require_brief_checkout_off(monkeypatch):
    """REQUIRE_BRIEF_CHECKOUT defaults on (2026-11-16 rule); these briefs carry no target
    checkout, so the switch is pinned off per test to keep the checkout-less path."""
    from loom.config import reset_config
    monkeypatch.setenv("REQUIRE_BRIEF_CHECKOUT", "false")
    reset_config()


@pytest.fixture
def engine(tmp_path):
    e = make_engine(f"sqlite:///{tmp_path}/retry.db")
    init_db(e)
    return e


@pytest.fixture
def state_env(tmp_path, monkeypatch):
    monkeypatch.setenv(
        "GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "checkpoints.sqlite")
    )
    reset_config()
    yield
    reset_config()


class _BoomClient:
    """A PlaneClient stand-in whose first persist call fails loud."""

    def create_project(self, *a, **k):
        raise RuntimeError("persist down")


def test_write_then_read_round_trips_exact_plan(tmp_path):
    """Durable artifact deserializes to the exact serialized plan (success #4)."""
    plan = ProgramPlan.model_validate_json(_plan_json())
    path = write_approved_plan(plan, state_dir=tmp_path)
    assert path == approved_plan_path("widget-program", state_dir=tmp_path)
    assert read_approved_plan(path).model_dump_json() == plan.model_dump_json()


@pytest.mark.usefixtures("plane_board")
def test_run_writes_artifact_write_ahead_of_persist(engine, tmp_path, state_env):
    """`run` writes the durable artifact BEFORE persist; a persist failure leaves it on
    disk for a cheap retry (success #1, #3). SIMULATION scenario 5."""
    with pytest.raises(RuntimeError):
        main(
            ["run", "--brief", str(_brief_file(tmp_path))],
            transport=_transport(_plan_json(), _approved_json()),
            plane_client=_BoomClient(),
            engine=engine,
        )
    art = approved_plan_path("widget-program")
    assert art.exists()
    assert read_approved_plan(art).brief.config_answers["program"] == "widget-program"


@pytest.mark.usefixtures("plane_board")
def test_persist_only_consumes_artifact_after_failure(
    engine, tmp_path, state_env, capsys
):
    """After a persist failure the persist-only CLI reads the durable artifact and
    completes persistence with no re-planning (success #2, #3). SIMULATION scenario 5."""
    with pytest.raises(RuntimeError):
        main(
            ["run", "--brief", str(_brief_file(tmp_path))],
            transport=_transport(_plan_json(), _approved_json()),
            plane_client=_BoomClient(),
            engine=engine,
        )
    art = approved_plan_path("widget-program")
    captured = []
    client = _client(_handler(), captured)
    code = main(["persist", "--plan", str(art)], plane_client=client, engine=engine)
    assert code == 0
    out = capsys.readouterr().out
    assert "issues: 2" in out
    assert "edges: 1" in out
    assert any(r.method == "POST" for r in captured)
    with Session(engine) as s:
        assert len(s.exec(select(IssueEdge)).all()) == 1


def test_write_approved_plan_emits_durable_write_event(tmp_path):
    """write_approved_plan emits exactly one typed durable-write event carrying the
    program slug + artifact path through the injectable ledger seam (success #3 — no
    silent seam). SIMULATION scenario 5."""
    plan = ProgramPlan.model_validate_json(_plan_json())
    records: list[dict] = []
    path = write_approved_plan(plan, state_dir=tmp_path, ledger=records.append)
    assert records == [
        {
            "kind": event_approved_plan_durable_write,
            "slug": "widget-program",
            "artifact": str(path),
        }
    ]


@pytest.mark.usefixtures("plane_board")
def test_run_wires_durable_write_event_to_ledger(engine, tmp_path, state_env):
    """`run` wires the durable-write event into the real EventLedger at the write site,
    so it is on disk even when persist later fails (success #2, #3 wired). SIMULATION
    scenario 5."""
    with pytest.raises(RuntimeError):
        main(
            ["run", "--brief", str(_brief_file(tmp_path))],
            transport=_transport(_plan_json(), _approved_json()),
            plane_client=_BoomClient(),
            engine=engine,
        )
    led = EventLedger(Path(config().graph_checkpoint_path).parent / "events.jsonl")
    art = str(approved_plan_path("widget-program"))
    hits = [r for r in led.read() if r["kind"] == event_approved_plan_durable_write]
    assert len(hits) == 1
    assert hits[0]["run_id"] == "widget-program"
    assert hits[0]["detail"]["artifact"] == art


def test_persist_only_emits_checkpoint_resume_event(engine, tmp_path, state_env, monkeypatch):
    """The persist-only re-entry loads the durable artifact and emits exactly one typed
    checkpoint-resume-load event (success #4 — no silent seam), while the planning stage
    is never re-invoked on the resume path (success #2). SIMULATION scenario 5."""
    import loom.plan.__main__ as M
    from loom.core.events import event_approved_plan_checkpoint_resume

    plan = ProgramPlan.model_validate_json(_plan_json())
    art = write_approved_plan(plan)  # default state dir == GRAPH_CHECKPOINT_PATH parent

    def _boom(*a, **k):
        raise AssertionError("planning stage must not run on the persist-only path")

    monkeypatch.setattr(M, "run_planning", _boom)
    monkeypatch.setattr(M, "run_battery_authoring", _boom)

    captured = []
    client = _client(_handler(), captured)
    code = main(["persist", "--plan", str(art)], plane_client=client, engine=engine)
    assert code == 0
    led = EventLedger(Path(config().graph_checkpoint_path).parent / "events.jsonl")
    hits = [r for r in led.read() if r["kind"] == event_approved_plan_checkpoint_resume]
    assert len(hits) == 1
    assert hits[0]["run_id"] == "widget-program"
    assert hits[0]["detail"]["artifact"] == str(art)
