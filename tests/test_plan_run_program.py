"""`python -m loom.plan run-program` — plan, start, follow and report one program.

Hermetic: canned planner transport, the local board, the real Runner with a fake spawn that
scripts each Run row, and a no-op sleep. SIMULATION: scenario 5 (wave/DAG composition), E13
(resource holds) and E14 (environment failures never blamed on the work).
"""
from __future__ import annotations

import dataclasses
import json
import os
import sqlite3
import time
from types import SimpleNamespace

import pytest
from sqlmodel import Session, delete, select

from loom import liveness
from loom.config import config, reset_config
from loom.core.events import (
    MERGE_POLICY_HOLD_KIND,
    EventLedger,
    event_brief_shape_normalized,
    event_brief_shape_refused,
    event_program_run_command_failed,
)
from loom.core.graph_main import main as graph_main
from loom.plan import __main__ as plan_main
from loom.plan.__main__ import main
from loom.plan.contracts import IssueSpec, PlanReviewVerdict, ProgramBrief, ProgramPlan
from loom.plan.edges import (
    Edge,
    ProgramNode,
    ProgramSource,
    add_edge,
    list_edges,
    set_hold,
)
from loom.plan.program_run import (
    POLL_INTERVAL_SEC,
    UNATTENDED_POLLS_MAX,
    FinalState,
    ProgramOutcome,
    follow_program,
    read_outcome,
    with_recorded_reasons,
)
from loom.runner import Runner
from loom.runner import RunStatus as RunnerRunStatus
from loom.server.approval import SHIP_GATE_KIND, ApprovalOutcome, approve_wait
from loom.storage import Run, RunStatus, User, init_db, make_engine
from tests.test_graph_gates import FakeAgent, _make_deps, _plan, _roadmap_json
from tests.test_satisfied_probe_gate import _seed_program_project
from tests.test_webhooks import _FakeRunner

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "checkpoints.sqlite"))
    monkeypatch.setenv("LOOM_PROGRAM_LEASE_DIR", str(tmp_path / "leases"))
    monkeypatch.setenv("REQUIRE_BRIEF_CHECKOUT", "false")
    monkeypatch.setattr(liveness, "LIVENESS_DIR", tmp_path / "liveness")
    reset_config()
    yield
    reset_config()


def _set_users(engine, *ids: str) -> None:
    """Make `ids` exactly the users of this server."""
    with Session(engine) as session:
        session.exec(delete(User))
        for user_id in ids:
            session.add(User(id=user_id, provider_user_id=user_id, login=user_id))
        session.commit()


@pytest.fixture
def engine(tmp_path):
    init_db(e := make_engine(f"sqlite:///{tmp_path}/program.db"))
    _set_users(e, "u")
    return e


def _brief(tmp_path, **override) -> ProgramBrief:
    answers = {"program": "widget", "repo": str(tmp_path / "target"), "user_id": "u"}
    return ProgramBrief(
        goal="Ship the widget",
        config_answers={k: v for k, v in (answers | override).items() if v is not ...})


def _brief_file(tmp_path, **override) -> str:
    (path := tmp_path / "brief.json").write_text(_brief(tmp_path, **override).model_dump_json())
    return str(path)


def _transport(tmp_path):
    def _issue(title):
        return IssueSpec(
            title=title, need="need text", complexity="standard", model_hint="opus",
            priority="high", labels=[], acceptance=["a1"], estimate_pts=1, scope_tag="s")

    plan = ProgramPlan(brief=_brief(tmp_path), issues=[_issue("first"), _issue("second")],
                       edges=[(0, 1)]).model_dump_json()
    verdict = PlanReviewVerdict(approved=True).model_dump_json()
    return lambda prompt: verdict if "PLAN_REVIEWER" in prompt["system_brief"] else plan


def _no_model(prompt):
    raise AssertionError("the model was called")


class ScriptedSpawn:
    """Stands in for the run process: writes the next scripted fields on the Run row.
    The process has already exited 0 unless the script gives another "poll"."""

    def __init__(self, engine, *script: dict) -> None:
        self.engine, self.script, self.run_ids = engine, list(script), []

    def __call__(self, body, run_id):
        fields = dict(self.script[len(self.run_ids)])
        poll = fields.pop("poll", lambda: 0)
        self.run_ids.append(run_id)
        with Session(self.engine) as session:
            run = session.get(Run, run_id)
            for key, value in fields.items():
                setattr(run, key, value)
            session.add(run)
            session.commit()
        return SimpleNamespace(pid=4242, poll=poll)


def _cli(tmp_path, engine, spawn, *, sleep=lambda _s: None, brief: str | None = None,
         **seams) -> int:
    return main(
        ["run-program", "--brief", brief or _brief_file(tmp_path)],
        **{"transport": _transport(tmp_path), "engine": engine, "sleep": sleep,
           "runner": Runner(per_user_max_parallel=1, spawn=spawn),
           "battery_root": tmp_path / "battery", "proof_dir": tmp_path / "proofs"} | seams)


