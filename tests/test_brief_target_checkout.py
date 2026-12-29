"""require-brief-target-checkout — the target checkout made a mandatory part of an
authored brief at `python -m loom.plan run` (loom/plan/__main__.py:main), dark behind
REQUIRE_BRIEF_CHECKOUT. Hermetic: a recording transport stands in for the planner
(transport never called == planner not invoked); events land on an injected tmp
EventLedger. SIMULATION nearest matrix row: scenario 5 (program-planner substrate).
"""

from __future__ import annotations

import pytest

from loom.config import config, reset_config
from loom.core.events import EventLedger, event_brief_missing_target_checkout
from loom.plan.__main__ import main
from loom.plan.contracts import (
    IssueSpec,
    PlanReviewVerdict,
    ProgramBrief,
    ProgramPlan,
)

pytestmark = pytest.mark.unit


class _Recorder:
    """Planner stand-in: records calls (assert invoked / not invoked) and returns a
    canned plan+approval so planning proceeds when reached."""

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


def _brief_file(tmp_path, config_answers):
    p = tmp_path / "brief.json"
    p.write_text(ProgramBrief(
        goal="Ship the widget",
        config_answers=config_answers,
    ).model_dump_json())
    return p


@pytest.mark.usefixtures("plane_board")
def test_knob_on_missing_checkout_refuses_before_planner(
    tmp_path, ledger, monkeypatch, capsys
):
    """Knob ON + a brief that OMITS config_answers['checkout']: REFUSED before the
    planner (transport never called), exit 1, the refusal names the missing target
    checkout, and brief_missing_target_checkout carries the typed reason. SIMULATION
    scenario 5."""
    monkeypatch.setenv("REQUIRE_BRIEF_CHECKOUT", "true")
    reset_config()
    rec = _Recorder()
    brief = _brief_file(tmp_path, {"program": "widget-program"})
    code = main(["run", "--brief", str(brief)], transport=rec, ledger=ledger)
    assert code == 1
    assert rec.calls == 0
    err = capsys.readouterr().err
    assert "checkout" in err
    kinds = [r["kind"] for r in ledger.read()]
    assert event_brief_missing_target_checkout in kinds


@pytest.mark.usefixtures("plane_board")
def test_knob_on_present_checkout_plans(tmp_path, checkout, ledger, monkeypatch):
    """Knob ON + a brief carrying a present target checkout: ACCEPTED — the planner IS
    invoked, exit 0, and no missing-checkout event fires (no regression to the
    checkout-present planning path). SIMULATION scenario 5."""
    monkeypatch.setenv("REQUIRE_BRIEF_CHECKOUT", "true")
    reset_config()
    rec = _Recorder()
    brief = _brief_file(tmp_path, {"program": "widget-program", "checkout": str(checkout)})
    code = main(["run", "--brief", str(brief), "--dry-run"],
                transport=rec, ledger=ledger)
    assert code == 0
    assert rec.calls >= 1
    assert event_brief_missing_target_checkout not in [r["kind"] for r in ledger.read()]


@pytest.mark.usefixtures("plane_board")
@pytest.mark.parametrize("raw", [None, "", "  "])
def test_default_on_unset_or_blank_refuses_missing_checkout(
    tmp_path, ledger, monkeypatch, capsys, raw
):
    """Default-on lock (the owner's 2026-11-16 on-by-default rule): REQUIRE_BRIEF_CHECKOUT
    unset or blank resolves ON, so a checkout-less brief is REFUSED before the planner
    (transport never called), exit 1, the refusal names the missing target checkout, and
    brief_missing_target_checkout fires. SIMULATION scenario 5."""
    if raw is None:
        monkeypatch.delenv("REQUIRE_BRIEF_CHECKOUT", raising=False)
    else:
        monkeypatch.setenv("REQUIRE_BRIEF_CHECKOUT", raw)
    reset_config()
    assert config().require_brief_checkout is True
    rec = _Recorder()
    brief = _brief_file(tmp_path, {"program": "widget-program"})
    code = main(["run", "--brief", str(brief), "--dry-run"],
                transport=rec, ledger=ledger)
    assert code == 1
    assert rec.calls == 0
    assert "checkout" in capsys.readouterr().err
    assert event_brief_missing_target_checkout in [r["kind"] for r in ledger.read()]


@pytest.mark.usefixtures("plane_board")
@pytest.mark.parametrize("raw", ["0", "false", "no", "off", "OFF", " False "])
def test_explicit_off_missing_checkout_plans(tmp_path, ledger, monkeypatch, raw):
    """Explicit-off lock: an explicit false/0/no/off (any case, surrounding whitespace)
    turns the switch OFF — byte-identical prior behavior: a checkout-less brief plans,
    the planner IS invoked, exit 0, and NO missing-checkout event fires. SIMULATION
    scenario 5."""
    monkeypatch.setenv("REQUIRE_BRIEF_CHECKOUT", raw)
    reset_config()
    assert config().require_brief_checkout is False
    rec = _Recorder()
    brief = _brief_file(tmp_path, {"program": "widget-program"})
    code = main(["run", "--brief", str(brief), "--dry-run"],
                transport=rec, ledger=ledger)
    assert code == 0
    assert rec.calls >= 1
    assert event_brief_missing_target_checkout not in [r["kind"] for r in ledger.read()]
