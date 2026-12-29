"""Evaluation round record (`loom.plan round-record`, loom.eval_record). SIM: test-infra.

Hermetic: a tmp round directory, a tmp sqlite engine and tmp event ledgers. The committed
docs/EVALUATION.md and briefs/eval/*.json are read, never written.
"""
from __future__ import annotations

import json
import shutil
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlmodel import Session

from loom.config import reset_config
from loom.core.events import (
    EventLedger,
    event_planning_usage_record_failed,
    event_program_completion_battery_red,
    event_program_completion_proof_written,
    event_run_owner_resumed,
    event_ship_zero_checks_grace_expired,
)
from loom.eval_record import JUDGES, allowance, doc_bullets
from loom.eval_round import RoundManifest, RoundProgram, brief_refs
from loom.ledger_summary import RUN_FAILURE_KIND
from loom.plan import __main__ as plan_main
from loom.plan.edges import set_issue_advances
from loom.plan.program_run import FinalState
from loom.storage import QuotaLedger, Run, RunStatus, init_db, make_engine

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[1]
_DOC = _ROOT / "docs" / "EVALUATION.md"
_GREETER, _TODO = "eval-greeter-cli-r1", "eval-todo-store-r1"
_PROOF, _SCENARIOS, _MERGE, _HANDS = JUDGES
_AT = "2026-01-01T00:00:00+00:00"
_UNKNOWN = "**not determinable**"


def _now() -> float:
    return datetime(2026, 1, 1, tzinfo=UTC).timestamp()


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "checkpoints.sqlite"))
    reset_config()
    yield
    reset_config()


@pytest.fixture
def engine(tmp_path):
    init_db(e := make_engine(f"sqlite:///{tmp_path}/program.db"))
    return e


@pytest.fixture
def ledger(tmp_path) -> EventLedger:
    return EventLedger(tmp_path / "state" / "events.jsonl", now=_now)


def _manifest(tmp_path: Path, **greeter: object) -> Path:
    """Write the manifest of round r1 and its brief copies; `greeter` overrides fields of
    the greeter's entry."""
    round_dir = tmp_path / "state" / "eval-rounds" / "r1"
    round_dir.mkdir(parents=True)
    for name in (_GREETER, _TODO):
        shutil.copyfile(_ROOT / "briefs" / "eval" / f"{name.removesuffix('-r1')}.json",
                        round_dir / f"{name}.json")
    first = {"program": _GREETER, "program_id": "pid", "final_state": FinalState.finished,
             "reason": "", "started_at": _AT, "ended_at": "2026-01-01T01:00:00+00:00"}
    manifest = RoundManifest(round="r1", checkout="/sandbox", repo="o/sandbox", programs=[
        RoundProgram(**{**first, **greeter}),
        RoundProgram(program=_TODO, program_id="", final_state=FinalState.refused,
                     reason="planning escalated:\nplanner_unparseable",
                     started_at="2026-01-01T01:00:00+00:00",
                     ended_at="2026-01-01T01:30:00+00:00")])
    path = round_dir / "manifest.json"
    path.write_text(manifest.model_dump_json(), encoding="utf-8")
    return path


def _store_run(engine, status: RunStatus = RunStatus.done,
               delivery_ref: str = "o/sandbox#1") -> None:
    with Session(engine) as session:
        set_issue_advances(session, program_id="pid", issue_id="i1", advances=[])
        session.add(Run(run_id="run1", user_id="u", program_id="pid", status=status,
                        delivery_ref=delivery_ref, plane_issue_id="i1"))
        session.commit()


def _store_passing_greeter(engine, ledger: EventLedger) -> None:
    """The rows and the proof event of a passed greeter, plus the round's usage rows."""
    _store_run(engine)
    with Session(engine) as session:
        session.add_all([
            QuotaLedger(user_id="u", run_id=_GREETER, input_tokens=10, output_tokens=90,
                        cache_read_input_tokens=7),
            QuotaLedger(user_id="u", run_id="run1", input_tokens=100, output_tokens=900),
            QuotaLedger(user_id="u", run_id=_TODO, input_tokens=1, output_tokens=2),
            QuotaLedger(user_id="u", run_id="unrelated", input_tokens=5000, output_tokens=5000),
        ])
        session.commit()
    ledger.append(kind=event_program_completion_proof_written, run_id="pid",
                  detail={"green": 2, "total": 2})


def _record(manifest: Path, engine) -> tuple[list[str], list[str], list[str]]:
    """Run the command; returns the lines of (the round, the greeter, the todo store)."""
    assert plan_main.main(["round-record", str(manifest)], engine=engine) == 0
    text = manifest.with_name("record.md").read_text(encoding="utf-8")
    head, greeter_and_todo = text.split(f"\n## {_GREETER}\n")
    greeter, todo = greeter_and_todo.split(f"\n## {_TODO}\n")
    return head.splitlines(), greeter.splitlines(), todo.splitlines()


def _line(lines: list[str], start: str) -> str:
    """The single line that begins with `- <start>`, without that beginning."""
    [line] = [ln for ln in lines if ln.startswith(f"- {start}")]
    return line.removeprefix(f"- {start}").strip()