def _runs(engine) -> list[Run]:
    with Session(engine) as session:
        return list(session.exec(select(Run).order_by(Run.created_ts)).all())


def _program_id(engine) -> str:
    with Session(engine) as session:
        return session.exec(select(ProgramSource)).one().program_id


def _seed_edge(engine) -> None:
    with Session(engine) as session:
        add_edge(session, Edge(program_id="p", from_issue_id="a", to_issue_id="b"))


def test_finished_program_reports_both_pull_requests(tmp_path, engine, capsys):
    """Scenario 5: with one slot per user both issues run in order; exit 0."""
    spawn = ScriptedSpawn(engine, {"status": RunStatus.done, "delivery_ref": "o/r#1"},
                          {"status": RunStatus.done, "delivery_ref": "o/r#2"})
    assert _cli(tmp_path, engine, spawn) == 0
    out = capsys.readouterr().out
    assert out.endswith(
        f"program: {_program_id(engine)}\nfinal state: finished\nreason: 2 issue(s) done\n"
        "pull request: o/r#1\npull request: o/r#2\n")
    assert len(spawn.run_ids) == 2


def test_finished_program_without_reference_says_none_recorded(tmp_path, engine, capsys):
    """Scenario 5: a missing pull request is stated, never guessed."""
    spawn = ScriptedSpawn(engine, {"status": RunStatus.done}, {"status": RunStatus.done})
    assert _cli(tmp_path, engine, spawn) == 0
    lines = capsys.readouterr().out.splitlines()
    assert "final state: finished" in lines
    assert lines[-1] == "pull request: none recorded"
    assert not [line for line in lines if line.startswith("run page: ")]


@pytest.mark.parametrize(("users", "given", "reason", "words"), [
    (("u",), "typo", "user_id_unknown", "'typo' matches no user"),
    (("u",), 7, "user_id_unknown", "7 matches no user"),
    (("u", "v"), ..., "user_id_missing", "more than one user"),
    (("u", "v"), "  ", "user_id_missing", "more than one user"),
    ((), ..., "user_id_missing", "no users"),
])
def test_unresolved_user_id_is_refused_before_planning(
        tmp_path, engine, capsys, users, given, reason, words):
    """E14: a user id that names nobody stops before any model call, program or run."""
    _set_users(engine, *users)
    calls = []
    spawn = ScriptedSpawn(engine)
    ledger = EventLedger(tmp_path / "events.jsonl")
    assert _cli(tmp_path, engine, spawn, brief=_brief_file(tmp_path, user_id=given),
                transport=calls.append, ledger=ledger) == 4
    assert calls == [] and spawn.run_ids == [] and _runs(engine) == []
    with Session(engine) as session:
        assert session.exec(select(ProgramSource)).all() == []
    out = capsys.readouterr().out
    assert "final state: refused" in out
    assert words in out and "/api/me" in out
    [row] = [r for r in ledger.read() if r["kind"] == event_brief_shape_refused]
    assert row["detail"]["reason"] == reason


@pytest.mark.parametrize("given", [..., None, "", "  "])
def test_missing_user_id_uses_the_only_user(tmp_path, engine, given):
    """Scenario 5: with one user on the server, a brief without a user id runs as that user."""
    spawn = ScriptedSpawn(engine, {"status": RunStatus.done}, {"status": RunStatus.done})
    ledger = EventLedger(tmp_path / "events.jsonl")
    assert _cli(tmp_path, engine, spawn, brief=_brief_file(tmp_path, user_id=given),
                ledger=ledger) == 0
    assert [r.user_id for r in _runs(engine)] == ["u", "u"]
    with Session(engine) as session:
        source = session.exec(select(ProgramSource)).one()
    assert json.loads(source.brief_json)["config_answers"]["user_id"] == "u"
    [row] = [r for r in ledger.read() if r["kind"] == event_brief_shape_normalized
             and r["detail"]["field"] == "config_answers.user_id"]
    assert row["detail"]["after"] == "u"


def test_valid_user_id_is_planned_and_launched_as_that_user(tmp_path, engine):
    """Scenario 5: a given id that matches a user is used as it is, with nothing filled in."""
    _set_users(engine, "u", "v")
    spawn = ScriptedSpawn(engine, {"status": RunStatus.done}, {"status": RunStatus.done})
    ledger = EventLedger(tmp_path / "events.jsonl")
    assert _cli(tmp_path, engine, spawn, brief=_brief_file(tmp_path, user_id="v"),
                ledger=ledger) == 0
    assert [r.user_id for r in _runs(engine)] == ["v", "v"]
    assert not [r for r in ledger.read() if r["kind"] == event_brief_shape_normalized
                and r["detail"]["field"] == "config_answers.user_id"]


