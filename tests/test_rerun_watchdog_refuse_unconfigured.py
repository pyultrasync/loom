"""Hermetic unit tests for the B67 unconfigured-probe refusal.

SIMULATION E14 (resource/environment-pause + resume). build_bindings refuses
unset/blank PROBE_PROGRAM_ID / PROBE_BRIEF_PATH before any engine, brief read
or refire; rerun_watchdog.main turns the refusal into a clean verdict token.
No git, no network, no subprocess: every seam is injected or monkeypatched.
"""
from __future__ import annotations

import functools

import pytest

import loom.rerun_bindings as RB
import loom.rerun_watchdog as W
from loom import config as config_mod
from loom.core.events import EventLedger, event_rerun_watchdog_refused_unconfigured
from loom.storage import init_db, make_engine


@pytest.fixture
def probe_env(monkeypatch):
    def _set(program, brief):
        for name, value in (("PROBE_PROGRAM_ID", program), ("PROBE_BRIEF_PATH", brief)):
            if value is None:
                monkeypatch.delenv(name, raising=False)
            else:
                monkeypatch.setenv(name, value)
        monkeypatch.delenv("BATTERY_PROGRAM_ID", raising=False)
        monkeypatch.delenv("BATTERY_REPO_PATH", raising=False)
        config_mod.reset_config()

    yield _set
    config_mod.reset_config()


def _build(tmp_path, monkeypatch, calls, *, forbid_brief_read=True):
    engine = make_engine(f"sqlite:///{tmp_path}/t.db")
    init_db(engine)
    events = EventLedger(tmp_path / "events.jsonl")
    if forbid_brief_read:
        def _no_brief_read(_brief_path):
            raise AssertionError("brief read on the refusal path")

        monkeypatch.setattr(RB, "_brief_use_case_ids", _no_brief_read)

    def plan_main(argv):
        calls.append(argv)
        return 0

    return events, functools.partial(
        RB.build_bindings, engine=engine, events=events,
        plan_main=plan_main, head_sha=lambda: "sha",
    )


def _refusals(events):
    return [r for r in events.read()
            if r["kind"] == event_rerun_watchdog_refused_unconfigured]


@pytest.mark.unit
@pytest.mark.parametrize(("program", "brief", "expected"), [
    (None, "/tmp/b.json", ["PROBE_PROGRAM_ID"]),
    ("prog", None, ["PROBE_BRIEF_PATH"]),
    (None, None, ["PROBE_PROGRAM_ID", "PROBE_BRIEF_PATH"]),
    ("   ", "/tmp/b.json", ["PROBE_PROGRAM_ID"]),
    ("prog", "", ["PROBE_BRIEF_PATH"]),
])
def test_build_refuses_unconfigured(tmp_path, monkeypatch, probe_env,
                                    program, brief, expected):
    """SIMULATION E14 / B67: an unset or blank probe setting refuses with one
    typed event naming exactly the missing env vars, before any brief read or
    refire."""
    probe_env(program, brief)
    calls: list = []
    events, build = _build(tmp_path, monkeypatch, calls)
    with pytest.raises(RB.ProbeUnconfigured) as exc:
        build()
    assert exc.value.missing == expected
    refusals = _refusals(events)
    assert len(refusals) == 1
    assert refusals[0]["detail"]["missing"] == expected
    assert calls == []


@pytest.mark.unit
@pytest.mark.parametrize(("program", "brief"), [
    (None, "/tmp/b.json"),
    (None, None),
])
def test_main_refuses_without_raising(tmp_path, monkeypatch, capsys, probe_env,
                                      program, brief):
    """SIMULATION E14 / B67: main() catches the typed refusal, prints and returns
    the refused-unconfigured verdict, and never refires."""
    probe_env(program, brief)
    calls: list = []
    events, build = _build(tmp_path, monkeypatch, calls)
    monkeypatch.setattr(W, "load_env", lambda: None)
    monkeypatch.setattr(RB, "build_bindings", build)
    assert W.main() == W.REFUSED_UNCONFIGURED
    assert calls == []
    assert len(_refusals(events)) == 1
    assert "refused-unconfigured" in capsys.readouterr().out


@pytest.mark.unit
def test_configured_builds_bindings_no_refusal(tmp_path, monkeypatch, probe_env):
    """SIMULATION E14 / B67: with both probe settings present build_bindings
    returns WatchdogBindings and records no refusal event."""
    brief = tmp_path / "brief.json"
    brief.write_text("{}")
    probe_env("prog", str(brief))
    calls: list = []
    events, build = _build(tmp_path, monkeypatch, calls, forbid_brief_read=False)
    assert isinstance(build(), RB.WatchdogBindings)
    assert _refusals(events) == []
    assert calls == []