def test_record_of_a_passing_and_a_stopped_program(tmp_path, engine, ledger):
    """SIM test-infra: a passed program is met with citations, a planning stop is not judged."""
    _store_passing_greeter(engine, ledger)
    events = tmp_path / "state" / "events.jsonl"
    before = events.read_bytes()

    head, greeter, todo = _record(_manifest(tmp_path), engine)

    proof = f"event program_completion_proof_written run_id=pid at {_AT}"
    assert _line(greeter, _PROOF) == f"**met** [{proof}]"
    assert _line(greeter, _SCENARIOS) == f"**met** [{proof}: 2 of 2 scenarios green]"
    assert _line(greeter, _MERGE) == (
        "**met** [row runs run_id=run1 status=done delivery_ref=o/sandbox#1]")
    assert _line(greeter, _HANDS).startswith(_UNKNOWN)
    for criterion in JUDGES:
        assert _line(todo, criterion).startswith(_UNKNOWN)
    for section in (greeter, todo):
        assert _line(section, "Red-first.").startswith(_UNKNOWN)

    assert not [ln for ln in greeter if ln.startswith("- stopped at:")]
    assert _line(todo, "stopped at:") == "planning (manifest: no program was saved)"
    assert _line(todo, "recorded reason:") == "planning escalated: planner_unparseable"

    assert _line(greeter, "recorded tokens:") == "1,100 of 2,000,000 allowed per program: within"
    assert _line(head, "recorded tokens:") == "1,103 of 4,000,000 allowed per round: within"
    assert _line(head, "wall clock:") == "1:30:00 of 8:00:00 allowed per round: within"
    assert ("read 7 (partial: 1 of 2 calls reported it), written not determinable"
            in _line(greeter, "cache input"))
    assert events.read_bytes() == before


def test_missing_records_read_not_determinable(tmp_path, engine):
    """SIM test-infra: with nothing stored, no verdict and no figure is made up."""
    head, greeter, _todo = _record(_manifest(tmp_path, started_at=""), engine)

    for criterion in JUDGES:
        assert _line(greeter, criterion).startswith(_UNKNOWN)
    assert _line(greeter, "recorded tokens:") == "not determinable"
    assert _line(greeter, "wall clock:").startswith("not determinable")
    assert _line(head, "wall clock:") == "not determinable"
    assert _line(head, "event ledger:").endswith("(absent: no events read)")


def test_recorded_failures_are_not_met(tmp_path, engine, ledger):
    """SIM test-infra: each recorded failure turns its criterion to not met and is cited."""
    _store_passing_greeter(engine, ledger)
    ledger.append(kind=event_program_completion_battery_red, run_id="pid",
                  detail={"red": ["uc-greet-shout"]})
    ledger.append(kind=event_ship_zero_checks_grace_expired, run_id="run1")
    ledger.append(kind=event_run_owner_resumed, run_id="run1")
    ledger.append(kind=event_planning_usage_record_failed, run_id=_GREETER)

    _head, greeter, _todo = _record(_manifest(tmp_path), engine)

    red = f"event program_completion_battery_red run_id=pid at {_AT}"
    assert _line(greeter, _PROOF) == f"**not met** [{red}]"
    assert _line(greeter, _SCENARIOS) == f"**not met** [{red}: red uc-greet-shout]"
    assert _line(greeter, _MERGE) == (
        f"**not met** [event ship_zero_checks_grace_expired run_id=run1 at {_AT}: "
        "no CI check registered]")
    assert _line(greeter, _HANDS) == (
        f"**not met** [event run_owner_resumed run_id=run1 at {_AT}]")
    tokens = _line(greeter, "recorded tokens:")
    assert "partial" in tokens
    assert tokens.endswith("not determinable")


def test_failed_run_gives_stage_and_archived_events_count(tmp_path, engine):
    """SIM test-infra: a failure event already moved to the archive still names the stage."""
    _store_run(engine, RunStatus.failed, delivery_ref="")
    EventLedger(tmp_path / "state" / "events-archive.jsonl", now=_now).append(
        kind=RUN_FAILURE_KIND, run_id="run1", detail={"stage": "wave_ship"})

    _head, greeter, _todo = _record(
        _manifest(tmp_path, final_state=FinalState.failed), engine)

    assert _line(greeter, _MERGE) == (
        "**not met** [row runs run_id=run1 status=failed delivery_ref=(empty)]")
    assert _line(greeter, "stopped at:") == (
        f"wave_ship [event {RUN_FAILURE_KIND} run_id=run1 at {_AT}]")


def test_document_and_command_agree():
    """SIM test-infra: the committed document's criteria, programs and allowance are the ones
    the command knows."""
    doc = _DOC.read_text(encoding="utf-8")
    refs = brief_refs(doc)
    assert refs
    for ref in refs:
        stem = Path(ref).stem
        assert doc_bullets(doc, f"### {stem}") == list(JUDGES)
        brief = json.loads((_ROOT / ref).read_text(encoding="utf-8"))
        assert brief["config_answers"]["program"] == stem
    assert allowance(doc) == (2_000_000, 4_000_000, 28800)
    assert allowance("## 4. Allowance per round\n\nNothing stated.\n") == (None, None, None)


def test_help_lists_the_command(capsys):
    """SIM test-infra: the command is found from the planner's help."""
    with pytest.raises(SystemExit) as exc:
        plan_main.main(["--help"])
    assert exc.value.code == 0
    assert "round-record" in capsys.readouterr().out


@pytest.mark.parametrize("broken", ["database", "manifest"])
def test_unreadable_input_is_refused(tmp_path, capsys, broken):
    """SIM test-infra: an absent database or an invalid manifest is refused, nothing written."""
    manifest = _manifest(tmp_path)
    database = tmp_path / "program.db"
    engine = make_engine(f"sqlite:///{database}")
    if broken == "manifest":
        init_db(engine)
        manifest.write_text('{"round": "r1"}', encoding="utf-8")
    before = sorted(tmp_path.rglob("*"))

    assert plan_main.main(["round-record", str(manifest)], engine=engine) == 2

    assert capsys.readouterr().err.startswith("round-record refused: ")
    assert not manifest.with_name("record.md").exists()
    assert database.exists() == (broken == "manifest")
    assert sorted(tmp_path.rglob("*")) == before
