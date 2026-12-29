"""completion-attempt-blocks-self-deploy (COMPLETION_ATTEMPT_BLOCKS_RESTART, default-on):
a completion attempt still marked dispatched within the recency window counts as
active work for the self-deploy idle check AND the guarded `make deploy-restart`
(one shared predicate). SIMULATION R1."""

import json
from pathlib import Path

import pytest

import loom.config
from loom import liveness
from loom.config import reset_config
from loom.core import events
from loom.core.events import EventLedger
from loom.programs import completion_on_idle
from tests.test_liveness import COUNT, PULL, RESTART, FakeRun

pytestmark = pytest.mark.unit

_COMPLETION_KINDS = {
    events.event_self_deploy_completion_attempt_active,
    events.event_deploy_restart_refused_completion_attempt,
}


@pytest.fixture(autouse=True)
def _hermetic_env(monkeypatch):
    monkeypatch.setattr(loom.config, "load_dotenv", lambda: None)
    monkeypatch.delenv("COMPLETION_ATTEMPT_BLOCKS_RESTART", raising=False)
    monkeypatch.delenv("COMPLETION_ATTEMPT_ACTIVE_WINDOW_SEC", raising=False)
    reset_config()
    yield
    reset_config()


def _knob_on(monkeypatch):
    monkeypatch.setenv("COMPLETION_ATTEMPT_BLOCKS_RESTART", "true")
    reset_config()


def _knob_off(monkeypatch, raw="false"):
    monkeypatch.setenv("COMPLETION_ATTEMPT_BLOCKS_RESTART", raw)
    reset_config()


def _marker(state: Path, pid: str, outcome: str, ts: float | None) -> Path:
    path = state / "completion_attempts" / f"{pid}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"program_id": pid, "outcome": outcome}
    if ts is not None:
        payload["ts"] = ts
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _deploy(state: Path, ledger: EventLedger, now):
    run = FakeRun({tuple(COUNT): (0, "3\n")})
    verdict = liveness.self_deploy_check(
        run=run, active_runs=lambda: 0, http_ok=lambda: True, ledger=ledger,
        enabled=True, sleep=lambda d: None, monotonic=lambda: 0.0,
        state_dir=state, now=now)
    return verdict, run


def _kinds(ledger: EventLedger) -> list[str]:
    return [r["kind"] for r in ledger.read()]


def test_knob_on_fresh_attempt_blocks_both_paths(tmp_path, monkeypatch):
    """SIMULATION R1: a fresh dispatched attempt refuses the guarded restart and
    holds the self-deploy check at active, each with its one typed event."""
    _knob_on(monkeypatch)
    state = tmp_path / "state"
    _marker(state, "p1", "dispatched", 1000.0)
    now = lambda: 1060.0

    l1 = EventLedger(tmp_path / "guard.jsonl")
    reason = liveness.completion_guard_check(state_dir=state, ledger=l1, now=now)
    assert reason != "idle"
    assert "p1" in reason
    assert _kinds(l1) == [events.event_deploy_restart_refused_completion_attempt]

    l2 = EventLedger(tmp_path / "deploy.jsonl")
    verdict, run = _deploy(state, l2, now)
    assert verdict == liveness.SELF_DEPLOY_ACTIVE
    assert PULL not in run.calls
    assert RESTART not in run.calls
    records = l2.read()
    assert [r["kind"] for r in records] == [events.event_self_deploy_completion_attempt_active]
    assert records[0]["detail"]["attempts"][0]["program_id"] == "p1"


def test_knob_on_aged_attempt_does_not_block(tmp_path, monkeypatch):
    """SIMULATION R1: a dispatched marker at/after the 1800s default window never blocks."""
    _knob_on(monkeypatch)
    state = tmp_path / "state"
    _marker(state, "p1", "dispatched", 1000.0)
    now = lambda: 1000.0 + 1800

    assert liveness.completion_attempt_blocks(state, now=now) == []
    l1 = EventLedger(tmp_path / "guard.jsonl")
    assert liveness.completion_guard_check(state_dir=state, ledger=l1, now=now) == "idle"
    l2 = EventLedger(tmp_path / "deploy.jsonl")
    _verdict, run = _deploy(state, l2, now)
    assert RESTART in run.calls
    assert not _COMPLETION_KINDS & set(_kinds(l1) + _kinds(l2))