def test_refused_plan_starts_nothing(tmp_path, engine, capsys):
    """Scenario 5: an escalated plan is refused with its own words; no program, no run."""
    spawn = ScriptedSpawn(engine)
    assert _cli(tmp_path, engine, spawn, transport=lambda _p: "not json") == 4
    out = capsys.readouterr().out
    assert "program: none started\nfinal state: refused\n" in out
    assert "reason: planning escalated: planner_unparseable" in out
    assert _runs(engine) == [] and spawn.run_ids == []
    with Session(engine) as session:
        assert session.exec(select(ProgramSource)).all() == []


def test_unusable_brief_is_refused_before_any_model_call(tmp_path, engine, capsys):
    """E14: a brief without a repo and an absent brief file both stop before planning."""
    for path in (_brief_file(tmp_path, repo=""), str(tmp_path / "absent.json")):
        code = main(["run-program", "--brief", path], transport=_no_model, engine=engine)
        out = capsys.readouterr().out
        assert code == 4
        assert "final state: refused\nreason: brief: " in out


def test_waiting_for_approval_ends_the_follow_untouched(tmp_path, engine, capsys):
    """Scenario 5: approval is never given here; the run and its gate stay as they were."""
    gate = {"kind": "ship_approval"}
    spawn = ScriptedSpawn(engine, {"status": RunStatus.awaiting_approval, "pending_gate": gate})
    assert _cli(tmp_path, engine, spawn) == 3
    captured = capsys.readouterr()
    [run] = _runs(engine)
    assert "final state: held for approval" in captured.out.splitlines()
    assert f"reason: run {run.run_id} is awaiting_approval (gate: ship_approval)" in captured.out
    assert "this command stops driving the program here" in captured.err
    assert run.status == RunStatus.awaiting_approval and run.pending_gate == gate
    assert len(spawn.run_ids) == 1


@pytest.mark.parametrize(("status", "state", "code"), [
    (RunStatus.failed, "failed", 1),
    (RunStatus.cancelled, "cancelled", 1),
    (RunStatus.quota_paused, "held", 3),
    (RunStatus.resource_paused, "held", 3),
])
def test_each_unfinished_ending_has_its_own_state(
        tmp_path, engine, monkeypatch, capsys, status, state, code):
    """E13: a resource hold is not a failure, and no ending but finished exits 0."""
    monkeypatch.setenv("PROGRAM_DURABLE_HALT", "false")
    reset_config()
    spawn = ScriptedSpawn(engine, {"status": status})
    assert _cli(tmp_path, engine, spawn) == code
    out = capsys.readouterr().out
    assert f"final state: {state}" in out.splitlines()
    assert spawn.run_ids[0] in out and "not recorded" in out
    assert "run page: " not in out
    assert len(spawn.run_ids) == 1


def test_hold_message_is_printed_with_the_gate(tmp_path, engine, capsys):
    """E14: a hold that says what to change prints it in the command's reason line."""
    gate = {"kind": "agent_permission_refused", "message": "Set AGENT_PERMISSION_MODE"}
    spawn = ScriptedSpawn(engine, {"status": RunStatus.resource_paused, "pending_gate": gate})
    assert _cli(tmp_path, engine, spawn) == 3
    assert (f"reason: run {spawn.run_ids[0]} is resource_paused (gate: agent_permission_refused)"
            ": Set AGENT_PERMISSION_MODE") in capsys.readouterr().out.splitlines()


def test_durable_halt_is_reported_as_failed(tmp_path, engine, capsys):
    """Scenario 5: with the default halt switch the reason names the recorded halt."""
    spawn = ScriptedSpawn(engine, {"status": RunStatus.failed, "failure_class": "work"})
    assert _cli(tmp_path, engine, spawn) == 1
    issue = _runs(engine)[0].plane_issue_id
    assert (f"final state: failed\nreason: program halted on issue {issue}: "
            f"high_severity_failure; issue {issue}: no failure reason is recorded\n"
            ) in capsys.readouterr().out


def test_start_error_is_reported_as_failed_with_a_typed_event(tmp_path, engine, capsys):
    """E14: an exception while starting is classified, evented and printed."""
    ledger = EventLedger(tmp_path / "events.jsonl")

    def _launch(*_a):
        raise OSError("disk full")

    assert _cli(tmp_path, engine, ScriptedSpawn(engine), launch=_launch, ledger=ledger) == 1
    assert "final state: failed\nreason: OSError: disk full\n" in capsys.readouterr().out
    [row] = [r for r in ledger.read() if r["kind"] == event_program_run_command_failed]
    assert row["run_id"] == row["detail"]["program_id"] == _program_id(engine)
    assert row["detail"]["error"] == "OSError: disk full"
    assert row["detail"]["failure_class"] and row["detail"]["classifying_rule"]


