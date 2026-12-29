"""B49e — `python -m loom.plan run` CLI over the B49 planning pipeline.
Hermetic: a fake transport returns a canned ProgramPlan/PlanReviewVerdict and the b49b
recorded fake-plane fixtures are replayed through httpx.MockTransport (helpers reused
from tests/test_plan_persist.py) — zero live Plane/model/network. SIMULATION nearest
matrix row: scenario 5 (the program-planner substrate).
"""

from __future__ import annotations

import pytest
from sqlmodel import Session, select

from loom.core.events import (
    EventLedger,
    event_planning_review_round,
    event_planning_transport_unparseable,
)
from loom.plan.__main__ import main
from loom.plan.contracts import (
    IssueSpec,
    PlanReviewVerdict,
    ProgramBrief,
    ProgramPlan,
    ReviewFinding,
)
from loom.plan.edges import IssueEdge
from loom.storage import init_db, make_engine
from tests.test_plan_persist import _client, _handler

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _pin_require_brief_checkout_off(monkeypatch):
    """REQUIRE_BRIEF_CHECKOUT defaults on (2026-11-16 rule); these briefs carry no target
    checkout, so the switch is pinned off per test to keep the checkout-less path.
    PLANNING_CHECKPOINT_RESUME is default-on and the state dir is shared per xdist worker, so
    identical briefs across tests would resume each other's saved plan; pinned off (its on
    behaviour: test_plan_checkpoint_resume.py)."""
    from loom.config import reset_config
    monkeypatch.setenv("REQUIRE_BRIEF_CHECKOUT", "false")
    monkeypatch.setenv("PLANNING_CHECKPOINT_RESUME", "false")
    reset_config()


def _spec(title):
    return IssueSpec(
        title=title, need="need text", complexity="standard", model_hint="opus",
        priority="high", labels=[], acceptance=["a1"], estimate_pts=1, scope_tag="s",
    )


def _plan_json():
    plan = ProgramPlan(
        brief=ProgramBrief(goal="Ship the widget", config_answers={"program": "widget-program"}),
        issues=[_spec("first issue"), _spec("second issue")],
        edges=[(0, 1)],
    )
    return plan.model_dump_json()


def _approved_json():
    return PlanReviewVerdict(approved=True).model_dump_json()


def _transport(plan_json, verdict_json):
    def _t(prompt):
        # The reviewer call carries the PLAN_REVIEWER system brief; else it is planner.
        if "PLAN_REVIEWER" in prompt["system_brief"]:
            return verdict_json
        return plan_json

    return _t


def _brief_file(tmp_path):
    p = tmp_path / "brief.json"
    p.write_text(ProgramBrief(goal="Ship the widget", config_answers={"program": "widget-program"}).model_dump_json())
    return p


@pytest.fixture
def engine(tmp_path):
    e = make_engine(f"sqlite:///{tmp_path}/cli.db")
    init_db(e)
    return e


@pytest.mark.usefixtures("plane_board")
def test_run_drives_planning_into_persist_and_prints_counts(engine, tmp_path, capsys):
    """A valid brief + approving transport drives run_planning, persists via the real
    PlaneClient over the b49b fixtures, and prints the typed PersistResult counts
    (success criteria #1, #4). SIMULATION scenario 5."""
    captured = []
    client = _client(_handler(), captured)
    code = main(
        ["run", "--brief", str(_brief_file(tmp_path))],
        transport=_transport(_plan_json(), _approved_json()),
        plane_client=client,
        engine=engine,
    )
    assert code == 0
    out = capsys.readouterr().out
    assert "issues: 2" in out
    assert "edges: 1" in out
    assert "program_id:" in out
    assert any(r.method == "POST" for r in captured)
    with Session(engine) as s:
        assert len(s.exec(select(IssueEdge)).all()) == 1


@pytest.mark.usefixtures("plane_board")
def test_escalation_prints_reason_and_exits_nonzero(engine, tmp_path, capsys):
    """An unparseable planner body yields a PlanEscalation: reason to stderr, nonzero
    exit, zero persistence (success criterion #2). SIMULATION scenario 5."""
    captured = []
    client = _client(_handler(), captured)
    code = main(
        ["run", "--brief", str(_brief_file(tmp_path))],
        transport=lambda prompt: "not json",
        plane_client=client,
        engine=engine,
    )
    assert code == 1
    err = capsys.readouterr().err
    assert "planner_unparseable" in err
    assert captured == []
    with Session(engine) as s:
        assert s.exec(select(IssueEdge)).all() == []


@pytest.mark.usefixtures("plane_board")
def test_dry_run_prints_plan_and_persists_nothing(engine, tmp_path, capsys):
    """--dry-run stops after the verdict: the plan prints, the fake Plane sees no create
    calls, and the DB gains no rows (success criterion #3). SIMULATION scenario 5."""
    captured = []
    client = _client(_handler(), captured)
    code = main(
        ["run", "--brief", str(_brief_file(tmp_path)), "--dry-run"],
        transport=_transport(_plan_json(), _approved_json()),
        plane_client=client,
        engine=engine,
    )
    assert code == 0
    out = capsys.readouterr().out
    assert "Ship the widget" in out
    assert captured == []
    with Session(engine) as s:
        assert s.exec(select(IssueEdge)).all() == []


