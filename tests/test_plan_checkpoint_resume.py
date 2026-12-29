"""planning-stage-checkpoint-resume — the `run` pipeline checkpoints each approved stage
and a retry resumes from the last good one. SIMULATION nearest matrix row: scenario 5
(the program-planner substrate)."""
from __future__ import annotations

import types
from pathlib import Path

import pytest

import loom.plan.__main__ as M
from loom.config import reset_config
from loom.plan.__main__ import main
from loom.plan.checkpoint import (
    PLANNING_STAGES,
    brief_fingerprint,
    record_planning_checkpoint,
    resume_load_planning,
    resume_skip_battery,
    stage_checkpoint_path,
    stage_completed,
    write_stage_checkpoint,
)
from loom.plan.contracts import ProgramBrief, ProgramPlan, UseCase
from loom.plan.persist import approved_plan_path, read_approved_plan, write_approved_plan
from loom.storage import init_db, make_engine
from tests.test_plan_cli import _plan_json

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _pin_require_brief_checkout_off(monkeypatch):
    """REQUIRE_BRIEF_CHECKOUT defaults on (2026-11-16 rule); these briefs carry no target
    checkout, so the switch is pinned off per test to keep the checkout-less path."""
    from loom.config import reset_config
    monkeypatch.setenv("REQUIRE_BRIEF_CHECKOUT", "false")
    reset_config()


SLUG ="widget-program"


def _brief_file(tmp_path: Path) -> Path:
    p = tmp_path / "brief.json"
    p.write_text(ProgramBrief(goal="Ship the widget",
                              config_answers={"program": SLUG}).model_dump_json())
    return p


@pytest.fixture
def state(tmp_path, monkeypatch):
    d = tmp_path / "state"
    d.mkdir()
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(d / "checkpoints.sqlite"))
    reset_config()
    yield d
    reset_config()


@pytest.mark.usefixtures("plane_board")
def test_resume_loads_planning_checkpoint_without_reinvoking_planner(state, tmp_path, monkeypatch):
    """Default-on knob (unset) + a durable approved-plan artifact AND a planning checkpoint
    fingerprinted with the same normalized brief -> main() RESUMES: run_planning is never
    called and persist receives the artifact byte-for-byte (success #2, #4). SIMULATION
    scenario 5."""
    monkeypatch.delenv("PLANNING_CHECKPOINT_RESUME", raising=False)
    reset_config()
    write_approved_plan(ProgramPlan.model_validate_json(_plan_json()))
    record_planning_checkpoint(SLUG, brief_fp=brief_fingerprint(
        ProgramBrief(goal="Ship the widget", config_answers={"program": SLUG})))

    def _boom(*a, **k):
        raise AssertionError("planning stage must not run on resume")

    monkeypatch.setattr(M, "run_planning", _boom)
    captured = {}

    def _fake_persist(outcome, client, engine, *, ledger=None):
        captured["plan"] = outcome
        return types.SimpleNamespace(program_id="p", issue_ids=["i"], edges_created=0)

    monkeypatch.setattr(M, "persist_plan", _fake_persist)
    engine = make_engine(f"sqlite:///{tmp_path}/r.db")
    init_db(engine)
    code = main(["run", "--brief", str(_brief_file(tmp_path))],
                plane_client=object(), engine=engine)
    assert code == 0
    art = approved_plan_path(SLUG)
    assert captured["plan"].model_dump_json() == read_approved_plan(art).model_dump_json()


@pytest.mark.usefixtures("plane_board")
def test_resume_explicit_off_reinvokes_planner(state, tmp_path, monkeypatch):
    """Explicit off regression-lock: a matching planning checkpoint is present yet
    run_planning is re-invoked. SIMULATION scenario 5."""
    monkeypatch.setenv("PLANNING_CHECKPOINT_RESUME", "false")
    reset_config()
    brief = ProgramBrief(goal="Ship the widget", config_answers={"program": SLUG})
    plan = ProgramPlan.model_validate_json(_plan_json())
    write_approved_plan(plan)
    write_stage_checkpoint(SLUG, "planning", brief_fp=brief_fingerprint(brief))
    called = {}

    def _spy(brief, transport, **kw):
        called["yes"] = True
        return plan

    monkeypatch.setattr(M, "run_planning", _spy)
    monkeypatch.setattr(M, "persist_plan",
                        lambda *a, **k: types.SimpleNamespace(program_id="p", issue_ids=[], edges_created=0))
    engine = make_engine(f"sqlite:///{tmp_path}/d.db")
    init_db(engine)
    code = main(["run", "--brief", str(_brief_file(tmp_path))],
                plane_client=object(), engine=engine)
    assert code == 0
    assert called.get("yes") is True