def test_running_server_drives_and_this_process_only_follows(tmp_path, engine, capsys):
    """Scenario 5: with a fresh reconciler beat nothing is launched here."""
    liveness.write_beat("reconciler")
    spawn = ScriptedSpawn(engine)

    def _server_finishes(_seconds):
        pid = _program_id(engine)
        with Session(engine) as session:
            [edge] = list_edges(session, pid)
            for n, issue in enumerate((edge.from_issue_id, edge.to_issue_id)):
                session.add(Run(user_id="u", program_id=pid, plane_issue_id=issue,
                                status=RunStatus.done, created_ts=float(n)))
            session.commit()

    assert _cli(tmp_path, engine, spawn, sleep=_server_finishes) == 0
    out = capsys.readouterr().out
    assert f"program {_program_id(engine)} handed to the running loom server" in out
    assert "final state: finished" in out.splitlines()
    assert spawn.run_ids == []


@pytest.mark.parametrize(("live", "words"), [
    (False, "no loom server is running"), (True, "the loom server is running"),
])
def test_unattended_program_is_reported_not_picked_up(engine, live, words):
    """E14: the follow is bounded when nothing is running the work."""
    _seed_edge(engine)
    sleeps = []
    outcome = follow_program(engine, "p", sleep=sleeps.append, server_live=lambda: live)
    assert outcome.state is FinalState.not_picked_up
    assert words in outcome.reason
    assert len(sleeps) == UNATTENDED_POLLS_MAX - 1


def test_program_hold_is_reported_with_its_reason(tmp_path, engine, capsys):
    """E13: an operator hold ends the follow as held, exit 3."""
    liveness.write_beat("reconciler")

    def _operator_holds(_seconds):
        with Session(engine) as session:
            set_hold(session, program_id=_program_id(engine), reason="budget review")

    assert _cli(tmp_path, engine, ScriptedSpawn(engine), sleep=_operator_holds) == 3
    assert ("final state: held\nreason: program hold: budget review\n"
            in capsys.readouterr().out)


def test_requeueable_failure_is_final_only_without_a_server(engine):
    """E14: the reconciler still owns a transient failure while a server is live."""
    _seed_edge(engine)
    with Session(engine) as session:
        session.add(Run(run_id="r", user_id="u", program_id="p", plane_issue_id="a",
                        status=RunStatus.failed, failure_class="transient"))
        session.commit()
    outcome, active = read_outcome(engine, "p", server_live=False)
    assert outcome.state is FinalState.failed and active is False
    assert outcome.reason == "issue a failed (run: r, failure class: transient)"
    assert read_outcome(engine, "p", server_live=True) == (None, False)


def test_interrupt_stops_following_and_cancels_nothing(tmp_path, engine, capsys):
    """Scenario 5: Ctrl-C leaves the run running and names the status command."""

    def _interrupt(_seconds):
        raise KeyboardInterrupt

    spawn = ScriptedSpawn(engine, {"status": RunStatus.running, "poll": lambda: None})
    assert _cli(tmp_path, engine, spawn, sleep=_interrupt) == 130
    [run] = _runs(engine)
    assert run.status == RunStatus.running
    assert (f"nothing was cancelled (python -m loom.plan status --program {run.program_id})"
            in capsys.readouterr().err)


def _add_run(engine, issue: str, status: RunStatus, **fields) -> str:
    """Write the Run row of one issue of program `p`; returns its run id."""
    with Session(engine) as session:
        session.add(Run(run_id=f"run-{issue}", user_id="u", program_id="p",
                        plane_issue_id=issue, status=status, **fields))
        session.commit()
    return f"run-{issue}"


def _set_run(engine, run_id: str, **fields) -> None:
    with Session(engine) as session:
        run = session.get(Run, run_id)
        for key, value in fields.items():
            setattr(run, key, value)
        session.add(run)
        session.commit()


class Clock:
    """Fake wall time: a sleep only advances it and fires the row changes that came due.
    Each change is (seconds after the start, run id, fields)."""

    START = 1_000_000.0

    def __init__(self, engine, *changes: tuple[float, str, dict]) -> None:
        self.engine, self.changes = engine, list(changes)
        self.time, self.sleeps = self.START, []

    def now(self) -> float:
        return self.time

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.time += seconds
        while self.changes and self.time >= self.START + self.changes[0][0]:
            _, run_id, fields = self.changes.pop(0)
            _set_run(self.engine, run_id, **fields)


def _died(run_id: str, status: RunStatus) -> str:
    return (f"run {run_id}: its process ended without a final status; "
            f"its row is left {status.value}")


def _seed_cooling_failure(engine) -> None:
    _seed_edge(engine)
    _add_run(engine, "a", RunStatus.failed, failure_class="transient", updated_ts=Clock.START)
    _add_run(engine, "b", RunStatus.done)


def test_follow_waits_through_a_due_requeue(engine):
    """E14: polls inside the requeue cooldown do not count towards giving up."""
    _seed_cooling_failure(engine)
    cooldown = config().requeue_cooldown_sec
    clock = Clock(engine, (cooldown + 300, "run-a", {"status": RunStatus.running}),
                  (cooldown + 400, "run-a", {"status": RunStatus.done}))
    outcome = follow_program(engine, "p", sleep=clock.sleep, now=clock.now,
                             server_live=lambda: True)
    assert outcome.state is FinalState.finished
    assert len(clock.sleeps) == (cooldown + 400) / POLL_INTERVAL_SEC
    assert len(clock.sleeps) > UNATTENDED_POLLS_MAX


