"""LIBRARY_RED_OUTCOME_CLASS: a bound library scenario's RED row, the red event evidence,
one typed battery_library_outcome_classified and the battery-red hold reason carry the
outcome class; switch off is byte-identical. SIMULATION P-EXEC."""

from __future__ import annotations

import json
from contextlib import contextmanager
from pathlib import Path

import pytest

from loom.battery.__main__ import run_program
from loom.battery.scenario import (
    OUTCOME_NO_TESTS_COLLECTED,
    OUTCOME_SELECTED_TEST_MISSING,
    OUTCOME_TEST_FAILED,
    OUTCOME_UNCLASSIFIED,
    ScenarioResult,
    classify_library_outcome,
)
from loom.config import reset_config
from loom.core.events import (
    EventLedger,
    event_battery_library_outcome_classified,
    event_program_completion_battery_red,
)
from loom.plan.idle_advance import _battery_red_hold_parts
from loom.programs.completion_on_idle import _run_worker, read_attempt
from loom.rerun_bindings import _coerce_prior_row

pytestmark = pytest.mark.unit

_FIXTURES = Path(__file__).parent / "fixtures"
SAMPLES = json.loads(
    (_FIXTURES / "library_red_outcome_samples.json").read_text(encoding="utf-8"))["samples"]
_BY_NAME = {s["name"]: s for s in SAMPLES}


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("BATTERY_LIBRARY_TEST_BINDING", "true")
    monkeypatch.setenv("PROGRAM_BATTERY_RED_HOLD", "true")
    monkeypatch.delenv("LIBRARY_RED_OUTCOME_CLASS", raising=False)
    reset_config()
    yield
    reset_config()


def _switch(monkeypatch, on: bool):
    monkeypatch.setenv("LIBRARY_RED_OUTCOME_CLASS", "true" if on else "false")
    reset_config()


def _src(passed: bool, exit_code, output: str) -> str:
    return ("from loom.battery.scenario import Scenario, ScenarioOutcome\n"
            "SCENARIO = Scenario(program_id='p', scenario_id='s1', theme='t', "
            f"check=lambda p: ScenarioOutcome(passed={passed!r}, exit_code={exit_code!r}, "
            f"output={output!r}))\n")


def _run(tmp: Path, source: str, library_bound: bool = True):
    """Drive the REAL completion worker with the real run_program over one scenario."""
    root = tmp / "battery"
    (root / "bat").mkdir(parents=True)
    (root / "bat" / "scenario_01_s1.py").write_text(source, encoding="utf-8")
    co = tmp / "co"
    co.mkdir()

    @contextmanager
    def _checkout(_repo_url, _user_id):
        yield co

    ledger = EventLedger(tmp / "events.jsonl")
    state = tmp / "state"
    outcome = _run_worker(
        ledger=ledger, pid="p", name="bat", repo_url="/r", user_id="u",
        declared=["s1"], state_dir=state, proof_dir=tmp / "proofs",
        battery_root=root, checkout=_checkout, run_battery=run_program,
        head_sha=lambda _p: "sha1", now=lambda: 0.0, library_bound=library_bound)
    text = (root / "bat" / "red_status.jsonl").read_text(encoding="utf-8")
    return outcome, text, ledger.read(), read_attempt(state, "p")


def _last_row(text: str) -> dict:
    return json.loads([ln for ln in text.splitlines() if ln.strip()][-1])


def _of(events, kind):
    return [e for e in events if e["kind"] == kind]


@pytest.mark.parametrize("sample", SAMPLES, ids=[s["name"] for s in SAMPLES])
def test_classifier_matches_captured_pytest_output(sample):
    """Each captured real pytest run classifies to its pinned class. SIMULATION P-EXEC."""
    assert classify_library_outcome(sample["exit_code"], sample["output"]) == \
        sample["expected_class"]


def test_named_classes_each_have_a_captured_sample():
    """Every named class is pinned by at least one real capture. SIMULATION P-EXEC."""
    assert {s["expected_class"] for s in SAMPLES} >= {
        OUTCOME_SELECTED_TEST_MISSING, OUTCOME_NO_TESTS_COLLECTED, OUTCOME_TEST_FAILED}


@pytest.mark.parametrize(("code", "output"), [
    (None, ""), (None, "1 failed in 0.1s"), (2, "Interrupted"), (3, ""), (1, ""),
])
def test_absent_or_unknown_exit_code_is_unclassified(code, output):
    """Absent code, unknown code or unmatched shape is unclassified. SIMULATION P-EXEC."""
    assert classify_library_outcome(code, output) == OUTCOME_UNCLASSIFIED


@pytest.mark.parametrize("name", ["missing_node_id", "empty_collection", "test_failed",
                                  "usage_error"])
def test_switch_on_red_row_and_event_carry_class(tmp_path, monkeypatch, name):
    """Switch on: the row, red evidence and one classified event carry the class.
    SIMULATION P-EXEC."""
    _switch(monkeypatch, True)
    s = _BY_NAME[name]
    outcome, text, events, _att = _run(tmp_path, _src(False, s["exit_code"], s["output"]))
    assert outcome == "red"
    row = _last_row(text)
    assert row["outcome_class"] == s["expected_class"]
    assert row["exit_code"] == s["exit_code"]
    reds = _of(events, event_program_completion_battery_red)
    assert len(reds) == 1
    assert reds[0]["detail"]["evidence"]["s1"]["outcome_class"] == s["expected_class"]
    classified = _of(events, event_battery_library_outcome_classified)
    assert len(classified) == 1
    assert classified[0]["detail"]["classes"] == {
        "s1": {"outcome_class": s["expected_class"], "exit_code": s["exit_code"]}}