@pytest.mark.usefixtures("plane_board")
def test_cli_main_loads_env(monkeypatch, tmp_path):
    """Regression (dogfood runs 1-9): the CLI entrypoint must call load_env() —
    config() never touches .env by doctrine, so an entrypoint that skips load_env
    runs with an empty Plane workspace slug and every persist 404s."""
    import loom.plan.__main__ as M
    calls = []
    monkeypatch.setattr(M, "load_env", lambda: calls.append(True))
    import json as _json
    brief = tmp_path / "b.json"
    brief.write_text(_json.dumps({"goal": "g", "constraints": [], "config_answers": {}, "operator_notes": []}))
    def fake_transport(prompt):
        return '{"brief": {"goal": "g", "constraints": [], "config_answers": {}, "operator_notes": []}, "issues": [], "edges": []}'
    M.main(["run", "--brief", str(brief), "--dry-run"], transport=fake_transport)
    assert calls == [True]


@pytest.mark.usefixtures("plane_board")
def test_run_lands_planning_review_rounds_on_durable_ledger(engine, tmp_path):
    """The CLI run path threads the REAL EventLedger into run_planning's ledger= seam:
    a rejecting reviewer drives the bounded amend loop and every round's
    event_planning_review_round (round, findings, repeat flag) lands on
    events.jsonl — the no-op seam is gone from this path. SIMULATION scenario 5."""
    ledger = EventLedger(tmp_path / "events.jsonl")
    reject = PlanReviewVerdict(
        approved=False,
        findings=[ReviewFinding(text="acceptance unreachable", severity="HIGH")],
    ).model_dump_json()
    code = main(
        ["run", "--brief", str(_brief_file(tmp_path)), "--dry-run"],
        transport=_transport(_plan_json(), reject),
        engine=engine, ledger=ledger,
    )
    assert code == 1  # verbatim-repeated findings -> review_rejected escalation
    rounds = [r for r in ledger.read() if r["kind"] == event_planning_review_round]
    assert [r["detail"]["round"] for r in rounds] == [1, 2]
    assert [r["detail"]["repeat"] for r in rounds] == [False, True]
    assert all(r["detail"]["findings"] == ["[HIGH] acceptance unreachable"] for r in rounds)
    assert all(r["run_id"] == "widget-program" for r in rounds)


@pytest.mark.usefixtures("plane_board")
def test_run_lands_unparseable_planner_body_on_durable_ledger(engine, tmp_path):
    """An unparseable planner body before its bounded re-ask is ledgered as the typed
    event_planning_transport_unparseable (stage/attempt/error), never dropped."""
    ledger = EventLedger(tmp_path / "events.jsonl")
    bodies = iter(["not json at all", _plan_json()])

    def _t(prompt):
        if "PLAN_REVIEWER" in prompt["system_brief"]:
            return _approved_json()
        return next(bodies)

    code = main(["run", "--brief", str(_brief_file(tmp_path)), "--dry-run"],
                transport=_t, engine=engine, ledger=ledger)
    assert code == 0
    bad = [r for r in ledger.read() if r["kind"] == event_planning_transport_unparseable]
    assert len(bad) == 1
    assert bad[0]["detail"]["stage"] == "planner" and bad[0]["detail"]["attempt"] == 0
    assert bad[0]["detail"]["error"]


@pytest.mark.usefixtures("plane_board")
def test_escalation_persists_rejected_plan_and_stamps_run_id(tmp_path, monkeypatch):
    """preserve-and-attribute-planning-escalation: a review_rejected escalation writes a
    durable escalation artifact carrying the FULL rejected plan (last_plan) and lands one
    event_planning_escalated on events.jsonl stamped with the escalating run's id
    (success criteria #1, #2). SIMULATION scenario 5."""
    import json as _json

    from loom.config import reset_config
    from loom.core.events import event_planning_escalated
    from loom.plan.persist import escalation_artifact_path

    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(state / "checkpoints.sqlite"))
    reset_config()
    try:
        reject = PlanReviewVerdict(
            approved=False,
            findings=[ReviewFinding(text="acceptance unreachable", severity="HIGH")],
        ).model_dump_json()
        code = main(["run", "--brief", str(_brief_file(tmp_path)), "--dry-run"],
                    transport=_transport(_plan_json(), reject))
    finally:
        reset_config()
    assert code == 1
    art = escalation_artifact_path("widget-program", state_dir=state)
    assert art.exists()
    payload = _json.loads(art.read_text())
    assert payload["reason"] == "review_rejected"
    assert payload["last_plan"] is not None
    assert len(payload["last_plan"]["issues"]) == 2
    events = EventLedger(state / "events.jsonl").read()
    esc = [e for e in events if e["kind"] == event_planning_escalated]
    assert len(esc) == 1
    assert esc[0]["run_id"] == "widget-program"
    assert esc[0]["detail"]["reason"] == "review_rejected"