def test_missed_requeue_is_still_reported_not_picked_up(engine):
    """E14: a requeue that never comes is bounded by the cooldown plus the usual limit."""
    _seed_cooling_failure(engine)
    clock = Clock(engine)
    outcome = follow_program(engine, "p", sleep=clock.sleep, now=clock.now,
                             server_live=lambda: True)
    assert outcome.state is FinalState.not_picked_up
    assert len(clock.sleeps) == (
        config().requeue_cooldown_sec / POLL_INTERVAL_SEC + UNATTENDED_POLLS_MAX - 1)


@pytest.mark.parametrize("fields", [
    {"failure_class": "work"}, {"failure_class": "transient", "attempts": 99},
])
def test_failure_without_a_requeue_ends_at_once(engine, fields):
    """E14: a failure the reconciler will not requeue is final on the first poll."""
    _seed_edge(engine)
    _add_run(engine, "a", RunStatus.failed, updated_ts=Clock.START, **fields)
    clock = Clock(engine)
    outcome = follow_program(engine, "p", sleep=clock.sleep, now=clock.now,
                             server_live=lambda: True)
    assert outcome.state is FinalState.failed
    assert clock.sleeps == []


@pytest.mark.parametrize("status", [RunStatus.queued, RunStatus.running])
@pytest.mark.parametrize("exit_code", [0, 1])
def test_dead_child_ends_the_command(tmp_path, engine, capsys, status, exit_code):
    """R1: a run process that ended without a final status is reported, its row untouched."""
    spawn = ScriptedSpawn(engine, {"status": status, "poll": lambda: exit_code})
    assert _cli(tmp_path, engine, spawn) == 1
    [run] = _runs(engine)
    assert (f"final state: failed\nreason: {_died(run.run_id, status)}\n"
            in capsys.readouterr().out)
    assert run.status == status


def test_child_finishing_between_polls_keeps_its_final_status(tmp_path, engine):
    """R1: a final status written just before the exit wins over the dead process."""
    polls = []

    def _poll():
        polls.append(1)
        if len(polls) < 5:
            return None
        _set_run(engine, spawn.run_ids[0], status=RunStatus.done)
        return 0

    spawn = ScriptedSpawn(engine, {"status": RunStatus.running, "poll": _poll},
                          {"status": RunStatus.done})
    assert _cli(tmp_path, engine, spawn) == 0
    assert len(polls) == 5


@pytest.mark.parametrize("status", [RunStatus.queued, RunStatus.running])
def test_follow_reports_a_dead_recorded_process_without_a_server(engine, status):
    """R1: with no server to reclaim it a dead run is final; a live server still owns it."""
    _seed_edge(engine)
    run_id = _add_run(engine, "a", status, pgid=4242)
    clock = Clock(engine)
    outcome = follow_program(engine, "p", sleep=clock.sleep, now=clock.now,
                             server_live=lambda: False, proc_alive=lambda _pgid: False)
    assert outcome.state is FinalState.failed
    assert outcome.reason == _died(run_id, status)
    assert read_outcome(engine, "p", server_live=True,
                        proc_alive=lambda _pgid: False) == (None, True)


def test_follow_reads_the_row_after_finding_the_process_dead(engine):
    """R1: the row is read after the probe, so a last-moment final status is seen."""
    _seed_edge(engine)
    run_id = _add_run(engine, "a", RunStatus.running, pgid=4242)
    _add_run(engine, "b", RunStatus.done)

    def _finishes_then_exits(_pgid):
        _set_run(engine, run_id, status=RunStatus.done)
        return False

    clock = Clock(engine)
    outcome = follow_program(engine, "p", sleep=clock.sleep, now=clock.now,
                             server_live=lambda: False, proc_alive=_finishes_then_exits)
    assert outcome.state is FinalState.finished


def test_follow_waits_for_a_live_process_without_a_server(engine):
    """R1: a run whose process is alive is waited for past the unattended limit."""
    _seed_edge(engine)
    run_id = _add_run(engine, "a", RunStatus.running, pgid=os.getpid())
    _add_run(engine, "b", RunStatus.done)
    clock = Clock(engine, (5000, run_id, {"status": RunStatus.done}))
    outcome = follow_program(engine, "p", sleep=clock.sleep, now=clock.now,
                             server_live=lambda: False)
    assert outcome.state is FinalState.finished
    assert len(clock.sleeps) > UNATTENDED_POLLS_MAX


def test_queued_run_without_a_process_is_not_waited_for_forever(engine):
    """E14: nothing here will start a queued row with no process, so the follow is bounded."""
    _seed_edge(engine)
    _add_run(engine, "a", RunStatus.queued)
    clock = Clock(engine)
    outcome = follow_program(engine, "p", sleep=clock.sleep, now=clock.now,
                             server_live=lambda: False)
    assert outcome.state is FinalState.not_picked_up
    assert len(clock.sleeps) == UNATTENDED_POLLS_MAX - 1


