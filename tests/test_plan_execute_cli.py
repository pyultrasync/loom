"""B58 completion — `python -m loom.plan execute` CLI + production Launch binding.
Hermetic: fake create_run / runner / poll_status + FakePlane; no real sleep, no live
Plane/model. SIMULATION nearest matrix row: scenario 5 (wave/DAG composition).
"""
from __future__ import annotations

import pytest
from sqlmodel import Session as DBSession
from sqlmodel import select

from loom.core.events import EventLedger
from loom.plan.__main__ import main
from loom.plan.contracts import IssueSpec, ProgramBrief, ProgramPlan, RunBrief, UseCase
from loom.plan.execute_bindings import (
    MissingTargetRepoError,
    resolve_repo,
    runner_launch,
)
from loom.plan.executor import LaunchOutcome
from loom.plan.lease import lease_path
from loom.plan.persist import persist_plan
from loom.storage import Run, RunStatus, init_db, make_engine
from tests.fakes.plane import FakePlane

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _hermetic_lease_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("LOOM_PROGRAM_LEASE_DIR", str(tmp_path / "leases"))


def _issue(title):
    return IssueSpec(
        title=title, need=f"need-{title}", complexity="standard", model_hint="haiku",
        priority="none", acceptance=[f"acc-{title}"], estimate_pts=1, scope_tag="s",
    )


def _env():
    engine = make_engine("sqlite:///:memory:")
    init_db(engine)
    return engine, FakePlane()


def _diamond(engine, plane):
    plan = ProgramPlan(
        brief=ProgramBrief(goal="g", config_answers={"program": "g"}),
        issues=[_issue("A"), _issue("B"), _issue("C"), _issue("D")],
        edges=[(0, 1), (0, 2), (1, 3), (2, 3)],
    )
    res = persist_plan(plan, plane, engine)
    return res.program_id, res.issue_ids


class FakeRunner:
    def __init__(self):
        self.submits = []

    def submit(self, user_id, run_id, body):
        self.submits.append((user_id, run_id, body))


def _brief_file(tmp_path, config_answers):
    p = tmp_path / "brief.json"
    p.write_text(
        ProgramBrief(goal="g", config_answers=config_answers).model_dump_json()
    )
    return str(p)


def test_resolve_repo_blocks_loud_on_missing():
    with pytest.raises(MissingTargetRepoError):
        resolve_repo({})
    with pytest.raises(MissingTargetRepoError):
        resolve_repo({"repo": "   "})
    assert resolve_repo({"repo": "acme/widget"}) == "acme/widget"


def test_execute_missing_repo_exits_nonzero_and_submits_nothing(tmp_path, capsys):
    engine, plane = _env()
    runner = FakeRunner()
    code = main(
        ["execute", "--program", "p", "--brief", _brief_file(tmp_path, {})],
        engine=engine, plane_client=plane, runner=runner,
    )
    assert code == 1
    assert "repo" in capsys.readouterr().err
    assert runner.submits == []


def test_runner_launch_polls_to_terminal_via_injected_sleep():
    statuses = iter([RunStatus.running, RunStatus.running, RunStatus.done])
    runner = FakeRunner()
    sleeps = []

    def fake_create_run(engine, rnr, *, user_id, repo_url, need, now, program_id=None, plane_issue_id=None, brief=None):
        rnr.submit(user_id, "r1", need)
        return "r1"

    launch = runner_launch(
        None, runner, user_id="u", repo_url="acme/widget", now=lambda: 0.0,
        poll_status=lambda run_id: next(statuses),
        sleep=lambda s: sleeps.append(s), create_run=fake_create_run,
        emit_prefix=lambda _r: None,
    )
    out = launch("i1", "name", "<p>html</p>")
    assert out.success is True and out.issue_id == "i1"
    assert runner.submits == [("u", "r1", "[repo: widget]\nname\n\nhtml")]
    assert len(sleeps) == 2  # polled twice while running, no real sleep


