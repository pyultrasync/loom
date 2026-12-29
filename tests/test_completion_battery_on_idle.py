"""Hermetic tests for program-completion-battery-on-idle: with COMPLETION_BATTERY_ON_IDLE
on, the idle tick dispatches ONE off-loop acceptance-battery attempt per finished
program (durable marker under <state>/completion_attempts/), writes the completion
proof on all-green, records a typed red / run_failed / no_battery / skipped outcome
otherwise, and never re-runs. Knob off is inert.

SIMULATION program-execution matrix: P-EXEC (finished program -> battery -> proof)."""
from __future__ import annotations

import functools
from contextlib import contextmanager

import pytest
from sqlmodel import Session as DBSession

import loom.plan.idle_advance as idle
from loom.battery.scenario import ScenarioResult
from loom.config import reset_config
from loom.core.events import (
    EventLedger,
    event_program_completion_battery_failed,
    event_program_completion_battery_no_battery,
    event_program_completion_battery_red,
    event_program_completion_battery_skipped,
    event_program_completion_proof_written,
    event_program_idle_tick,
    event_program_stalled,
)
from loom.park_checkout import ParkCheckoutTransportError
from loom.plan.contracts import ProgramBrief, UseCase
from loom.plan.edges import set_program_source, upsert_program_node
from loom.plan.executor import ExecutionResult
from loom.programs.completion_on_idle import maybe_dispatch_completion, read_attempt
from loom.storage import RunStatus, init_db, make_engine

pytestmark = pytest.mark.unit

_REPO = "https://github.com/o/r"
_PID = "prog-done"

# completion-battery-env-isolation: the idle-pass switches the battery path consults. Each
# battery module pins them off before every test (autouse fixtures run before requested
# ones), so an exported server .env cannot flip an outcome; a test that needs one on sets
# it afterwards through its own monkeypatch.
IDLE_SWITCHES = ("PROGRAM_ADVANCE_NONBLOCKING", "PROGRAM_BATTERY_RED_HOLD",
                 "RED_HOLD_MAIN_MOVED_NOTICE", "RED_HOLD_RECHECK_ON_MAIN_MOVE")


def pin_idle_switches(monkeypatch) -> None:
    for name in IDLE_SWITCHES:
        monkeypatch.setenv(name, "false")
    reset_config()


@pytest.fixture(autouse=True)
def _pinned_idle_switches(monkeypatch):
    pin_idle_switches(monkeypatch)


class _Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def sleep(self, d: float) -> None:
        self.t += d


class _Harness:
    """Seeded program + every injected seam (spawn/checkout/battery/sha/clock)."""

    def __init__(self, tmp_path, monkeypatch, *, statuses=(RunStatus.done.value,),
                 battery=True, status="green"):
        monkeypatch.setenv("LOOM_HOME", str(tmp_path / "home"))
        monkeypatch.setenv("LOOM_PROGRAM_LEASE_DIR", str(tmp_path / "leases"))
        monkeypatch.setenv("GRAPH_CHECKPOINT_PATH",
                           str(tmp_path / "state" / "checkpoints.sqlite"))
        monkeypatch.setattr("loom.programs.program_evidence.default_battery_root",
                            lambda: tmp_path / "battery")
        reset_config()
        self.tmp = tmp_path
        self.state_dir = tmp_path / "state"
        self.proof_dir = tmp_path / "proofs"
        self.battery_root = tmp_path / "battery"
        if battery:
            (self.battery_root / "bat").mkdir(parents=True)
            (self.battery_root / "bat" / "scenario_01.py").write_text("# stub\n")
        self.engine = make_engine(f"sqlite:///{tmp_path}/loom.db")
        init_db(self.engine)
        brief = ProgramBrief(goal="g", config_answers={"program": "bat", "user_id": "u"},
                             use_cases=[UseCase(id="uc-1", actor="a", scenario="s",
                                                expected_outcome="o")])
        with DBSession(self.engine) as s:
            set_program_source(s, program_id=_PID, repo=_REPO,
                               brief_json=brief.model_dump_json())
            for i, st in enumerate(statuses):
                upsert_program_node(s, program_id=_PID, issue_id=f"I{i}", need="n",
                                    status=st, pr_url="")
        monkeypatch.setattr(idle, "program_tick_drive",
                            lambda *a, **k: ExecutionResult(program_id=_PID, launched=[]))
        self.ledger = EventLedger(tmp_path / "events.jsonl")
        self.spawned: list = []
        self.checkouts = 0
        self.battery_calls = 0
        self.clock = _Clock()
        self.status = status
        self.checkout_exc: Exception | None = None

    @contextmanager
    def checkout(self, repo_url, user_id):
        self.checkouts += 1
        if self.checkout_exc is not None:
            raise self.checkout_exc
        yield self.tmp / "co"

    def run_battery(self, name, repo, *, battery_root):
        self.battery_calls += 1
        self.clock.sleep(10_000)
        detail = "failed" if self.status == "red" else ""
        return [ScenarioResult(program_id=name, scenario_id="uc-1", theme="t",
                               status=self.status, detail=detail)]

    def step(self):
        return functools.partial(
            maybe_dispatch_completion, state_dir=self.state_dir, proof_dir=self.proof_dir,
            battery_root=self.battery_root, spawn=lambda n, fn: self.spawned.append((n, fn)),
            checkout=self.checkout, run_battery=self.run_battery,
            head_sha=lambda p: "sha1", now=lambda: 1_790_000_000.0)

    def advance(self, ledger=None, completion_step="default"):
        step = self.step() if completion_step == "default" else completion_step
        idle.advance_idle_programs(self.engine, runner=None, plane=object(),
                                   ledger=ledger or self.ledger,
                                   launch_factory=lambda *a, **k: (lambda *a2, **k2: None),
                                   completion_step=step)

    def kinds(self, kind, ledger=None):
        return [e for e in (ledger or self.ledger).read() if e["kind"] == kind]

    def proofs(self):
        return sorted(self.proof_dir.glob(f"PROOF-{_PID}-*.md")) if self.proof_dir.exists() \
            else []


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setenv("COMPLETION_BATTERY_ON_IDLE", "true")