def test_dead_child_is_followed_when_a_server_took_over(tmp_path, engine):
    """R1: a server that came up meanwhile reclaims the run, so its verdict is awaited."""
    sleeps = []

    def _server_starts():
        liveness.write_beat("reconciler")
        return 1

    def _server_fails_the_run(seconds):
        sleeps.append(seconds)
        _set_run(engine, spawn.run_ids[0], status=RunStatus.failed, failure_class="work")

    spawn = ScriptedSpawn(engine, {"status": RunStatus.running, "poll": _server_starts})
    assert _cli(tmp_path, engine, spawn, sleep=_server_fails_the_run) == 1
    assert len(sleeps) == 1
    [run] = _runs(engine)
    assert run.status == RunStatus.failed


def test_gate_rejection_prints_the_plan_and_its_recorded_reason(
        tmp_path, engine, monkeypatch, capsys):
    """Scenario 5: the real graph records the last refusal and the command prints it."""
    for name, value in (("SHIP_APPROVAL", "auto"), ("RELAUNCH_PRIOR_FAILURE", "true"),
                        ("PROGRAM_WORK_FAILURE_RELAUNCH", "true")):
        monkeypatch.setenv(name, value)
    monkeypatch.setattr("loom.core.graph.provision_locked_env", lambda *_a, **_k: None)
    reset_config()
    attempts = []
    deps, plane, _gh, _ = _make_deps(
        tmp_path, FakeAgent([_roadmap_json(_plan("p1", ["a.py"]))] * 2))
    deps = dataclasses.replace(
        deps, engine=engine, workspace_changed=lambda _path, _base: True,
        ledger=EventLedger(config().graph_checkpoint_path.parent / "events.jsonl"),
        run_gate2=lambda _workspace, contract: (
            1, f"BOUNDARY breach {len(attempts)} in {contract['slug']}\nsecond line"))

    def _spawn(_body, run_id):
        attempts.append(run_id)
        if len(attempts) == 1:
            _seed_program_project(plane, _program_id(engine))
        code = graph_main(["--run", run_id], deps=deps)
        return SimpleNamespace(pid=4242, poll=lambda: code)

    assert _cli(tmp_path, engine, _spawn) == 1
    assert len(attempts) == 2
    [reason] = [line for line in capsys.readouterr().out.splitlines()
                if line.startswith("reason: ")]
    assert f"issue {_runs(engine)[0].plane_issue_id}: p1: " in reason
    assert "BOUNDARY breach 2 in p1 second line" in reason
    assert "BOUNDARY breach 1 " not in reason
    assert reason.endswith("p1: gate2_refused")


def test_each_failed_issue_has_its_own_text(tmp_path, engine):
    """Scenario 5: each issue gets its last record, shortened to both ends, or its absence."""
    _seed_edge(engine)
    _add_run(engine, "a", RunStatus.failed)
    _add_run(engine, "b", RunStatus.failed)
    ledger = EventLedger(tmp_path / "events.jsonl")
    for text in ("p1: old", "p1: " + "x" * 5000 + "\np1: gate2_refused"):
        ledger.append(kind="run_failure", run_id="run-a", detail={"error_tail": text})
    outcome = with_recorded_reasons(
        ProgramOutcome(FinalState.failed, "stopped"), engine, ledger, "p")
    _, part_a, part_b = outcome.reason.split("; ")
    assert part_a.startswith("issue a: p1: xxx") and part_a.endswith("p1: gate2_refused")
    assert len(part_a) < 1000
    assert part_b == "issue b: no failure reason is recorded"


@pytest.mark.parametrize("line", [
    "{not json",
    '{"kind": "run_failure", "run_id": "run-a", "detail": {}}',
])
def test_unreadable_record_is_not_called_absent(tmp_path, engine, line):
    """E14: a record that cannot be read is never reported as one that does not exist."""
    _seed_edge(engine)
    _add_run(engine, "a", RunStatus.failed)
    (path := tmp_path / "events.jsonl").write_text(line + "\n")
    outcome = with_recorded_reasons(
        ProgramOutcome(FinalState.failed, "stopped"), engine, EventLedger(path), "p")
    assert outcome.reason == "stopped; issue a: its failure record could not be read"


def _follow(engine, program_id="p", *, sleep=lambda _s: None) -> int:
    return main(["run-program", "--program", program_id],
                transport=_no_model, engine=engine, sleep=sleep)


def _must_not_run(*_a, **_k):
    raise AssertionError("following by id must not get here")