@pytest.mark.parametrize("raw", [None, "", "  "])
def test_knob_unset_or_blank_fresh_attempt_blocks_restart(tmp_path, monkeypatch, raw):
    """SIMULATION R1: default-on — with the switch unset or blank, a recorded fresh completion attempt blocks the restart."""
    if raw is not None:
        monkeypatch.setenv("COMPLETION_ATTEMPT_BLOCKS_RESTART", raw)
        reset_config()
    state = tmp_path / "state"
    _marker(state, "p1", "dispatched", 1000.0)
    now = lambda: 1060.0
    l1 = EventLedger(tmp_path / "guard.jsonl")
    assert liveness.completion_guard_check(state_dir=state, ledger=l1, now=now) != "idle"
    assert _kinds(l1) == [events.event_deploy_restart_refused_completion_attempt]
    l2 = EventLedger(tmp_path / "deploy.jsonl")
    verdict, run = _deploy(state, l2, now)
    assert verdict == liveness.SELF_DEPLOY_ACTIVE
    assert RESTART not in run.calls


def test_window_env_override(tmp_path, monkeypatch):
    """SIMULATION R1: COMPLETION_ATTEMPT_ACTIVE_WINDOW_SEC narrows the window."""
    monkeypatch.setenv("COMPLETION_ATTEMPT_BLOCKS_RESTART", "true")
    monkeypatch.setenv("COMPLETION_ATTEMPT_ACTIVE_WINDOW_SEC", "60")
    reset_config()
    state = tmp_path / "state"
    _marker(state, "p1", "dispatched", 1000.0)
    assert liveness.completion_attempt_blocks(state, now=lambda: 1120.0) == []


def test_knob_on_finished_outcome_does_not_block(tmp_path, monkeypatch):
    """SIMULATION R1: finished, unreadable and ts-less markers never count."""
    _knob_on(monkeypatch)
    state = tmp_path / "state"
    now = lambda: 1060.0
    _marker(state, "done", "proof_written", 1000.0)
    assert liveness.completion_attempt_blocks(state, now=now) == []
    (state / "completion_attempts" / "bad.json").write_text("{", encoding="utf-8")
    assert liveness.completion_attempt_blocks(state, now=now) == []
    _marker(state, "nots", "dispatched", None)
    assert liveness.completion_attempt_blocks(state, now=now) == []


@pytest.mark.parametrize("raw", ["false", "0", "no", "off", " OFF "])
def test_knob_off_is_inert_regression_lock(tmp_path, monkeypatch, raw):
    """SIMULATION R1: an explicit off value -> a fresh dispatched marker changes nothing (the earlier behaviour: the restart goes ahead)."""
    _knob_off(monkeypatch, raw)
    state = tmp_path / "state"
    _marker(state, "p1", "dispatched", 1000.0)
    now = lambda: 1060.0

    assert liveness.completion_attempt_blocks(state, now=now) == []
    l1 = EventLedger(tmp_path / "guard.jsonl")
    assert liveness.completion_guard_check(state_dir=state, ledger=l1, now=now) == "idle"
    assert l1.read() == []
    l2 = EventLedger(tmp_path / "deploy.jsonl")
    _verdict, run = _deploy(state, l2, now)
    assert RESTART in run.calls
    assert not _COMPLETION_KINDS & set(_kinds(l2))


def test_cli_completion_guard_prints_idle_when_off(capsys, monkeypatch):
    """SIMULATION R1: the Makefile's CLI prints exactly 'idle' with the knob off."""
    _knob_off(monkeypatch)
    assert liveness.main(["completion-guard"]) == 0
    assert capsys.readouterr().out.strip() == "idle"


def test_marker_literals_match_completion_worker(tmp_path):
    """SIMULATION R1: liveness's local marker literals stay equal to the worker's."""
    assert liveness.COMPLETION_ATTEMPT_DISPATCHED == completion_on_idle.DISPATCHED
    assert (completion_on_idle.attempt_path(tmp_path, "x").parent.name
            == liveness.COMPLETION_ATTEMPTS_DIR)


def test_makefile_guarded_restart_calls_shared_predicate():
    """SIMULATION R1: the guarded restart recipe calls the shared completion-guard
    predicate before kickstarting the server."""
    text = (Path(__file__).resolve().parents[1] / "Makefile").read_text(encoding="utf-8")
    start = text.rindex("\n_deploy-restart-locked:")
    end = text.index("launchctl kickstart", start)
    assert "uv run python -m loom.liveness completion-guard" in text[start:end]
