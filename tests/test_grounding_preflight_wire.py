"""wire-grounding-preflight-refusal — the grounding preflight wired into `python -m
loom.plan run` (loom/plan/__main__.py:main), dark behind GROUNDING_PREFLIGHT_REFUSE.
Hermetic: a recording transport stands in for the planner (transport never called ==
planner not invoked); grounding runs against a tmp checkout dir on disk; events land on
an injected tmp EventLedger. SIMULATION nearest matrix row: scenario 5 (program-planner
substrate).
"""

from __future__ import annotations

import pytest

from loom.config import reset_config
from loom.core.events import (
    EventLedger,
    event_grounding_preflight_findings_shadowed,
    event_grounding_preflight_refused,
)
from loom.plan.__main__ import main
from loom.plan.contracts import (
    IssueSpec,
    PlanReviewVerdict,
    ProgramBrief,
    ProgramPlan,
)

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _pin_require_brief_checkout_off(monkeypatch):
    """REQUIRE_BRIEF_CHECKOUT defaults on (2026-11-16 rule); these briefs carry no target
    checkout, so the switch is pinned off per test to keep the checkout-less path."""
    from loom.config import reset_config
    monkeypatch.setenv("REQUIRE_BRIEF_CHECKOUT", "false")
    reset_config()


class _Recorder:
    """Model-transport stand-in: records every call so a test can assert the planner
    was (or was NOT) invoked, and returns a canned plan/verdict so planning proceeds
    when it IS reached."""

    def __init__(self):
        self.calls = 0

    def __call__(self, prompt):
        self.calls += 1
        if "PLAN_REVIEWER" in prompt["system_brief"]:
            return PlanReviewVerdict(approved=True).model_dump_json()
        spec = lambda t: IssueSpec(
            title=t, need="need text", complexity="standard", model_hint="opus",
            priority="high", labels=[], acceptance=["a1"], estimate_pts=1, scope_tag="s",
        )
        plan = ProgramPlan(
            brief=ProgramBrief(goal="g", config_answers={"program": "widget-program"}),
            issues=[spec("first issue"), spec("second issue")],
            edges=[(0, 1)],
        )
        return plan.model_dump_json()


def _brief_file(tmp_path, checkout, token):
    p = tmp_path / "brief.json"
    p.write_text(ProgramBrief(
        goal=f"Ship `{token}`",
        config_answers={"program": "widget-program", "checkout": str(checkout)},
    ).model_dump_json())
    return p


@pytest.fixture(autouse=True)
def _clean_config(monkeypatch):
    # PLANNING_CHECKOUT_FF_GUARD is default-on; the checkout here is a plain dir, so pin it off.
    monkeypatch.setenv("PLANNING_CHECKOUT_FF_GUARD", "false")
    reset_config()
    yield
    reset_config()


@pytest.fixture
def checkout(tmp_path):
    d = tmp_path / "checkout"
    d.mkdir()
    (d / "present.py").write_text("x = 1\n")
    return d


@pytest.fixture
def ledger(tmp_path):
    return EventLedger(tmp_path / "events.jsonl")


@pytest.mark.usefixtures("plane_board")
def test_knob_on_findings_refuses_before_planner(
    tmp_path, checkout, ledger, monkeypatch, capsys
):
    """Knob ON + a brief claim contradicting the checkout: planning is refused BEFORE
    the planner (transport never called), exit 1, the refusal quotes each claim +
    evidence, and grounding_preflight_refused carries the typed findings. SIMULATION
    scenario 5."""
    monkeypatch.setenv("GROUNDING_PREFLIGHT_REFUSE", "true")
    reset_config()
    rec = _Recorder()
    brief = _brief_file(tmp_path, checkout, "missing_widget.py")
    code = main(["run", "--brief", str(brief)], transport=rec, ledger=ledger)
    assert code == 1
    assert rec.calls == 0
    err = capsys.readouterr().err
    assert "missing_widget.py" in err
    assert "not found" in err
    rows = ledger.read()
    kinds = [r["kind"] for r in rows]
    assert event_grounding_preflight_refused in kinds
    assert event_grounding_preflight_findings_shadowed not in kinds
    refused = next(r for r in rows if r["kind"] == event_grounding_preflight_refused)
    fnd = refused["detail"]["findings"]
    assert fnd and fnd[0]["claim"] == "missing_widget.py"
    assert "evidence" in fnd[0]