def _green_run(h):
    h.advance()
    assert len(h.spawned) == 1
    h.spawned[0][1]()


def test_green_battery_runs_once_and_writes_proof(tmp_path, monkeypatch, on):
    """P-EXEC: a finished program dispatches off-loop (the tick never runs the battery
    inline), and the worker writes exactly one proof + one proof_written event."""
    h = _Harness(tmp_path, monkeypatch)
    h.advance()
    assert len(h.spawned) == 1
    assert h.battery_calls == 0 and h.clock.t == 0
    assert read_attempt(h.state_dir, _PID)["outcome"] == "dispatched"
    h.spawned[0][1]()
    assert h.battery_calls == 1 and h.checkouts == 1 and h.clock.t == 10_000
    assert len(h.proofs()) == 1
    assert read_attempt(h.state_dir, _PID)["outcome"] == "proof_written"
    written = h.kinds(event_program_completion_proof_written)
    assert len(written) == 1 and written[0]["detail"]["sha"] == "sha1"


def test_next_tick_does_not_rerun(tmp_path, monkeypatch, on):
    """P-EXEC: once attempted, the next tick spawns nothing and emits no new event."""
    h = _Harness(tmp_path, monkeypatch)
    _green_run(h)
    h.advance()
    assert len(h.spawned) == 1 and h.battery_calls == 1
    assert len(h.proofs()) == 1
    assert len(h.kinds(event_program_completion_proof_written)) == 1


def test_marker_survives_restart(tmp_path, monkeypatch, on):
    """P-EXEC: the dispatched marker is a durable file — a fresh config + ledger (a
    restart) never re-dispatches an interrupted attempt."""
    h = _Harness(tmp_path, monkeypatch)
    h.advance()
    assert len(h.spawned) == 1
    reset_config()
    h.advance(ledger=EventLedger(tmp_path / "events2.jsonl"))
    assert len(h.spawned) == 1


def test_red_battery_records_typed_outcome(tmp_path, monkeypatch, on):
    """P-EXEC: a red scenario records one typed red event, no proof, and blocks re-runs."""
    h = _Harness(tmp_path, monkeypatch, status="red")
    _green_run(h)
    red = h.kinds(event_program_completion_battery_red)
    assert len(red) == 1
    assert red[0]["detail"]["program_id"] == _PID and red[0]["detail"]["red"] == ["uc-1"]
    assert h.proofs() == []
    assert read_attempt(h.state_dir, _PID)["outcome"] == "red"
    h.advance()
    assert len(h.spawned) == 1


def test_no_battery_program_records_typed_outcome(tmp_path, monkeypatch, on):
    """P-EXEC: declared use_cases but no battery scenarios -> typed no_battery, once."""
    h = _Harness(tmp_path, monkeypatch, battery=False)
    h.advance()
    assert h.spawned == []
    nb = h.kinds(event_program_completion_battery_no_battery)
    assert len(nb) == 1 and nb[0]["detail"]["reason"] == "no-scenarios"
    assert nb[0]["detail"]["declared_use_cases"] == ["uc-1"]
    assert h.proofs() == []
    h.advance()
    assert len(h.kinds(event_program_completion_battery_no_battery)) == 1