@pytest.mark.usefixtures("plane_board")
def test_launch_threads_brief_onto_run_row(tmp_path):
    """loom-run-ledger-brief-diagnosis-fix: the production launch path threads a
    typed RunBrief through the REAL create_run + storage, so a briefed program's
    run row carries a non-None brief (program slug + use_cases) — the field
    _make_satisfied_probe reads to wire the probe. Regression for efed6eeb
    (brief=NULL). SIMULATION scenario 5."""
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    runner = FakeRunner()
    rb = RunBrief(program="loom-program-observability",
                  use_cases=[UseCase(id="uc-1", actor="a", scenario="s",
                                     expected_outcome="o")])
    launch = runner_launch(
        engine, runner, user_id="u", repo_url="/tmp/repo", now=lambda: 10.0,
        poll_status=lambda _rid: RunStatus.done, sleep=lambda s: None,
        program_id="prog1", run_brief=rb,
    )
    out = launch("issueX", "name", "<p>brief</p>")
    assert out.success is True
    with DBSession(engine) as s:
        run = s.exec(select(Run).where(Run.program_id == "prog1")).one()
    assert run.brief is not None
    assert run.brief["program"] == "loom-program-observability"
    assert run.brief["use_cases"][0]["id"] == "uc-1"


@pytest.mark.usefixtures("plane_board")
def test_launch_stamps_program_and_issue_on_run_row(tmp_path):
    """program-linkage: the production launch path threads (program_id, issue_id)
    through the REAL create_run + real storage, so the run row is non-NULL on both.
    Local repo path needs no creds/network. SIMULATION scenario 5."""
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    runner = FakeRunner()
    launch = runner_launch(
        engine, runner, user_id="u", repo_url="/tmp/repo", now=lambda: 10.0,
        poll_status=lambda _rid: RunStatus.done, sleep=lambda s: None,
        program_id="prog1",
    )
    out = launch("issueX", "name", "<p>brief</p>")
    assert out.success is True
    with DBSession(engine) as s:
        run = s.exec(select(Run).where(Run.program_id == "prog1")).one()
    assert run.program_id == "prog1"
    assert run.plane_issue_id == "issueX"


def test_runner_launch_terminal_failure_is_high_severity():
    launch = runner_launch(
        None, FakeRunner(), user_id="u", repo_url="r", now=lambda: 0.0,
        poll_status=lambda run_id: RunStatus.failed,
        sleep=lambda s: None, create_run=lambda *a, **k: "r1",
    )
    out = launch("i1", "n", "h")
    assert out.success is False and out.severity == "HIGH"


def test_runner_launch_unrecognized_status_fails_loud():
    launch = runner_launch(
        None, FakeRunner(), user_id="u", repo_url="r", now=lambda: 0.0,
        poll_status=lambda run_id: "bananas",
        sleep=lambda s: None, create_run=lambda *a, **k: "r1",
    )
    with pytest.raises(ValueError):
        launch("i1", "n", "h")


def test_dry_run_lists_order_and_submits_nothing(tmp_path, capsys):
    engine, plane = _env()
    pid, (a, _b, _c, d) = _diamond(engine, plane)
    runner = FakeRunner()
    code = main(
        ["execute", "--program", pid, "--brief",
         _brief_file(tmp_path, {"repo": "acme/widget"}), "--dry-run"],
        engine=engine, plane_client=plane, runner=runner,
    )
    assert code == 0
    out = capsys.readouterr().out
    assert a in out and d in out
    assert out.index(a) < out.index(d)  # topological: root before sink
    assert runner.submits == []


