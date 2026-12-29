"""cli-error-reply-text-classification (default-on, CLI_ERROR_REPLY_CLASSIFICATION): a non-zero-exit
CLI reply is classified from its own parsed JSON error text, so the captured 'Prompt is too
long' refusal (run 57b3bccf) fails as WORK instead of pausing on the 'usage' key in the
truncated raw-reply slice.

SIMULATION E13 (CLI substrate limit) — the false-pause variant: a refusal whose raw reply
matches the unclassified limit shape only through its JSON keys.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from sqlmodel import Session

from loom import resources
from loom.config import Config, reset_config
from loom.core import events
from loom.core.events import EventLedger
from loom.core.failures import (
    CLI_PROMPT_TOO_LONG_RULE,
    UNCLASSIFIED_SUBSTRATE_RULE,
    build_failure_record,
)
from loom.core.graph import GraphDeps
from loom.core.graph_main import main
from loom.core.transports import (
    _RETRY_BACKOFF_SEC,
    ERROR_TEXT_REASON,
    PROMPT_TOO_LONG_REASON,
    AgentInvocationError,
    CliErrorReplyError,
    run_agent,
)
from loom.resources import ResourceUnavailableError
from loom.storage import Run, RunStatus, init_db, make_engine
from loom.workspace.isolation import Workspace
from tests.fakes.plane import FakePlane
from tests.test_transports import FakeProc, FakeRun, FakeSleep

pytestmark = pytest.mark.unit

_FIXTURES = Path(__file__).parent / "fixtures"
CAPTURED_LIMIT = json.loads(
    (_FIXTURES / "resource_limit_samples.json").read_text())["captured"][0]
FIX = json.loads((_FIXTURES / "cli_prompt_too_long_reply.json").read_text())


def PROC():
    return FakeProc(FIX["returncode"], FIX["stdout"], FIX["stderr"])


def _on(monkeypatch):
    monkeypatch.setenv("CLI_ERROR_REPLY_CLASSIFICATION", "true")
    return Config()


def _off(monkeypatch):
    monkeypatch.setenv("CLI_ERROR_REPLY_CLASSIFICATION", "false")
    return Config()


def _unset(monkeypatch):
    monkeypatch.delenv("CLI_ERROR_REPLY_CLASSIFICATION", raising=False)
    return Config()


def _seam(fake):
    return lambda ws, prompt, *, model, **kw: run_agent(ws, prompt, model=model, run=fake, **kw)


def _ws(tmp_path):
    return Workspace(path=tmp_path, branch="impl/x", mode="worktree", lease_id="L1")


class _Recorder:
    def __init__(self):
        self.calls = []

    def __call__(self, kind, detail):
        self.calls.append((kind, detail))


def _raising_emit(kind, detail):
    raise AssertionError(f"emit called with knob off: {kind} {detail}")


def _today_message(stdout):
    return f"claude CLI exited 1 after 2 attempt(s): {stdout[:500]}"


def _record(exc):
    return build_failure_record(run_id="r1", stage="wave_execute",
                                traceback_text=f"{type(exc).__name__}: {exc}",
                                provisioning={}, exc=exc)


def _run_graph_main(tmp_path, monkeypatch, fake):
    """Harness mirrored from test_unpinned_limit_crash_is_held_resource_paused_never_failed;
    the caller owns reset_config in try/finally."""
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "ckpt.sqlite"))
    reset_config()
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    ledger = EventLedger(tmp_path / "events.jsonl", now=lambda: 111.0)
    deps = GraphDeps(plane=FakePlane(), engine=engine,
                     run_agent=_seam(fake), ledger=ledger,
                     sleep=lambda s: None, monotonic=lambda: 1.0,
                     now=lambda: 1000.0)
    with Session(engine) as session:
        session.add(Run(run_id="r1", user_id="u1", need="build",
                        repo_url="https://github.com/acme/demo",
                        status=RunStatus.running))
        session.commit()
    code = main(["--run", "r1"], deps=deps)
    with Session(engine) as session:
        run = session.get(Run, "r1")
    return code, run, ledger


def test_knob_defaults_on(monkeypatch):
    """E13: unset or blank reads on; each explicit off spelling reads off."""
    assert _unset(monkeypatch).cli_error_reply_classification is True
    monkeypatch.setenv("CLI_ERROR_REPLY_CLASSIFICATION", "")
    assert Config().cli_error_reply_classification is True
    assert _on(monkeypatch).cli_error_reply_classification is True
    for off in ("false", "0", "no", "off", " OFF "):
        monkeypatch.setenv("CLI_ERROR_REPLY_CLASSIFICATION", off)
        assert Config().cli_error_reply_classification is False, off


def test_unset_prompt_too_long_is_classified(tmp_path, monkeypatch):
    """E13: with the variable unset (default-on), the refusal raises CliErrorReplyError on the
    first attempt and emits ONE classified event."""
    fake, sleep, rec = FakeRun(PROC()), FakeSleep(), _Recorder()
    with pytest.raises(CliErrorReplyError) as ei:
        run_agent(_ws(tmp_path), "hi", model="m", run=fake, cfg=_unset(monkeypatch),
                  sleep=sleep, emit=rec)
    assert ei.value.reason == PROMPT_TOO_LONG_REASON
    assert len(fake.calls) == 1
    assert sleep.calls == []
    assert [k for k, _ in rec.calls] == [events.event_cli_error_reply_classified]


def test_fixture_matches_captured_reply():
    """E13: the fixture reproduces run 57b3bccf's reply — zero usage, is_error with
    subtype 'success', and `result` sitting AFTER the 500-char slice."""
    assert FIX["returncode"] == 1
    body = json.loads(FIX["stdout"])
    assert body["total_cost_usd"] == 0
    assert body["duration_api_ms"] == 0
    assert body["is_error"] is True
    assert body["subtype"] == "success"
    assert body["result"] == "Prompt is too long"
    assert body["terminal_reason"] == "blocking_limit"
    assert body["stop_reason"] == "stop_sequence"
    ints = [v for v in body["usage"].values() if isinstance(v, int) and not isinstance(v, bool)]
    assert ints and all(v == 0 for v in ints)
    assert "usage" in FIX["stdout"][:500]
    assert "Prompt is too long" not in FIX["stdout"][:500]


def test_on_prompt_too_long_raises_named_work_failure(tmp_path, monkeypatch):
    """E13: knob on — the refusal raises CliErrorReplyError on the FIRST attempt, emits ONE
    classified event, and the single classifier names it WORK (never a pause)."""
    fake, sleep, rec = FakeRun(PROC()), FakeSleep(), _Recorder()
    with pytest.raises(CliErrorReplyError) as ei:
        run_agent(_ws(tmp_path), "hi", model="m", run=fake, cfg=_on(monkeypatch),
                  sleep=sleep, emit=rec)
    exc = ei.value
    assert exc.reason == PROMPT_TOO_LONG_REASON
    assert len(fake.calls) == 1
    assert sleep.calls == []
    assert rec.calls == [(events.event_cli_error_reply_classified,
                          {"returncode": 1, "reason": "prompt_too_long",
                           "result": "Prompt is too long"})]
    record = _record(exc)
    assert (record.failure_class, record.classifying_rule) == ("work", CLI_PROMPT_TOO_LONG_RULE)
    assert record.unclassified_substrate_hit is False
    assert record.substrate_marker_hit is False


def test_on_graph_main_prompt_too_long_fails_work_no_pause(tmp_path, monkeypatch):
    """E13: knob on, through graph_main — the run FAILS as work under the named rule, no
    pause event, one CLI call, and ONE classified event in the default events.jsonl."""
    _on(monkeypatch)
    fake = FakeRun(PROC(), PROC())
    try:
        code, run, ledger = _run_graph_main(tmp_path, monkeypatch, fake)
        assert code == 1
        assert run.status == RunStatus.failed
        assert run.failure_class == "work"
        assert run.pending_gate is None
        kinds = [e["kind"] for e in ledger.read()]
        assert "run_paused_unclassified_substrate" not in kinds
        failures = [e for e in ledger.read() if e["kind"] == "run_failure"]
        assert len(failures) == 1
        assert failures[0]["detail"]["classifying_rule"] == CLI_PROMPT_TOO_LONG_RULE
        assert kinds.count("work_failure") == 1
        assert len(fake.calls) == 1
        default = EventLedger(tmp_path / "state" / "events.jsonl").read()
        classified = [e for e in default if e["kind"] == "cli_error_reply_classified"]
        assert len(classified) == 1
        assert classified[0]["detail"]["reason"] == "prompt_too_long"
    finally:
        reset_config()


def test_on_pinned_limit_reply_still_pauses(tmp_path, monkeypatch):
    """E13: a pinned limit reply still raises ResourceUnavailableError BEFORE the new
    branch — no emit, and the same resume time as with the knob off."""
    monkeypatch.setattr(resources.time, "time", lambda: 1_760_000_000.0)
    stdout = json.dumps({"is_error": True, "subtype": "success", "result": CAPTURED_LIMIT})
    rec = _Recorder()
    with pytest.raises(ResourceUnavailableError) as on:
        run_agent(_ws(tmp_path), "hi", model="m", run=FakeRun(FakeProc(1, stdout)),
                  cfg=_on(monkeypatch), sleep=FakeSleep(), emit=rec)
    assert on.value.resource == "claude-cli"
    assert on.value.resume_after_ts is not None
    assert rec.calls == []
    with pytest.raises(ResourceUnavailableError) as off:
        run_agent(_ws(tmp_path), "hi", model="m", run=FakeRun(FakeProc(1, stdout)),
                  cfg=_off(monkeypatch), sleep=FakeSleep())
    assert off.value.resume_after_ts == on.value.resume_after_ts


def test_on_unpinned_limit_text_still_pauses(tmp_path, monkeypatch):
    """E13: unpinned limit wording in `result` is ERROR_TEXT and the single classifier
    still holds it as a RESOURCE pause under the unclassified rule."""
    stdout = json.dumps({"is_error": True, "result": "Usage limit reached for this account"})
    with pytest.raises(CliErrorReplyError) as ei:
        run_agent(_ws(tmp_path), "hi", model="m", run=FakeRun(FakeProc(1, stdout)),
                  cfg=_on(monkeypatch), sleep=FakeSleep(), emit=_Recorder())
    assert ei.value.reason == ERROR_TEXT_REASON
    record = _record(ei.value)
    assert (record.failure_class, record.classifying_rule) == ("resource",
                                                               UNCLASSIFIED_SUBSTRATE_RULE)
    assert record.unclassified_shape == "limit"


def test_on_blocking_limit_alone_is_not_a_pause(tmp_path, monkeypatch):
    """E13: terminal_reason 'blocking_limit' with zero usage is never a limit signal —
    a plain error text stays work/default:unrecognized."""
    body = json.loads(FIX["stdout"])
    body["result"] = "Internal server error"
    with pytest.raises(CliErrorReplyError) as ei:
        run_agent(_ws(tmp_path), "hi", model="m",
                  run=FakeRun(FakeProc(1, json.dumps(body))),
                  cfg=_on(monkeypatch), sleep=FakeSleep(), emit=_Recorder())
    assert ei.value.reason == ERROR_TEXT_REASON
    record = _record(ei.value)
    assert (record.failure_class, record.classifying_rule) == ("work", "default:unrecognized")
    assert record.unclassified_substrate_hit is False
    assert record.substrate_marker_hit is False


def test_off_regression_lock_unit(tmp_path, monkeypatch):
    """E13 regression lock: knob off — no emit, two attempts, one backoff, and today's
    exact AgentInvocationError message."""
    fake, sleep = FakeRun(PROC(), PROC()), FakeSleep()
    with pytest.raises(AgentInvocationError) as ei:
        run_agent(_ws(tmp_path), "hi", model="m", run=fake, cfg=_off(monkeypatch),
                  sleep=sleep, emit=_raising_emit)
    assert type(ei.value) is AgentInvocationError
    assert str(ei.value) == _today_message(FIX["stdout"])
    assert len(fake.calls) == 2
    assert sleep.calls == [_RETRY_BACKOFF_SEC]


def test_off_regression_lock_graph_main(tmp_path, monkeypatch):
    """E13 regression lock: knob off, through graph_main — today's classification of the
    fixture is a resource pause on the unclassified 'usage' shape, with no new events."""
    _off(monkeypatch)
    fake = FakeRun(PROC(), PROC())
    try:
        code, run, ledger = _run_graph_main(tmp_path, monkeypatch, fake)
        assert code == 0
        assert run.status == RunStatus.resource_paused
        assert run.failure_class == "resource"
        paused = [e for e in ledger.read()
                  if e["kind"] == "run_paused_unclassified_substrate"]
        assert len(paused) == 1
        assert paused[0]["detail"]["unclassified_shape"] == "usage"
        assert paused[0]["detail"]["classifying_rule"] == UNCLASSIFIED_SUBSTRATE_RULE
        assert [e for e in ledger.read() if e["kind"] == "work_failure"] == []
        assert len(fake.calls) == 2
        default_path = tmp_path / "state" / "events.jsonl"
        if default_path.exists():
            assert not [e for e in EventLedger(default_path).read()
                        if e["kind"].startswith("cli_error_reply_")]
    finally:
        reset_config()


@pytest.mark.parametrize(("stdout", "reason"), [
    ("not json at all", "not_json"),
    ("[1, 2]", "not_object"),
    ('{"result": "x"}', "is_error_missing"),
    ('{"is_error": false, "result": "x"}', "is_error_false"),
    ('{"is_error": true}', "result_missing"),
    ('{"is_error": true, "result": "  "}', "result_empty"),
])
def test_on_degenerate_replies_fall_back_with_typed_event(tmp_path, monkeypatch, stdout, reason):
    """E13 degenerate: an unclassifiable reply emits ONE typed fallback event per attempt
    and takes today's path unchanged."""
    rec = _Recorder()
    fake = FakeRun(FakeProc(1, stdout), FakeProc(1, stdout))
    with pytest.raises(AgentInvocationError) as ei:
        run_agent(_ws(tmp_path), "hi", model="m", run=fake, cfg=_on(monkeypatch),
                  sleep=FakeSleep(), emit=rec)
    assert type(ei.value) is AgentInvocationError
    assert str(ei.value) == _today_message(stdout)
    assert rec.calls == [(events.event_cli_error_reply_fallback,
                          {"returncode": 1, "reason": reason})] * 2
