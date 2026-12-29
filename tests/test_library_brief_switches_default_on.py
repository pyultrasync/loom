"""library-brief-switches-default-on: the four library-brief settings (WIRING_LIBRARY_TEST_CREDIT,
BATTERY_LIBRARY_TEST_BINDING, LIBRARY_SWITCH_PAIR_REFUSAL, LIBRARY_RED_OUTCOME_CLASS) resolve ON
when unset or blank and OFF for each explicit off word; with all four unset a library brief is
bound, credited and red-classified, and a non-library brief is byte-identical to all-four-off.
SIMULATION: library-brief-switches-default-on."""

from __future__ import annotations

import pytest

from loom.config import config, reset_config
from loom.core.events import (
    event_battery_library_outcome_classified,
    event_battery_library_test_bound,
)
from loom.plan.__main__ import _library_switch_pair_half
from loom.plan.contracts import ProgramBrief, UseCase
from tests import test_battery_library_test_binding as _binding
from tests import test_library_red_outcome_class as _red
from tests import test_wiring_library_test_credit as _credit

pytestmark = pytest.mark.unit

_SWITCHES = {
    "WIRING_LIBRARY_TEST_CREDIT": "wiring_library_test_credit",
    "BATTERY_LIBRARY_TEST_BINDING": "battery_library_test_binding",
    "LIBRARY_SWITCH_PAIR_REFUSAL": "library_switch_pair_refusal",
    "LIBRARY_RED_OUTCOME_CLASS": "library_red_outcome_class",
}
_OFF_WORDS = ("0", "false", "no", "off", "FALSE", " Off ")


def _all_unset(monkeypatch):
    for env in _SWITCHES:
        monkeypatch.delenv(env, raising=False)
    reset_config()


def _all_off(monkeypatch):
    for env in _SWITCHES:
        monkeypatch.setenv(env, "false")
    reset_config()


@pytest.fixture(autouse=True)
def _reset():
    reset_config()
    yield
    reset_config()


@pytest.mark.parametrize("env", sorted(_SWITCHES))
@pytest.mark.parametrize("raw", [None, "", "  ", "true", "1", "on"])
def test_switch_reads_on_unset_blank_or_on_word(monkeypatch, env, raw):
    """Unset, blank or an on word resolves ON. SIMULATION: library-brief-switches-default-on."""
    if raw is None:
        monkeypatch.delenv(env, raising=False)
    else:
        monkeypatch.setenv(env, raw)
    reset_config()
    assert getattr(config(), _SWITCHES[env]) is True


@pytest.mark.parametrize("env", sorted(_SWITCHES))
@pytest.mark.parametrize("raw", _OFF_WORDS)
def test_switch_reads_off_for_explicit_off_word(monkeypatch, env, raw):
    """Each explicit off word resolves OFF. SIMULATION: library-brief-switches-default-on."""
    monkeypatch.setenv(env, raw)
    reset_config()
    assert getattr(config(), _SWITCHES[env]) is False


def _pair_brief(library):
    uc = UseCase(id="uc1", actor="operator", scenario="do 1", expected_outcome="observable 1")
    return ProgramBrief(goal="g", use_cases=[uc], library_deliverable=library)


def test_all_unset_library_brief_is_a_matched_pair(monkeypatch):
    """All four unset: a library brief is never half-on (no refusal, no observation).
    SIMULATION: library-brief-switches-default-on."""
    _all_unset(monkeypatch)
    assert _library_switch_pair_half(_pair_brief(True)) is None
    assert _library_switch_pair_half(_pair_brief(False)) is None


def _author_env(monkeypatch):
    for knob in _binding._OFF_KNOBS:
        monkeypatch.setenv(knob, "false")


def test_all_unset_library_brief_tests_bound(tmp_path, monkeypatch):
    """All four unset: the battery author binds a library brief's scenario to pytest plus its
    selector. SIMULATION: library-brief-switches-default-on."""
    _author_env(monkeypatch)
    _all_unset(monkeypatch)
    _binding._greeter(tmp_path)
    prompts, events = [], []
    _binding._run(tmp_path, prompts, events, src=_binding._scenario_src(_binding._PYTEST_CHECK),
                  declared=["pytest tests/test_lib.py::test_x"])
    bound = [d for k, d in events if k == event_battery_library_test_bound]
    assert len(bound) == 1
    assert bound[0]["test_program"] == "pytest"
    assert bound[0]["selectors"] == ["tests/test_lib.py::test_x"]


def test_all_unset_non_library_author_prompt_unchanged(tmp_path, monkeypatch):
    """All four unset: a non-library brief's author prompt equals the pinned pre-flip hash and
    no battery_library_* event fires. SIMULATION: library-brief-switches-default-on."""
    _author_env(monkeypatch)
    _all_unset(monkeypatch)
    _binding._greeter(tmp_path)
    prompts, events = [], []
    _binding._run(tmp_path, prompts, events, library=False)
    assert _binding._hash(prompts[0]) == _binding._HASH_AUTHOR_BATTERY
    assert not [k for k, _ in events if k.startswith("battery_library_")]


def test_all_unset_library_brief_test_use_credited(tmp_path, monkeypatch):
    """All four unset: the wiring gate credits a library symbol a changed test calls.
    SIMULATION: library-brief-switches-default-on."""
    _all_unset(monkeypatch)
    r, got = _credit._run(tmp_path, _credit.CALL_USE)
    assert r is None
    assert got == [("loom/lib.py", "Widget", "tests/test_lib.py")]


def test_all_unset_non_library_wiring_same_as_all_off(tmp_path, monkeypatch):
    """All four unset: a non-library brief's wiring verdict equals all-four-off, no credit.
    SIMULATION: library-brief-switches-default-on."""
    _all_off(monkeypatch)
    off_r, off_got = _credit._run(tmp_path / "off", _credit.CALL_USE, decl=False)
    _all_unset(monkeypatch)
    r, got = _credit._run(tmp_path / "on", _credit.CALL_USE, decl=False)
    assert r == off_r
    assert r is not None
    assert got == off_got == []


def test_all_unset_library_red_row_carries_outcome_class(tmp_path, monkeypatch):
    """All four unset: a bound library scenario's red row and red evidence carry the class.
    SIMULATION: library-brief-switches-default-on."""
    _all_unset(monkeypatch)
    s = _red._BY_NAME["missing_node_id"]
    outcome, text, events, _att = _red._run(tmp_path, _red._src(False, s["exit_code"],
                                                                  s["output"]))
    assert outcome == "red"
    assert _red._last_row(text)["outcome_class"] == s["expected_class"]
    assert len(_red._of(events, event_battery_library_outcome_classified)) == 1


def test_all_unset_non_library_red_row_same_as_all_off(tmp_path, monkeypatch):
    """All four unset: an unbound program's red row equals all-four-off, never classified.
    SIMULATION: library-brief-switches-default-on."""
    s = _red._BY_NAME["missing_node_id"]
    src = _red._src(False, s["exit_code"], s["output"])
    _all_off(monkeypatch)
    _o1, off_text, _e1, _a1 = _red._run(tmp_path / "off", src, library_bound=False)
    _all_unset(monkeypatch)
    outcome, text, events, _att = _red._run(tmp_path / "on", src, library_bound=False)
    assert outcome == "red"
    assert text == off_text
    assert "outcome_class" not in _red._last_row(text)
    assert not _red._of(events, event_battery_library_outcome_classified)