def test_approved_program_is_followed_by_id_to_its_pull_request(engine, capsys):
    """Scenario 5: after the real approval step the follow ends with the pull request."""
    liveness.write_beat("reconciler")
    _seed_edge(engine)
    _add_run(engine, "b", RunStatus.done)
    run_id = _add_run(engine, "a", RunStatus.awaiting_approval,
                      pending_gate={"kind": SHIP_GATE_KIND, "issue_ids": ["a"]})
    assert approve_wait(engine, _FakeRunner(), "a", now=time.time) is ApprovalOutcome.CLAIMED

    def _server_ships(_seconds):
        _set_run(engine, run_id, status=RunStatus.done, delivery_ref="o/r#7")

    assert _follow(engine, sleep=_server_ships) == 0
    lines = capsys.readouterr().out.splitlines()
    assert "final state: finished" in lines
    assert lines[-1] == "pull request: o/r#7"


def test_waiting_program_followed_by_id_ends_as_the_command_did(tmp_path, engine, monkeypatch, capsys):
    """Scenario 5: a program still waiting is reported at once, in the command's own words."""
    spawn = ScriptedSpawn(engine, {"status": RunStatus.awaiting_approval,
                                   "pending_gate": {"kind": SHIP_GATE_KIND}})
    monkeypatch.setenv("SERVER_HOST", "127.0.0.1")
    monkeypatch.setenv("SERVER_PORT", "5757")
    reset_config()
    assert _cli(tmp_path, engine, spawn) == 3
    first = capsys.readouterr().out.splitlines()
    program_id = _program_id(engine)
    assert _follow(engine, program_id, sleep=_must_not_run) == 3
    followed = capsys.readouterr().out.splitlines()
    assert followed == first[-6:]
    assert followed[-2].endswith(f"python -m loom.plan run-program --program {program_id}")
    assert followed[-1] == f"run page: http://127.0.0.1:5757/runs/{spawn.run_ids[0]}"


@pytest.mark.parametrize(("host", "shown"), [
    ("127.0.0.1", "127.0.0.1"), ("loom.local", "loom.local"), ("0.0.0.0", "127.0.0.1"),
])
def test_each_waiting_run_gets_its_own_page_address(engine, monkeypatch, capsys, host, shown):
    """Scenario 5: every run waiting for approval gets one address, in launch order."""
    monkeypatch.setenv("SERVER_HOST", host)
    monkeypatch.setenv("SERVER_PORT", "6001")
    reset_config()
    _seed_edge(engine)
    _add_run(engine, "a", RunStatus.awaiting_approval, created_ts=1.0)
    _add_run(engine, "b", RunStatus.awaiting_approval, created_ts=2.0)
    assert _follow(engine, sleep=_must_not_run) == 3
    lines = capsys.readouterr().out.splitlines()
    assert lines[-3].startswith("next step: ")
    assert lines[-2:] == [f"run page: http://{shown}:6001/runs/run-a",
                          f"run page: http://{shown}:6001/runs/run-b"]
    assert len([line for line in lines if line.startswith("run page: ")]) == 2


@pytest.mark.parametrize(("status", "code"), [
    (RunStatus.awaiting_approval, 3), (RunStatus.failed, 1), (RunStatus.done, 0),
])
def test_follow_by_id_starts_and_writes_nothing(tmp_path, engine, monkeypatch, status, code):
    """Scenario 5: the database, the ledger and the state directory are left as they were."""
    _seed_edge(engine)
    _add_run(engine, "a", status)
    _add_run(engine, "b", RunStatus.done)
    events = tmp_path / "state" / "events.jsonl"
    EventLedger(events).append(kind="run_failure", run_id="run-a", detail={"error_tail": "x"})
    monkeypatch.setenv("DATABASE_URL", str(engine.url))
    reset_config()
    for name in ("init_db", "run_planning", "persist_plan", "_execute", "Runner",
                 "_program_board"):
        monkeypatch.setattr(plan_main, name, _must_not_run)

    def _stored():
        conn = sqlite3.connect(engine.url.database)
        try:
            dump = list(conn.iterdump())
        finally:
            conn.close()
        return dump, events.read_bytes(), sorted(p.name for p in events.parent.iterdir())

    before = _stored()
    assert _follow(None) == code
    assert _stored() == before


def test_unknown_program_id_is_refused_and_creates_nothing(
        tmp_path, engine, monkeypatch, capsys):
    """E14: an unknown id and an absent database are both refused, and nothing is created."""
    assert _follow(engine, "nope") == 4
    assert ("final state: refused\nreason: unknown program: nope\n"
            in capsys.readouterr().out)
    absent = tmp_path / "absent.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{absent}")
    reset_config()
    assert _follow(None, "nope") == 4
    out = capsys.readouterr().out
    assert "final state: refused\nreason: program nope could not be read: " in out
    assert not absent.exists()
    assert not (tmp_path / "state").exists()