def test_switch_on_absent_exit_code_is_unclassified_and_kept_absent(tmp_path, monkeypatch):
    """No exit code: unclassified, the row keeps exit_code absent. SIMULATION P-EXEC."""
    _switch(monkeypatch, True)
    outcome, text, events, _att = _run(tmp_path, _src(False, None, ""))
    assert outcome == "red"
    row = _last_row(text)
    assert row["outcome_class"] == OUTCOME_UNCLASSIFIED
    assert "exit_code" not in row
    reds = _of(events, event_program_completion_battery_red)
    assert reds[0]["detail"]["evidence"]["s1"] == {
        "exit_code": None, "output": "", "outcome_class": OUTCOME_UNCLASSIFIED}


def test_switch_on_green_row_byte_identical(tmp_path, monkeypatch):
    """A green row is never classified: switch on == switch off. SIMULATION P-EXEC."""
    _switch(monkeypatch, True)
    _o1, on_text, _e1, _a1 = _run(tmp_path / "on", _src(True, 0, "ok"))
    _switch(monkeypatch, False)
    _o2, off_text, _e2, _a2 = _run(tmp_path / "off", _src(True, 0, "ok"))
    assert on_text == off_text
    assert "outcome_class" not in on_text


def test_switch_on_not_library_bound_never_classified(tmp_path, monkeypatch):
    """An unbound program's red row is never classified. SIMULATION P-EXEC."""
    _switch(monkeypatch, True)
    s = _BY_NAME["missing_node_id"]
    outcome, text, events, _att = _run(
        tmp_path, _src(False, s["exit_code"], s["output"]), library_bound=False)
    assert outcome == "red"
    assert "outcome_class" not in _last_row(text)
    assert not _of(events, event_battery_library_outcome_classified)


def test_switch_off_row_and_red_event_byte_identical(tmp_path, monkeypatch):
    """Regression lock: switch off, library_bound True == False for row, red event and
    attempt marker; no classified event. SIMULATION P-EXEC."""
    _switch(monkeypatch, False)
    s = _BY_NAME["missing_node_id"]
    src = _src(False, s["exit_code"], s["output"])
    _o1, bound_text, bound_events, bound_att = _run(tmp_path / "b", src, library_bound=True)
    _o2, free_text, free_events, free_att = _run(tmp_path / "f", src, library_bound=False)
    assert bound_text == free_text
    assert (_of(bound_events, event_program_completion_battery_red)[0]["detail"]
            == _of(free_events, event_program_completion_battery_red)[0]["detail"])
    assert not _of(bound_events, event_battery_library_outcome_classified)
    assert ({k: v for k, v in bound_att.items() if k != "ts"}
            == {k: v for k, v in free_att.items() if k != "ts"})


def _att(code, output, cls=None):
    ev = {"exit_code": code, "output": output}
    if cls is not None:
        ev["outcome_class"] = cls
    return {"outcome": "red", "red": ["s1"], "evidence": {"s1": ev}, "battery": "bat",
            "sha": "sha1"}


def test_switch_on_hold_reason_differs_per_class(monkeypatch):
    """Switch on: each class yields a distinct hold reason naming it. SIMULATION P-EXEC."""
    _switch(monkeypatch, True)
    cases = [(OUTCOME_SELECTED_TEST_MISSING, 4), (OUTCOME_NO_TESTS_COLLECTED, 5),
             (OUTCOME_TEST_FAILED, 1), (OUTCOME_UNCLASSIFIED, 4)]
    reasons = {}
    for cls, code in cases:
        reason = _battery_red_hold_parts(_att(code, "out", cls))[0]
        assert "s1 [" + cls in reason
        reasons[cls] = reason
    assert len(set(reasons.values())) == 4
    assert "[unclassified exit_code=4]" in reasons[OUTCOME_UNCLASSIFIED]
    assert (_battery_red_hold_parts(_att(None, "", OUTCOME_UNCLASSIFIED))[0]
            == "battery_red: red s1; output: s1 [unclassified exit_code=absent]: (empty)")


def test_switch_off_hold_reason_byte_identical(monkeypatch):
    """Regression lock: switch off ignores a carried class. SIMULATION P-EXEC."""
    _switch(monkeypatch, False)
    reason, red, output, empty = _battery_red_hold_parts(
        _att(1, "x" * 200, OUTCOME_TEST_FAILED))
    assert reason == "battery_red: red s1; output: s1: " + "x" * 120
    assert (red, output, empty) == (["s1"], {"s1": "x" * 200}, False)


def test_older_rows_and_attempts_still_load(monkeypatch):
    """Pre-change rows and attempts load with no class. SIMULATION P-EXEC."""
    _switch(monkeypatch, True)
    versioned = json.dumps({"program_id": "p", "scenario_id": "s1", "theme": "t",
                            "status": "red", "detail": "d", "exit_code": 1, "output": "o",
                            "schema_version": 1})
    assert ScenarioResult.model_validate_json(versioned).outcome_class is None
    legacy = (_FIXTURES / "legacy_red_status_row.jsonl").read_text(
        encoding="utf-8").splitlines()[0]
    assert _coerce_prior_row(legacy).outcome_class is None
    assert (_battery_red_hold_parts(_att(1, "o"))[0]
            == "battery_red: red s1; output: s1: o")