def test_checkout_failure_is_environment(tmp_path, monkeypatch, on):
    """P-EXEC: a checkout transport failure is classified ENVIRONMENT by type."""
    h = _Harness(tmp_path, monkeypatch)
    h.checkout_exc = ParkCheckoutTransportError("transport down")
    _green_run(h)
    failed = h.kinds(event_program_completion_battery_failed)
    assert len(failed) == 1
    assert failed[0]["detail"]["stage"] == "checkout"
    assert failed[0]["detail"]["failure_class"] == "environment"
    assert h.proofs() == [] and h.battery_calls == 0
    assert read_attempt(h.state_dir, _PID)["outcome"] == "run_failed"


def test_probe_program_is_skipped(tmp_path, monkeypatch, on):
    """P-EXEC: the probe program is owned by the rerun watchdog — typed skip, no spawn."""
    monkeypatch.setenv("PROBE_PROGRAM_ID", _PID)
    h = _Harness(tmp_path, monkeypatch)
    h.advance()
    assert h.spawned == []
    skipped = h.kinds(event_program_completion_battery_skipped)
    assert len(skipped) == 1 and skipped[0]["detail"]["reason"] == "probe-program-owned"


def test_knob_unset_runs_battery_on_idle(tmp_path, monkeypatch):
    """P-EXEC default-on: knob unset -> the idle tick dispatches the completion battery
    once and the worker writes the proof (completion-battery-on-idle-default-on)."""
    monkeypatch.delenv("COMPLETION_BATTERY_ON_IDLE", raising=False)
    h = _Harness(tmp_path, monkeypatch)
    _green_run(h)
    assert len(h.proofs()) == 1
    assert read_attempt(h.state_dir, _PID)["outcome"] == "proof_written"
    assert len(h.kinds(event_program_completion_proof_written)) == 1


def test_switch_default_on(monkeypatch):
    """P-EXEC default-on reader: unset or blank reads on; only an explicit off word
    reads off; no longer an off-by-default switch."""
    from loom import switch_registry
    from loom.bool_settings import unrecognized_bool_settings
    from loom.config import config
    monkeypatch.delenv("COMPLETION_BATTERY_ON_IDLE", raising=False)
    reset_config()
    assert config().completion_battery_on_idle is True
    monkeypatch.setenv("COMPLETION_BATTERY_ON_IDLE", "")
    reset_config()
    assert config().completion_battery_on_idle is True
    for word in ("false", "0", "no", "off", " OFF "):
        monkeypatch.setenv("COMPLETION_BATTERY_ON_IDLE", word)
        reset_config()
        assert config().completion_battery_on_idle is False, word
    assert unrecognized_bool_settings({"COMPLETION_BATTERY_ON_IDLE": "off"}) == []
    assert "COMPLETION_BATTERY_ON_IDLE" not in switch_registry.SWITCH_REGISTRY


def test_knob_off_is_inert(tmp_path, monkeypatch):
    """P-EXEC regression lock: knob explicitly off -> the completion step is never called (spy and
    default), no attempts dir, no proof, ledger kinds only idle_tick/stalled."""
    monkeypatch.setenv("COMPLETION_BATTERY_ON_IDLE", "false")
    h = _Harness(tmp_path, monkeypatch)
    calls: list = []
    h.advance(completion_step=lambda *a, **k: calls.append((a, k)))
    h.advance(completion_step=None)
    assert calls == []
    assert not (h.state_dir / "completion_attempts").exists()
    assert {e["kind"] for e in h.ledger.read()} <= {event_program_idle_tick,
                                                     event_program_stalled}
    assert h.proofs() == []


def test_unfinished_program_not_dispatched(tmp_path, monkeypatch, on):
    """P-EXEC: a program with a running node is not finished — no spawn, no marker."""
    h = _Harness(tmp_path, monkeypatch,
                 statuses=(RunStatus.done.value, RunStatus.running.value))
    h.advance()
    with DBSession(h.engine) as s:
        from loom.plan.edges import get_program_source
        source = get_program_source(s, _PID)
    assert h.step()(h.engine, source, ledger=h.ledger) is None
    assert h.spawned == []
    assert read_attempt(h.state_dir, _PID) is None