@pytest.mark.usefixtures("plane_board")
def test_escalation_program_field_degrades_explicitly(tmp_path, monkeypatch):
    """preserve-and-attribute-planning-escalation: with no persisted program at escalation
    time the run_id is still stamped and program_id degrades to an EXPLICIT empty value
    with a typed reason (never silently omitted) — B48 no-silent-seams (success criterion
    #3). SIMULATION scenario 5."""
    from loom.config import reset_config
    from loom.core.events import event_planning_escalated

    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(state / "checkpoints.sqlite"))
    reset_config()
    try:
        code = main(["run", "--brief", str(_brief_file(tmp_path)), "--dry-run"],
                    transport=lambda prompt: "not json")
    finally:
        reset_config()
    assert code == 1
    events = EventLedger(state / "events.jsonl").read()
    esc = [e for e in events if e["kind"] == event_planning_escalated]
    assert len(esc) == 1
    d = esc[0]["detail"]
    assert esc[0]["run_id"] == "widget-program"
    assert d["program_id"] == ""
    assert d["program_association"] == "none-pre-persist"


@pytest.mark.usefixtures("plane_board")
def test_run_defaults_ledger_to_events_jsonl_beside_checkpoint(tmp_path, monkeypatch):
    """No injected ledger: the CLI writes the review-round trail to the SAME
    work/state/events.jsonl the server path uses (beside GRAPH_CHECKPOINT_PATH)."""
    from loom.config import reset_config

    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(state / "checkpoints.sqlite"))
    reset_config()
    try:
        reject = PlanReviewVerdict(
            approved=False,
            findings=[ReviewFinding(text="x", severity="HIGH")]).model_dump_json()
        main(["run", "--brief", str(_brief_file(tmp_path)), "--dry-run"],
             transport=_transport(_plan_json(), reject))
    finally:
        reset_config()
    events = EventLedger(state / "events.jsonl").read()
    assert any(e["kind"] == event_planning_review_round for e in events)


def _capturing_transport(captured):
    """Wrap the canned plan/verdict transport so every prompt main() sends is recorded
    — the observation seam ON the entry point, never a direct checkout-view call."""
    inner = _transport(_plan_json(), _approved_json())

    def _record(prompt):
        captured.append(prompt)
        return inner(prompt)

    return _record


def _checkout_brief_file(tmp_path):
    """ProgramBrief whose goal names a backtick path token and whose config_answers carry
    a real target checkout containing that file, so the view renders a non-empty block."""
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / "README.md").write_text("# target repo\n")
    p = tmp_path / "cbrief.json"
    p.write_text(
        ProgramBrief(
            goal="Improve the `README.md` docs",
            config_answers={"program": "checkout-view-program", "checkout": str(checkout)},
        ).model_dump_json()
    )
    return p


def _planner_payloads(captured):
    return [p["user_payload"] for p in captured if "PLAN_REVIEWER" not in p["system_brief"]]


@pytest.mark.usefixtures("plane_board")
def test_run_threads_checkout_into_planner_view_when_knob_on(engine, tmp_path, monkeypatch):
    """wire-planner-repo-view: with PLANNING_CHECKOUT_VIEW on, the REAL `run` entry point
    threads config_answers['checkout'] into run_planning, so the rendered TARGET CHECKOUT
    VIEW block reaches the planner prompt — observed on main()'s injected transport, not by
    calling the view directly. SIMULATION scenario 5."""
    from loom.config import reset_config

    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(state / "checkpoints.sqlite"))
    monkeypatch.setenv("PLANNING_CHECKOUT_VIEW", "true")
    monkeypatch.setenv("PLANNING_CHECKOUT_FF_GUARD", "false")  # plain-dir checkout; guard is default-on
    reset_config()
    captured = []
    try:
        code = main(
            ["run", "--brief", str(_checkout_brief_file(tmp_path)), "--dry-run"],
            transport=_capturing_transport(captured), engine=engine,
        )
    finally:
        reset_config()
    assert code == 0
    assert any("TARGET CHECKOUT VIEW" in payload for payload in _planner_payloads(captured))


@pytest.mark.usefixtures("plane_board")
def test_run_omits_checkout_view_when_knob_off(engine, tmp_path, monkeypatch):
    """wire-planner-repo-view regression-lock: with PLANNING_CHECKOUT_VIEW explicitly off the
    dark capability stays inert — no TARGET CHECKOUT VIEW block reaches the planner even
    though the brief carries a checkout. SIMULATION scenario 5."""
    from loom.config import reset_config

    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(state / "checkpoints.sqlite"))
    monkeypatch.setenv("PLANNING_CHECKOUT_VIEW", "false")
    monkeypatch.setenv("PLANNING_CHECKOUT_FF_GUARD", "false")  # plain-dir checkout; guard is default-on
    reset_config()
    captured = []
    try:
        code = main(
            ["run", "--brief", str(_checkout_brief_file(tmp_path)), "--dry-run"],
            transport=_capturing_transport(captured), engine=engine,
        )
    finally:
        reset_config()
    assert code == 0
    assert not any("TARGET CHECKOUT VIEW" in payload for payload in _planner_payloads(captured))