@pytest.mark.parametrize(("status", "gate"), [
    (RunStatus.awaiting_approval, {"kind": SHIP_GATE_KIND, "issue_ids": ["a"]}),
    (RunStatus.resource_paused, {"kind": MERGE_POLICY_HOLD_KIND}),
])
def test_recorded_approval_not_yet_claimed_is_not_held(engine, status, gate):
    """E13: an approval kept while the old process is still being reaped is waited through."""
    _seed_edge(engine)
    _add_run(engine, "b", RunStatus.done)
    run_id = _add_run(engine, "a", status, pending_gate=gate, pause_state={"a": {}})
    runner = _FakeRunner()
    runner._runs[run_id] = SimpleNamespace(status=RunnerRunStatus.RUNNING)
    assert approve_wait(engine, runner, "a", now=time.time,
                        shown_commits={"a": "abc"}) is ApprovalOutcome.DEFERRED
    assert _follow(
        engine, sleep=lambda _s: _set_run(engine, run_id, status=RunStatus.done)) == 0


@pytest.mark.parametrize("options", [[], ["--brief", "brief.json", "--program", "p"]])
def test_brief_and_program_id_are_exclusive(options):
    """Scenario 5: the command takes a brief or an existing program, never both or neither."""
    with pytest.raises(SystemExit) as stopped:
        main(["run-program", *options], transport=_no_model)
    assert stopped.value.code == 2


def test_interrupted_follow_by_id_names_the_status_command(engine, capsys):
    """Scenario 5: Ctrl-C while following by id says how to look at the program later."""
    _seed_edge(engine)
    _add_run(engine, "a", RunStatus.queued)

    def _interrupt(_seconds):
        raise KeyboardInterrupt

    assert _follow(engine, sleep=_interrupt) == 130
    assert "status --program p" in capsys.readouterr().err


def _progress(err: str) -> list[str]:
    return [line for line in err.splitlines() if line.startswith("issue ")]


def test_follow_by_id_prints_one_line_per_status_change(engine, capsys):
    """Scenario 5: following by id prints each status of a run once, apart from the result."""
    liveness.write_beat("reconciler")
    with Session(engine) as session:
        session.add(ProgramSource(program_id="p"))
        session.add(ProgramNode(program_id="p", issue_id="a"))
        session.commit()
    run_id = _add_run(engine, "a", RunStatus.queued)
    statuses = iter([RunStatus.queued, RunStatus.running, RunStatus.running,
                     RunStatus.running, RunStatus.done])
    assert _follow(
        engine, sleep=lambda _s: _set_run(engine, run_id, status=next(statuses))) == 0
    captured = capsys.readouterr()
    assert _progress(captured.err) == [
        "issue a: run run-a is queued",
        "issue a: run run-a is running",
        "issue a: run run-a is done",
    ]
    assert captured.out == ("program: p\nfinal state: finished\nreason: 1 issue(s) done\n"
                            "pull request: none recorded\n")


def test_follow_from_a_brief_prints_the_same_lines(tmp_path, engine, capsys):
    """Scenario 5: the follow of a brief a server took over prints the same status lines."""
    liveness.write_beat("reconciler")
    issues, sleeps = [], []

    def _server_works(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 1:
            program_id = _program_id(engine)
            with Session(engine) as session:
                [edge] = list_edges(session, program_id)
                issues.extend([edge.from_issue_id, edge.to_issue_id])
                for n, issue in enumerate(issues):
                    session.add(Run(run_id=f"r{n}", user_id="u", program_id=program_id,
                                    plane_issue_id=issue, status=RunStatus.queued,
                                    created_ts=float(n)))
                session.commit()
        elif len(sleeps) == 2:
            for run_id in ("r0", "r1"):
                _set_run(engine, run_id, status=RunStatus.done)

    assert _cli(tmp_path, engine, ScriptedSpawn(engine), sleep=_server_works) == 0
    first, second = issues
    assert _progress(capsys.readouterr().err) == [
        f"issue {first}: run r0 is queued",
        f"issue {second}: run r1 is queued",
        f"issue {first}: run r0 is done",
        f"issue {second}: run r1 is done",
    ]


def test_each_run_is_tracked_by_its_own_id(engine, capsys):
    """Scenario 5: runs sharing an issue, or without one, each get their own status lines."""
    _seed_edge(engine)
    with Session(engine) as session:
        for n, (run_id, issue, status) in enumerate([
                ("a1", "a", RunStatus.failed), ("a2", "a", RunStatus.queued),
                ("b1", "b", RunStatus.queued), ("x1", None, RunStatus.queued)]):
            session.add(Run(run_id=run_id, user_id="u", program_id="p", plane_issue_id=issue,
                            status=status, created_ts=float(n)))
        session.commit()
    polls = []

    def _sleep(_seconds):
        polls.append(_progress(capsys.readouterr().err))
        if len(polls) == 1:
            _set_run(engine, "b1", status=RunStatus.running)
        elif len(polls) == 3:
            with Session(engine) as session:
                set_hold(session, program_id="p", reason="stop")

    outcome = follow_program(engine, "p", sleep=_sleep, server_live=lambda: True)
    assert outcome.state is FinalState.held
    assert polls == [
        ["issue a: run a1 is failed", "issue a: run a2 is queued",
         "issue b: run b1 is queued", "issue not recorded: run x1 is queued"],
        ["issue b: run b1 is running"],
        [],
    ]
    assert _progress(capsys.readouterr().err) == []
