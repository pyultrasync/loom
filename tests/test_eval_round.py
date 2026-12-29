"""Evaluation round command (loom.eval_round). SIM: test-infra.

Hermetic: a tmp root with two briefs, a seeded git sandbox with a bare origin, a canned
planner transport, the local board and the real Runner with a scripted spawn.
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pytest
from sqlmodel import Session, select

from loom import eval_round, liveness
from loom.config import reset_config
from loom.eval_seed import lay_seed
from loom.plan.contracts import IssueSpec, PlanReviewVerdict, ProgramBrief, ProgramPlan
from loom.plan.edges import ProgramSource
from loom.plan.program_run import FinalState, ProgramOutcome
from loom.runner import Runner
from loom.storage import RunStatus, User, init_db, make_engine
from loom.workspace.git import run_git
from tests.conftest import IDENT
from tests.test_plan_run_program import ScriptedSpawn

pytestmark = pytest.mark.unit

_DONE = {"status": RunStatus.done}
_PROGRAMS = ("alpha", "beta")


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "checkpoints.sqlite"))
    monkeypatch.setenv("LOOM_PROGRAM_LEASE_DIR", str(tmp_path / "leases"))
    monkeypatch.setattr(liveness, "LIVENESS_DIR", tmp_path / "liveness")
    monkeypatch.setattr(eval_round, "load_env", lambda: None)
    reset_config()
    yield
    reset_config()


@pytest.fixture
def engine(tmp_path):
    init_db(e := make_engine(f"sqlite:///{tmp_path}/program.db"))
    with Session(e) as session:
        session.add(User(id="u", provider_user_id="u", login="u"))
        session.commit()
    return e


@pytest.fixture(autouse=True)
def root(tmp_path, monkeypatch) -> Path:
    """A repository root holding the evaluation document and its two briefs of record."""
    path = tmp_path / "root"
    (path / "docs").mkdir(parents=True)
    (path / "briefs").mkdir()
    refs = [f"briefs/{name}.json" for name in _PROGRAMS]
    (path / "docs" / "EVALUATION.md").write_text(
        "# Evaluation\n\n```eval-briefs\n" + "\n".join(refs) + "\n```\n")
    for name, ref in zip(_PROGRAMS, refs, strict=True):
        brief = ProgramBrief(goal=f"{name} goal", config_answers={"program": name})
        (path / ref).write_text(brief.model_dump_json(exclude_unset=True))
    monkeypatch.setattr(eval_round, "_ROOT", path)
    return path


def _sandbox(tmp_path: Path, seed_round: str | None = "r1") -> Path:
    """A checkout of a bare origin, seeded and pushed for `seed_round` (None = no seed)."""
    bare, checkout = tmp_path / "origin.git", tmp_path / "sandbox"
    run_git(["init", "--bare", "-b", "main", str(bare)])
    run_git(["init", "-b", "main", str(checkout)])
    run_git(["-C", str(checkout), "remote", "add", "origin", str(bare)])
    if seed_round is not None:
        lay_seed(checkout, seed_round)
        run_git(["-C", str(checkout), "add", "-A"])
        run_git(["-C", str(checkout), *IDENT, "commit", "-m", "seed"])
        run_git(["-C", str(checkout), "push", "-u", "origin", "main"])
    return checkout


class FakeTransport:
    """Canned planner; answers 'not json' to any prompt that carries `unparseable`."""

    def __init__(self, unparseable: str | None = "alpha goal") -> None:
        self.unparseable, self.calls = unparseable, []

    def __call__(self, prompt):
        self.calls.append(prompt)
        if self.unparseable and self.unparseable in prompt["user_payload"]:
            return "not json"
        if "PLAN_REVIEWER" in prompt["system_brief"]:
            return PlanReviewVerdict(approved=True).model_dump_json()
        issues = [
            IssueSpec(title=title, need="need text", complexity="standard", model_hint="opus",
                      priority="high", acceptance=["a1"], estimate_pts=1, scope_tag="s")
            for title in ("first", "second")]
        return ProgramPlan(brief=ProgramBrief(goal="planned"), issues=issues,
                           edges=[(0, 1)]).model_dump_json()


def _round(tmp_path, checkout, engine, transport, spawn) -> int:
    return eval_round.main(
        ["1", str(checkout), "--user", "u"], transport=transport, engine=engine,
        runner=Runner(per_user_max_parallel=1, spawn=spawn), sleep=lambda _s: None,
        battery_root=tmp_path / "battery", proof_dir=tmp_path / "proofs")


def _round_dir(tmp_path: Path) -> Path:
    return tmp_path / "state" / "eval-rounds" / "r1"


def _recorded(tmp_path: Path) -> list[dict]:
    return json.loads((_round_dir(tmp_path) / "manifest.json").read_text())["programs"]


def test_full_round_records_every_program_in_order(tmp_path, engine):
    """SIM test-infra: a refused program is recorded and the next one still runs."""
    spawn = ScriptedSpawn(engine, _DONE, _DONE)
    assert _round(tmp_path, _sandbox(tmp_path), engine, FakeTransport(), spawn) == 0
    alpha, beta = _recorded(tmp_path)
    assert (alpha["program"], alpha["final_state"], alpha["program_id"]) == (
        "alpha-r1", "refused", "")
    assert "planner_unparseable" in alpha["reason"]
    assert (beta["program"], beta["final_state"]) == ("beta-r1", "finished")
    assert beta["program_id"]
    times = [datetime.fromisoformat(row[key])
             for row in (alpha, beta) for key in ("started_at", "ended_at")]
    assert times == sorted(times)
    assert len(spawn.run_ids) == 2


def test_round_writes_copies_and_leaves_briefs_of_record(tmp_path, engine, root):
    """SIM test-infra: the round fills copies in the state directory, never the originals."""
    before = {p.name: p.read_bytes() for p in (root / "briefs").iterdir()}
    checkout = _sandbox(tmp_path)
    spawn = ScriptedSpawn(engine, _DONE, _DONE)
    assert _round(tmp_path, checkout, engine, FakeTransport(), spawn) == 0
    assert {p.name: p.read_bytes() for p in (root / "briefs").iterdir()} == before
    for name in _PROGRAMS:
        copy = ProgramBrief.model_validate_json(
            (_round_dir(tmp_path) / f"{name}-r1.json").read_text())
        assert copy.goal == f"{name} goal"
        assert copy.config_answers == {
            "program": f"{name}-r1", "repo": str(tmp_path / "origin.git"),
            "checkout": str(checkout.resolve()), "user_id": "u"}


@pytest.mark.parametrize("seed_round", [None, "r2"])
def test_sandbox_without_this_rounds_seed_is_refused(tmp_path, engine, capsys, seed_round):
    """SIM test-infra: no seed, or another round's seed, stops before any write or call."""
    transport = FakeTransport()
    with pytest.raises(SystemExit) as exc:
        _round(tmp_path, _sandbox(tmp_path, seed_round), engine, transport,
               ScriptedSpawn(engine))
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "evaluation seed" in err and "pyproject.toml" in err
    assert transport.calls == []
    with Session(engine) as session:
        assert session.exec(select(ProgramSource)).all() == []
    assert not (tmp_path / "state" / "eval-rounds").exists()