@pytest.mark.usefixtures("plane_board")
def test_knob_off_findings_shadow_and_proceed(
    tmp_path, checkout, ledger, monkeypatch
):
    """Knob OFF + the same contradicting brief: NO refusal — the planner IS invoked and
    grounding_preflight_findings_shadowed fires (the no-silent-seam dark measurement).
    SIMULATION scenario 5."""
    monkeypatch.delenv("GROUNDING_PREFLIGHT_REFUSE", raising=False)
    reset_config()
    rec = _Recorder()
    brief = _brief_file(tmp_path, checkout, "missing_widget.py")
    code = main(["run", "--brief", str(brief), "--dry-run"],
                transport=rec, ledger=ledger)
    assert code == 0
    assert rec.calls >= 1
    kinds = [r["kind"] for r in ledger.read()]
    assert event_grounding_preflight_findings_shadowed in kinds
    assert event_grounding_preflight_refused not in kinds


@pytest.mark.usefixtures("plane_board")
def test_inertness_no_findings_knob_off_planner_invoked(
    tmp_path, checkout, ledger, monkeypatch
):
    """Regression-lock inertness: knob OFF + a grounded brief (claim present in the
    checkout) — the planner IS invoked, exit 0, and NO grounding event fires.
    SIMULATION scenario 5."""
    monkeypatch.delenv("GROUNDING_PREFLIGHT_REFUSE", raising=False)
    reset_config()
    rec = _Recorder()
    brief = _brief_file(tmp_path, checkout, "present.py")
    code = main(["run", "--brief", str(brief), "--dry-run"],
                transport=rec, ledger=ledger)
    assert code == 0
    assert rec.calls >= 1
    kinds = [r["kind"] for r in ledger.read()]
    assert event_grounding_preflight_refused not in kinds
    assert event_grounding_preflight_findings_shadowed not in kinds


@pytest.mark.usefixtures("plane_board")
def test_knob_on_no_findings_proceeds(tmp_path, checkout, ledger, monkeypatch):
    """Knob ON + a grounded brief: no findings, so no refusal — the planner IS invoked
    and exits 0 (the knob bites only on a non-empty findings list). SIMULATION
    scenario 5."""
    monkeypatch.setenv("GROUNDING_PREFLIGHT_REFUSE", "true")
    reset_config()
    rec = _Recorder()
    brief = _brief_file(tmp_path, checkout, "present.py")
    code = main(["run", "--brief", str(brief), "--dry-run"],
                transport=rec, ledger=ledger)
    assert code == 0
    assert rec.calls >= 1
    assert not [r for r in ledger.read()
                if r["kind"].startswith("grounding_preflight_")]


@pytest.mark.usefixtures("plane_board")
def test_no_checkout_knob_on_skips_grounding(tmp_path, ledger, monkeypatch):
    """Knob ON but config_answers has no 'checkout': grounding cannot run (nothing to
    ground against) — no cwd walk, no event, the planner IS invoked (byte-identical to
    the pre-wiring path). SIMULATION scenario 5."""
    monkeypatch.setenv("GROUNDING_PREFLIGHT_REFUSE", "true")
    reset_config()
    rec = _Recorder()
    p = tmp_path / "brief.json"
    p.write_text(ProgramBrief(
        goal="Ship `missing_widget.py`",
        config_answers={"program": "widget-program"},
    ).model_dump_json())
    code = main(["run", "--brief", str(p), "--dry-run"], transport=rec, ledger=ledger)
    assert code == 0
    assert rec.calls >= 1
    assert not [r for r in ledger.read()
                if r["kind"].startswith("grounding_preflight_")]