def test_battery_stage_checkpoint_roundtrip_and_resume_skip(state, monkeypatch):
    """write_stage_checkpoint marks a stage complete idempotently and saves the brief
    fingerprint; resume_skip_battery honors the knob, skips only on an exact fingerprint
    match, and emits a typed event (resumed / resume_declined brief_changed) via the
    injected ledger (success #1, #3). SIMULATION scenario 5."""
    import json

    fp = brief_fingerprint(ProgramBrief(goal="g", config_answers={"program": SLUG}))
    assert PLANNING_STAGES == ("battery_author", "planning")
    rec: list = []
    write_stage_checkpoint(SLUG, "battery_author", brief_fp=fp, state_dir=state, ledger=rec.append)
    write_stage_checkpoint(SLUG, "battery_author", brief_fp=fp, state_dir=state,
                           ledger=rec.append)  # idempotent
    assert stage_completed(SLUG, "battery_author", state_dir=state)
    assert rec[0]["kind"] == "planning_stage_checkpointed"
    saved = json.loads(stage_checkpoint_path(SLUG, "battery_author", state_dir=state).read_text())
    assert saved["brief_fingerprint"] == fp

    monkeypatch.setenv("PLANNING_CHECKPOINT_RESUME", "false")
    reset_config()
    assert resume_skip_battery(SLUG, brief_fp=fp, state_dir=state, ledger=rec.append) is False
    monkeypatch.delenv("PLANNING_CHECKPOINT_RESUME", raising=False)
    reset_config()
    declines: list = []
    assert resume_skip_battery(SLUG, brief_fp="0" * 64, state_dir=state,
                               ledger=declines.append) is False
    assert declines[0] == {"kind": "planning_stage_resume_declined", "slug": SLUG,
                           "stage": "battery_author", "reason": "brief_changed"}
    skips: list = []
    assert resume_skip_battery(SLUG, brief_fp=fp, state_dir=state, ledger=skips.append) is True
    assert skips[0]["kind"] == "planning_stage_resumed"


def _uc_brief_file(tmp_path: Path, goal: str = "Ship the widget") -> Path:
    p = tmp_path / "uc-brief.json"
    p.write_text(ProgramBrief(
        goal=goal,
        use_cases=[UseCase(id="uc1", actor="operator", scenario="do 1",
                           expected_outcome="observable 1")],
        config_answers={"program": SLUG},
    ).model_dump_json())
    return p


def _wire_spies(monkeypatch) -> dict:
    """Counting spies for both stages + the persist fake; returns the shared counter dict."""
    counts: dict = {"battery": 0, "planning": 0, "persisted": None}

    def _battery_spy(*_a, **_k):
        counts["battery"] += 1
        return []

    def _planning_spy(*_a, **_k):
        counts["planning"] += 1
        return ProgramPlan.model_validate_json(_plan_json())

    def _fake_persist(outcome, *_a, **_k):
        counts["persisted"] = outcome
        return types.SimpleNamespace(program_id="p", issue_ids=[], edges_created=0)

    monkeypatch.setattr(M, "run_battery_authoring", _battery_spy)
    monkeypatch.setattr(M, "run_planning", _planning_spy)
    monkeypatch.setattr(M, "persist_plan", _fake_persist)
    return counts


def _run(brief_path: Path, engine) -> int:
    return main(["run", "--brief", str(brief_path)], transport=lambda _p: "",
                plane_client=object(), engine=engine)


@pytest.mark.usefixtures("plane_board")
def test_unset_knob_unchanged_brief_retry_skips_finished_stages(state, tmp_path, monkeypatch):
    """Default-on (knob unset): a retry on the SAME brief skips both approved stages and
    persists the saved plan byte-for-byte. SIMULATION scenario 5."""
    monkeypatch.delenv("PLANNING_CHECKPOINT_RESUME", raising=False)
    reset_config()
    counts = _wire_spies(monkeypatch)
    engine = make_engine(f"sqlite:///{tmp_path}/x.db")
    init_db(engine)
    brief_path = _uc_brief_file(tmp_path)
    assert _run(brief_path, engine) == 0
    assert _run(brief_path, engine) == 0
    assert counts["battery"] == 1
    assert counts["planning"] == 1
    saved = read_approved_plan(approved_plan_path(SLUG))
    assert counts["persisted"].model_dump_json() == saved.model_dump_json()