def test_execute_drives_diamond_in_dependency_order(tmp_path):
    engine, plane = _env()
    pid, _ids = _diamond(engine, plane)
    runner = FakeRunner()
    order = []

    def fake_create_run(engine, rnr, *, user_id, repo_url, need, now, program_id=None, plane_issue_id=None, brief=None):
        run_id = f"run-{len(order)}"
        order.append(run_id)
        rnr.submit(user_id, run_id, need)
        return run_id

    launch = runner_launch(
        engine, runner, user_id="u", repo_url="acme/widget", now=lambda: 0.0,
        poll_status=lambda run_id: RunStatus.done, sleep=lambda s: None,
        create_run=fake_create_run,
    )
    code = main(
        ["execute", "--program", pid, "--brief",
         _brief_file(tmp_path, {"repo": "acme/widget"})],
        engine=engine, plane_client=plane, runner=runner, launch=launch,
    )
    assert code == 0
    launched = [s[1] for s in runner.submits]
    assert len(launched) == 4  # A,B,C,D each launched exactly once
    assert launched[0] == "run-0"   # root A first
    assert launched[-1] == "run-3"  # sink D last


def test_execute_high_failure_escalates_program_halt(tmp_path):
    engine, plane = _env()
    plan = ProgramPlan(
        brief=ProgramBrief(goal="g", config_answers={"program": "g"}),
        issues=[_issue("A"), _issue("B")], edges=[(0, 1)],
    )
    res = persist_plan(plan, plane, engine)
    pid, (a, _b) = res.program_id, res.issue_ids
    ledger = EventLedger(tmp_path / "events.jsonl")

    def failing_launch(issue_id, name, brief_html):
        return LaunchOutcome(
            issue_id=issue_id, success=False, severity="HIGH", detail="boom"
        )

    code = main(
        ["execute", "--program", pid, "--brief",
         _brief_file(tmp_path, {"repo": "acme/widget"})],
        engine=engine, plane_client=plane, runner=FakeRunner(),
        launch=failing_launch, ledger=ledger,
    )
    assert code == 1
    rows = ledger.read()
    assert [r["kind"] for r in rows] == ["program_halt", "program_halt_recorded"]
    assert {r["run_id"] for r in rows} == {a}


def test_execute_refuses_held_program_and_proceeds_after_resume(tmp_path, capsys):
    """loom-plan-execute-hold-refusal: the execute path consults the shipped ProgramHold
    store at lease acquisition; a held program is refused with the typed program_held exit
    (code 3) carrying the hold reason — no lease held, no run started — and after the real
    resume verb the same path proceeds past the hold gate. Hold/resume set through the REAL
    `loom.plan hold`/`resume` verb code path against the real store. SIMULATION E13.
    """
    engine, plane = _env()
    pid, _ids = _diamond(engine, plane)
    lease_root = tmp_path / "leases"

    assert main(["hold", "--program", pid, "--reason", "disk full"], engine=engine) == 0

    runner = FakeRunner()
    launched = []

    def tracking_launch(issue_id, name, brief_html):
        launched.append(issue_id)
        return LaunchOutcome(issue_id=issue_id, success=True)

    argv = ["execute", "--program", pid, "--brief",
            _brief_file(tmp_path, {"repo": "acme/widget"})]
    code = main(argv, engine=engine, plane_client=plane, runner=runner,
                launch=tracking_launch)
    assert code == 3
    assert "disk full" in capsys.readouterr().err
    assert launched == [] and runner.submits == []
    assert not lease_path(lease_root, pid).exists()  # no lease held

    assert main(["resume", "--program", pid], engine=engine) == 0
    code2 = main(argv, engine=engine, plane_client=plane, runner=runner,
                 launch=tracking_launch)
    assert code2 == 0
    assert launched  # proceeded past the hold gate: the diamond's issues launched


def test_execute_calls_load_env(monkeypatch, tmp_path):
    import loom.plan.__main__ as M
    calls = []
    monkeypatch.setattr(M, "load_env", lambda: calls.append(True))
    engine, plane = _env()
    M.main(
        ["execute", "--program", "nope", "--brief",
         _brief_file(tmp_path, {"repo": "acme/widget"}), "--dry-run"],
        engine=engine, plane_client=plane, runner=FakeRunner(),
    )
    assert calls == [True]