def test_same_round_twice_is_refused(tmp_path, engine, capsys):
    """SIM test-infra: a recorded round is never run again or overwritten."""
    checkout = _sandbox(tmp_path)
    spawn = ScriptedSpawn(engine, _DONE, _DONE)
    assert _round(tmp_path, checkout, engine, FakeTransport(), spawn) == 0
    manifest = (_round_dir(tmp_path) / "manifest.json").read_bytes()
    second = FakeTransport()
    with pytest.raises(SystemExit) as exc:
        _round(tmp_path, checkout, engine, second, ScriptedSpawn(engine))
    assert exc.value.code == 2
    assert "already run" in capsys.readouterr().err
    assert second.calls == []
    assert (_round_dir(tmp_path) / "manifest.json").read_bytes() == manifest


def test_interrupt_keeps_the_finished_programs(tmp_path, engine, capsys):
    """SIM test-infra: Ctrl-C in the second program returns 130 and records only the first."""
    scripted = ScriptedSpawn(engine, _DONE, _DONE)

    def _spawn(body, run_id):
        if len(scripted.run_ids) == 2:
            raise KeyboardInterrupt
        return scripted(body, run_id)

    transport = FakeTransport(unparseable=None)
    assert _round(tmp_path, _sandbox(tmp_path), engine, transport, _spawn) == 130
    [row] = _recorded(tmp_path)
    assert (row["program"], row["final_state"]) == ("alpha-r1", "finished")
    assert "stopped at beta-r1" in capsys.readouterr().err


def test_each_program_goes_through_run_program(tmp_path, engine, monkeypatch):
    """SIM test-infra: one run-program call per brief, in document order, and the manifest
    names the earlier programs before the next call starts."""
    calls, recorded_at_start = [], []

    def _run_program(argv, *, on_outcome, **_seams):
        recorded_at_start.append([r["program"] for r in _recorded(tmp_path)] if calls else [])
        calls.append(argv)
        on_outcome(ProgramOutcome(FinalState.held, "waiting"), "pid")
        return 3

    monkeypatch.setattr(eval_round, "plan_main", _run_program)
    spawn = ScriptedSpawn(engine)
    assert _round(tmp_path, _sandbox(tmp_path), engine, FakeTransport(), spawn) == 0
    assert calls == [["run-program", "--brief", str(_round_dir(tmp_path) / f"{name}-r1.json")]
                     for name in _PROGRAMS]
    assert recorded_at_start == [[], ["alpha-r1"]]
    assert [r["final_state"] for r in _recorded(tmp_path)] == ["held", "held"]