@pytest.mark.usefixtures("plane_board")
def test_unset_knob_edited_brief_plans_afresh(state, tmp_path, monkeypatch):
    """Default-on: editing the brief between attempts re-runs both stages, each decline
    ledgered as planning_stage_resume_declined reason brief_changed. SIMULATION scenario 5."""
    import json

    monkeypatch.delenv("PLANNING_CHECKPOINT_RESUME", raising=False)
    reset_config()
    counts = _wire_spies(monkeypatch)
    engine = make_engine(f"sqlite:///{tmp_path}/x.db")
    init_db(engine)
    assert _run(_uc_brief_file(tmp_path), engine) == 0
    assert _run(_uc_brief_file(tmp_path, goal="Ship the gadget instead"), engine) == 0
    assert counts["battery"] == 2
    assert counts["planning"] == 2
    records = [json.loads(line) for line in
               (state / "events.jsonl").read_text().splitlines() if line.strip()]
    declined = {r["detail"]["stage"] for r in records
                if r["kind"] == "planning_stage_resume_declined"
                and r["detail"].get("reason") == "brief_changed"}
    assert declined == {"battery_author", "planning"}


@pytest.mark.usefixtures("plane_board")
def test_explicit_off_unchanged_brief_reruns_every_stage(state, tmp_path, monkeypatch):
    """Explicit off: a retry on the SAME brief re-runs every stage. SIMULATION scenario 5."""
    monkeypatch.setenv("PLANNING_CHECKPOINT_RESUME", "off")
    reset_config()
    counts = _wire_spies(monkeypatch)
    engine = make_engine(f"sqlite:///{tmp_path}/x.db")
    init_db(engine)
    brief_path = _uc_brief_file(tmp_path)
    assert _run(brief_path, engine) == 0
    assert _run(brief_path, engine) == 0
    assert counts["battery"] == 2
    assert counts["planning"] == 2


def test_legacy_checkpoint_without_fingerprint_does_not_match(state, monkeypatch):
    """A pre-change checkpoint (no brief_fingerprint) never resumes: the battery stage
    declines with fingerprint_absent, and an approved-plan artifact with no planning
    checkpoint is not loaded. SIMULATION scenario 5."""
    import json

    monkeypatch.delenv("PLANNING_CHECKPOINT_RESUME", raising=False)
    reset_config()
    stage_checkpoint_path(SLUG, "battery_author", state_dir=state).write_text(
        json.dumps({"slug": SLUG, "stage": "battery_author", "ts": 0}))
    write_approved_plan(ProgramPlan.model_validate_json(_plan_json()))
    fp = brief_fingerprint(ProgramBrief(goal="g", config_answers={"program": SLUG}))
    rec: list = []
    assert resume_skip_battery(SLUG, brief_fp=fp, state_dir=state, ledger=rec.append) is False
    assert rec[0]["reason"] == "fingerprint_absent"
    rec2: list = []
    assert resume_load_planning(SLUG, brief_fp=fp, state_dir=state, ledger=rec2.append) is None


def test_blank_knob_resolves_on(monkeypatch):
    """PLANNING_CHECKPOINT_RESUME unset/blank resolves ON; explicit false/0/no/off (any
    case) resolves OFF. SIMULATION scenario 5."""
    from loom.config import config

    for value in ("", " "):
        monkeypatch.setenv("PLANNING_CHECKPOINT_RESUME", value)
        reset_config()
        assert config().planning_checkpoint_resume is True
    monkeypatch.delenv("PLANNING_CHECKPOINT_RESUME", raising=False)
    reset_config()
    assert config().planning_checkpoint_resume is True
    for value in ("false", "0", "no", "off", "FALSE"):
        monkeypatch.setenv("PLANNING_CHECKPOINT_RESUME", value)
        reset_config()
        assert config().planning_checkpoint_resume is False
    reset_config()
