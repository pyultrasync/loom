"""Hermetic tests for signature-aware auto-requeue decline (reconciler pass (g)).

SIMULATION E13: with REQUEUE_SIGNATURE_DECLINE on, a failed run whose latest
failure signature matches the run's PREVIOUS failure signature is declined
(no requeue, typed event); a differing signature still retries; the knob off is
byte-identical to today.
"""
import pytest
from sqlmodel import Session

from loom.config import reset_config
from loom.core import reconciler
from loom.core.events import EventLedger
from loom.ledger_summary import RUN_FAILURE_KIND
from loom.runner import Runner
from loom.server.runs import GRAPH_RUN_ARGV
from loom.storage import Run, RunStatus, init_db, make_engine
from tests.conftest import FakeClock
from tests.fakes.plane import FakePlane

pytestmark = pytest.mark.unit

_RULE_A = "isinstance:transport-resource-network-budget"
_RULE_B = "git-error:default"


class FakeProc:
    def __init__(self, pid=4242):
        self.pid = pid

    def poll(self):
        return None


class FakeSpawn:
    def __init__(self):
        self.calls = []

    def __call__(self, argv):
        self.calls.append(argv)
        return FakeProc()


def _make_engine(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    return engine


def _make_runner(spawn, clock):
    return Runner(per_user_max_parallel=4, max_parallel_agents=8, spawn=spawn,
                  killpg=lambda pgid, sig: None, sleep=clock.sleep,
                  monotonic=clock.monotonic)


def _insert(engine, run_id, **fields):
    with Session(engine) as session:
        session.add(Run(run_id=run_id, user_id="u", status=RunStatus.failed, **fields))
        session.commit()


def _get(engine, run_id):
    with Session(engine) as session:
        return session.get(Run, run_id)


def _seed_state(tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(state / "checkpoints.sqlite"))
    monkeypatch.setenv("REQUEUE_MAX_ATTEMPTS", "3")
    monkeypatch.setenv("REQUEUE_COOLDOWN_SEC", "600")
    return state


def _append_failure(state, run_id, *, failure_class, stage, rule):
    EventLedger(state / "events.jsonl").append(
        kind=RUN_FAILURE_KIND, run_id=run_id,
        detail={"failure_class": failure_class, "stage": stage,
                "classifying_rule": rule})


def _tick_escalating(engine, runner, clock_t, ledger):
    reconciler.tick(engine, runner, FakePlane(), now=lambda: clock_t,
                    wall_now=lambda: clock_t, refs_for=lambda rid: [],
                    attention_ledger=ledger, now_fn=lambda: "2026-12-13T00:00:00")


def _tick(engine, runner, clock_t):
    reconciler.tick(engine, runner, FakePlane(), now=lambda: clock_t,
                    wall_now=lambda: clock_t, refs_for=lambda rid: [])


def test_reader_default_on_unset_blank_explicit_on_off(monkeypatch):
    """SIMULATION E13: REQUEUE_SIGNATURE_DECLINE is default-on — unset or blank
    reads on, explicit true reads on, explicit false/0/no/off reads off."""
    from loom.config import config, reset_config
    monkeypatch.delenv("REQUEUE_SIGNATURE_DECLINE", raising=False)
    reset_config()
    assert config().requeue_signature_decline is True
    monkeypatch.setenv("REQUEUE_SIGNATURE_DECLINE", "")
    reset_config()
    assert config().requeue_signature_decline is True
    monkeypatch.setenv("REQUEUE_SIGNATURE_DECLINE", "true")
    reset_config()
    assert config().requeue_signature_decline is True
    for v in ("false", "0", "no", "off", " OFF "):
        monkeypatch.setenv("REQUEUE_SIGNATURE_DECLINE", v)
        reset_config()
        assert config().requeue_signature_decline is False, v
    reset_config()


def test_unset_same_signature_declines_once_escalates_once(tmp_path, monkeypatch):
    """SIMULATION E13: knob default-on (unset) + repeated signature -> declined
    ONCE across three passes: no submit, status failed, attempts unchanged, one
    typed decline event, one operator escalation."""
    from loom.config import reset_config
    from loom.core.attention import AttentionLedger
    state = _seed_state(tmp_path, monkeypatch)
    monkeypatch.delenv("REQUEUE_SIGNATURE_DECLINE", raising=False)
    reset_config()
    engine = _make_engine(tmp_path)
    _insert(engine, "r5", failure_class="transient", attempts=1, updated_ts=0.0)
    _append_failure(state, "r5", failure_class="transient", stage="wave_execute", rule=_RULE_A)
    _append_failure(state, "r5", failure_class="transient", stage="wave_execute", rule=_RULE_A)
    spawn = FakeSpawn(); clock = FakeClock(); runner = _make_runner(spawn, clock)
    ledger = AttentionLedger()
    for t in (700.0, 1400.0, 2100.0):
        _tick_escalating(engine, runner, t, ledger)
    assert spawn.calls == []
    row = _get(engine, "r5")
    assert row.status == RunStatus.failed
    assert row.attempts == 1
    events = EventLedger(state / "events.jsonl").read()
    declines = [e for e in events if e["kind"] == "requeue_declined_repeat_signature"
                and e.get("run_id") == "r5"]
    assert len(declines) == 1
    assert len(ledger.records) == 1
    assert ledger.records[0].run_id == "r5"
    assert _RULE_A in ledger.records[0].evidence
    reset_config()


def test_unset_differing_signature_requeues_no_escalation(tmp_path, monkeypatch):
    """SIMULATION E13: knob default-on (unset) + differing signatures -> still
    requeued, no decline event, no escalation."""
    from loom.config import reset_config
    from loom.core.attention import AttentionLedger
    state = _seed_state(tmp_path, monkeypatch)
    monkeypatch.delenv("REQUEUE_SIGNATURE_DECLINE", raising=False)
    reset_config()
    engine = _make_engine(tmp_path)
    _insert(engine, "r6", failure_class="transient", attempts=1, updated_ts=0.0)
    _append_failure(state, "r6", failure_class="transient", stage="wave_execute", rule=_RULE_B)
    _append_failure(state, "r6", failure_class="transient", stage="wave_execute", rule=_RULE_A)
    spawn = FakeSpawn(); clock = FakeClock(); runner = _make_runner(spawn, clock)
    ledger = AttentionLedger()
    _tick_escalating(engine, runner, 700.0, ledger)
    assert spawn.calls == [GRAPH_RUN_ARGV("r6")]
    assert _get(engine, "r6").status == RunStatus.queued
    events = EventLedger(state / "events.jsonl").read()
    assert [e for e in events if e["kind"] == "requeue_declined_repeat_signature"] == []
    assert ledger.records == []
    reset_config()


def test_explicit_off_same_signature_requeues_no_escalation(tmp_path, monkeypatch):
    """SIMULATION E13: knob is default-on; explicit 'off' -> today's behavior:
    repeated signature still requeues, no decline event, no escalation."""
    from loom.config import reset_config
    from loom.core.attention import AttentionLedger
    state = _seed_state(tmp_path, monkeypatch)
    monkeypatch.setenv("REQUEUE_SIGNATURE_DECLINE", "off")
    reset_config()
    engine = _make_engine(tmp_path)
    _insert(engine, "r7", failure_class="transient", attempts=1, updated_ts=0.0)
    _append_failure(state, "r7", failure_class="transient", stage="wave_execute", rule=_RULE_A)
    _append_failure(state, "r7", failure_class="transient", stage="wave_execute", rule=_RULE_A)
    spawn = FakeSpawn(); clock = FakeClock(); runner = _make_runner(spawn, clock)
    ledger = AttentionLedger()
    _tick_escalating(engine, runner, 700.0, ledger)
    assert spawn.calls == [GRAPH_RUN_ARGV("r7")]
    assert _get(engine, "r7").status == RunStatus.queued
    events = EventLedger(state / "events.jsonl").read()
    assert [e for e in events if e["kind"] == "requeue_declined_repeat_signature"] == []
    assert ledger.records == []
    reset_config()


def test_decline_marker_durable_across_fresh_ledgers(tmp_path, monkeypatch):
    """SIMULATION E13: knob default-on (unset); the once-only decline marker lives
    in the event log, not process memory — three passes each with a NEW
    AttentionLedger (simulated restart) escalate exactly once in total."""
    from loom.config import reset_config
    from loom.core.attention import AttentionLedger
    state = _seed_state(tmp_path, monkeypatch)
    monkeypatch.delenv("REQUEUE_SIGNATURE_DECLINE", raising=False)
    reset_config()
    engine = _make_engine(tmp_path)
    _insert(engine, "r8", failure_class="transient", attempts=1, updated_ts=0.0)
    _append_failure(state, "r8", failure_class="transient", stage="wave_execute", rule=_RULE_A)
    _append_failure(state, "r8", failure_class="transient", stage="wave_execute", rule=_RULE_A)
    spawn = FakeSpawn(); clock = FakeClock(); runner = _make_runner(spawn, clock)
    ledgers = []
    for t in (700.0, 1400.0, 2100.0):
        ledger = AttentionLedger()
        ledgers.append(ledger)
        _tick_escalating(engine, runner, t, ledger)
    assert sum(len(lg.records) for lg in ledgers) == 1
    events = EventLedger(state / "events.jsonl").read()
    declines = [e for e in events if e["kind"] == "requeue_declined_repeat_signature"]
    assert len(declines) == 1
    assert spawn.calls == []
    reset_config()


def test_switch_off_repeated_signature_still_requeues(tmp_path, monkeypatch):
    """SIMULATION E13: knob OFF -> byte-identical; two matching-signature failures
    still requeue."""
    state = _seed_state(tmp_path, monkeypatch)
    monkeypatch.setenv("REQUEUE_SIGNATURE_DECLINE", "false")
    reset_config()
    engine = _make_engine(tmp_path)
    _insert(engine, "r1", failure_class="transient", attempts=1, updated_ts=0.0)
    _append_failure(state, "r1", failure_class="transient", stage="wave_execute", rule=_RULE_A)
    _append_failure(state, "r1", failure_class="transient", stage="wave_execute", rule=_RULE_A)
    spawn = FakeSpawn(); clock = FakeClock(); runner = _make_runner(spawn, clock)
    _tick(engine, runner, 700.0)
    assert spawn.calls == [GRAPH_RUN_ARGV("r1")]
    assert _get(engine, "r1").status == RunStatus.queued
    reset_config()


def test_switch_on_same_signature_declines(tmp_path, monkeypatch):
    """SIMULATION E13: knob ON + latest signature == previous -> declined, no
    submit, status stays failed, one typed event carrying the signature."""
    state = _seed_state(tmp_path, monkeypatch)
    monkeypatch.setenv("REQUEUE_SIGNATURE_DECLINE", "true")
    reset_config()
    engine = _make_engine(tmp_path)
    _insert(engine, "r2", failure_class="transient", attempts=1, updated_ts=0.0)
    _append_failure(state, "r2", failure_class="transient", stage="wave_execute", rule=_RULE_A)
    _append_failure(state, "r2", failure_class="transient", stage="wave_execute", rule=_RULE_A)
    spawn = FakeSpawn(); clock = FakeClock(); runner = _make_runner(spawn, clock)
    _tick(engine, runner, 700.0)
    assert spawn.calls == []
    assert _get(engine, "r2").status == RunStatus.failed
    events = EventLedger(state / "events.jsonl").read()
    declines = [e for e in events if e["kind"] == "requeue_declined_repeat_signature"]
    assert len(declines) == 1
    assert declines[0]["detail"]["signature"]["classifying_rule"] == _RULE_A
    reset_config()


def test_switch_on_differing_signature_retries(tmp_path, monkeypatch):
    """SIMULATION E13: knob ON + latest signature != previous -> still requeued
    (cooldown/ceiling still apply)."""
    state = _seed_state(tmp_path, monkeypatch)
    monkeypatch.setenv("REQUEUE_SIGNATURE_DECLINE", "true")
    reset_config()
    engine = _make_engine(tmp_path)
    _insert(engine, "r3", failure_class="transient", attempts=1, updated_ts=0.0)
    _append_failure(state, "r3", failure_class="transient", stage="wave_execute", rule=_RULE_B)
    _append_failure(state, "r3", failure_class="transient", stage="wave_review", rule=_RULE_A)
    spawn = FakeSpawn(); clock = FakeClock(); runner = _make_runner(spawn, clock)
    _tick(engine, runner, 700.0)
    assert spawn.calls == [GRAPH_RUN_ARGV("r3")]
    assert _get(engine, "r3").status == RunStatus.queued
    reset_config()


def test_switch_on_first_failure_retries(tmp_path, monkeypatch):
    """SIMULATION E13: knob ON + only ONE recorded failure (nothing to compare)
    still retries."""
    state = _seed_state(tmp_path, monkeypatch)
    monkeypatch.setenv("REQUEUE_SIGNATURE_DECLINE", "true")
    reset_config()
    engine = _make_engine(tmp_path)
    _insert(engine, "r4", failure_class="environment", attempts=0, updated_ts=0.0)
    _append_failure(state, "r4", failure_class="environment", stage="provision", rule="provisioning-stage:environment")
    spawn = FakeSpawn(); clock = FakeClock(); runner = _make_runner(spawn, clock)
    _tick(engine, runner, 700.0)
    assert spawn.calls == [GRAPH_RUN_ARGV("r4")]
    assert _get(engine, "r4").status == RunStatus.queued
    reset_config()
