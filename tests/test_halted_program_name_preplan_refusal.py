"""halted-program-name-preplan-refusal — with HALTED_PROGRAM_NAME_PREPLAN_REFUSAL on,
`python -m loom.plan run` and `persist --plan` refuse a brief whose program slug + repo
match a DURABLY HALTED program (the save-time adoption match + edges.get_halt) before any
planner call or board write, with ONE typed halted_program_name_refused naming the
program, its halt reason and the ways forward. Knob off is byte-identical (today's silent
adoption). Hermetic: THE FakePlane + in-tmpdir SQLite + the injected transport, zero
network. SIMULATION nearest matrix row: scenario 5 (the program-planner substrate).
"""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy.exc import OperationalError
from sqlmodel import Session

import loom.plan.__main__ as M
from loom import config as config_mod
from loom.config import config
from loom.core.events import (
    EventLedger,
    event_halted_program_name_check_failed,
    event_halted_program_name_refused,
    event_program_project_adopted,
)
from loom.plan import persist
from loom.plan.__main__ import main
from loom.plan.contracts import ProgramBrief, ProgramPlan
from loom.plan.edges import record_halt
from loom.plan.persist import persist_plan, write_approved_plan
from loom.storage import init_db, make_engine
from tests.fakes.plane import FakePlane
from tests.test_plan_cli import _approved_json, _spec, _transport

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _pin_require_brief_checkout_off(monkeypatch):
    """REQUIRE_BRIEF_CHECKOUT defaults on (2026-11-16 rule); these briefs carry no target
    checkout, so the switch is pinned off per test to keep the checkout-less path."""
    from loom.config import reset_config
    monkeypatch.setenv("REQUIRE_BRIEF_CHECKOUT", "false")
    reset_config()


_REPO ="https://example.com/o/widget"
_OTHER_REPO = "https://example.com/o/other"
_SLUG = "halted-widget"
_KNOB = "HALTED_PROGRAM_NAME_PREPLAN_REFUSAL"


@pytest.fixture(autouse=True)
def _state(monkeypatch, tmp_path):
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "checkpoints.sqlite"))
    monkeypatch.delenv(_KNOB, raising=False)
    monkeypatch.setenv("PROGRAM_SINGLE_OWNER", "false")  # default-on; pinned off here
    config_mod.reset_config()
    yield
    config_mod.reset_config()


@pytest.fixture
def engine(tmp_path):
    eng = make_engine(f"sqlite:///{tmp_path}/h.db")
    init_db(eng)
    return eng


def _knob_on(monkeypatch):
    monkeypatch.setenv(_KNOB, "true")
    config_mod.reset_config()


def _brief(repo: str) -> ProgramBrief:
    return ProgramBrief(goal="Ship the widget", config_answers={"program": _SLUG, "repo": repo})


def _plan(repo: str) -> ProgramPlan:
    return ProgramPlan(brief=_brief(repo), issues=[_spec("first issue"), _spec("second issue")],
                       edges=[(0, 1)])


def _brief_file(tmp_path, repo: str = _REPO) -> str:
    p = tmp_path / "brief.json"
    p.write_text(_brief(repo).model_dump_json())
    return str(p)


def _counting(repo: str = _REPO):
    calls: list[dict] = []
    inner = _transport(_plan(repo).model_dump_json(), _approved_json())

    def _t(prompt):
        calls.append(prompt)
        return inner(prompt)

    return _t, calls


def _seed(engine, fake, repo: str, reason: str | None) -> str:
    """persist_plan a program for ``repo`` + _SLUG; record a durable halt unless reason
    is None. Returns the program_id."""
    result = persist_plan(_plan(repo), fake, engine)
    if reason is not None:
        with Session(engine) as session:
            record_halt(session, program_id=result.program_id, reason=reason,
                        halt_issue=result.issue_ids[0])
    return result.program_id


def _snap(fake):
    return (sorted(fake._projects), {k: len(v) for k, v in fake._issues.items()})


def _events(kind: str) -> list[dict]:
    path = Path(config().graph_checkpoint_path).parent / "events.jsonl"
    return [r for r in EventLedger(path).read() if r.get("kind") == kind]


def _ledger(tmp_path) -> EventLedger:
    return EventLedger(tmp_path / "events.jsonl")


def test_run_refuses_halted_name_before_planning(engine, tmp_path, monkeypatch, capsys):
    """Knob on + a durably halted program of the same slug on the same repo: `run` exits
    1 before any planner call or board write, with ONE typed refusal naming the program,
    its halt reason and both ways forward. SIMULATION scenario 5."""
    _knob_on(monkeypatch)
    fake = FakePlane()
    pid = _seed(engine, fake, _REPO, "high_severity_failure")
    before = _snap(fake)
    transport, calls = _counting()
    code = main(["run", "--brief", _brief_file(tmp_path)], transport=transport,
                plane_client=fake, engine=engine, ledger=_ledger(tmp_path))
    assert code == 1
    assert calls == []
    assert _snap(fake) == before
    refused = _events(event_halted_program_name_refused)
    assert len(refused) == 1
    detail = refused[0]["detail"]
    assert detail["command"] == "run"
    assert detail["halted_programs"][0]["program_id"] == pid
    assert detail["halted_programs"][0]["reason"] == "high_severity_failure"
    assert detail["ways_forward"] == [
        f"python -m loom.plan resume --program {pid}",
        "choose a new program name (config_answers['program'])",
    ]
    err = capsys.readouterr().err
    assert "refused" in err
    assert pid in err


def test_persist_refuses_halted_name_before_board_write(engine, tmp_path, monkeypatch):
    """Knob on: `persist --plan` of an approved artifact whose slug + repo match a halted
    program exits 1 with zero board writes and ONE typed refusal (command=persist).
    SIMULATION scenario 5."""
    _knob_on(monkeypatch)
    fake = FakePlane()
    _seed(engine, fake, _REPO, "high_severity_failure")
    before = _snap(fake)
    art = write_approved_plan(_plan(_REPO), state_dir=tmp_path)
    code = main(["persist", "--plan", str(art)], plane_client=fake, engine=engine)
    assert code == 1
    assert _snap(fake) == before
    refused = _events(event_halted_program_name_refused)
    assert len(refused) == 1
    assert refused[0]["detail"]["command"] == "persist"


@pytest.mark.usefixtures("plane_board")
def test_other_repo_halt_does_not_refuse(engine, tmp_path, monkeypatch):
    """Knob on: a halted program of the same slug on a DIFFERENT repo is not a match;
    `run` plans and exits 0 with no refusal. SIMULATION scenario 5."""
    _knob_on(monkeypatch)
    fake = FakePlane()
    _seed(engine, fake, _OTHER_REPO, "high_severity_failure")
    transport, calls = _counting()
    code = main(["run", "--brief", _brief_file(tmp_path)], transport=transport,
                plane_client=fake, engine=engine, ledger=_ledger(tmp_path))
    assert code == 0
    assert calls
    assert _events(event_halted_program_name_refused) == []


@pytest.mark.usefixtures("plane_board")
def test_not_halted_same_name_plans_and_adopts_as_today(engine, tmp_path, monkeypatch):
    """Knob on: a same-name program that is NOT halted is no refusal; `run` plans and
    adopts loom's own project exactly as today. SIMULATION scenario 5."""
    _knob_on(monkeypatch)
    fake = FakePlane()
    _seed(engine, fake, _REPO, None)
    transport, calls = _counting()
    code = main(["run", "--brief", _brief_file(tmp_path)], transport=transport,
                plane_client=fake, engine=engine, ledger=_ledger(tmp_path))
    assert code == 0
    assert calls
    assert _events(event_halted_program_name_refused) == []
    assert len(_events(event_program_project_adopted)) == 1


def test_knob_unset_or_blank_refuses_halted_name(engine, tmp_path, monkeypatch):
    """Default-on: unset or blank knob refuses a halted same-name program. SIMULATION scenario 5."""
    from loom.config import Config
    for raw in (None, "", "true"):
        if raw is None:
            monkeypatch.delenv(_KNOB, raising=False)
        else:
            monkeypatch.setenv(_KNOB, raw)
        assert Config().halted_program_name_preplan_refusal is True
    for raw in ("false", "0", "no", "off", " OFF "):
        monkeypatch.setenv(_KNOB, raw)
        assert Config().halted_program_name_preplan_refusal is False
    monkeypatch.delenv(_KNOB, raising=False)
    config_mod.reset_config()
    fake = FakePlane()
    _seed(engine, fake, _REPO, "high_severity_failure")
    before = _snap(fake)
    transport, calls = _counting()
    code = main(["run", "--brief", _brief_file(tmp_path)], transport=transport,
                plane_client=fake, engine=engine, ledger=_ledger(tmp_path))
    assert code == 1
    assert calls == []
    assert _snap(fake) == before
    assert len(_events(event_halted_program_name_refused)) == 1


@pytest.mark.usefixtures("plane_board")
def test_knob_off_regression_lock(engine, tmp_path, monkeypatch):
    """Knob explicitly off: a halted same-name program is NOT refused — `run` plans and silently
    adopts as today, with zero refused and zero check-failed events. SIMULATION
    scenario 5."""
    monkeypatch.setenv(_KNOB, "false")
    config_mod.reset_config()
    fake = FakePlane()
    _seed(engine, fake, _REPO, "high_severity_failure")
    transport, calls = _counting()
    code = main(["run", "--brief", _brief_file(tmp_path)], transport=transport,
                plane_client=fake, engine=engine, ledger=_ledger(tmp_path))
    assert code == 0
    assert calls
    assert _events(event_halted_program_name_refused) == []
    assert _events(event_halted_program_name_check_failed) == []
    assert len(_events(event_program_project_adopted)) == 1


def test_empty_halt_reason_renders_placeholder(engine, tmp_path, monkeypatch, capsys):
    """Knob on: a halt with an empty stored reason renders as HALT_REASON_MISSING in the
    event and on stderr, never an empty string. SIMULATION scenario 5."""
    _knob_on(monkeypatch)
    fake = FakePlane()
    _seed(engine, fake, _REPO, "")
    transport, _calls = _counting()
    code = main(["run", "--brief", _brief_file(tmp_path)], transport=transport,
                plane_client=fake, engine=engine, ledger=_ledger(tmp_path))
    assert code == 1
    refused = _events(event_halted_program_name_refused)
    assert len(refused) == 1
    assert refused[0]["detail"]["halted_programs"][0]["reason"] == persist.HALT_REASON_MISSING
    assert persist.HALT_REASON_MISSING in capsys.readouterr().err


def test_lookup_failure_is_typed_and_refuses(engine, tmp_path, monkeypatch):
    """Knob on: a halt lookup that raises SQLAlchemyError lands ONE typed
    halted_program_name_check_failed (disposition refused) and exits 1 before planning —
    fail closed, never a silent pass. SIMULATION scenario 5."""
    _knob_on(monkeypatch)

    def _boom(*_args, **_kwargs):
        raise OperationalError("select", {}, Exception("boom"))

    monkeypatch.setattr(M, "halted_name_matches", _boom)
    fake = FakePlane()
    transport, calls = _counting()
    code = main(["run", "--brief", _brief_file(tmp_path)], transport=transport,
                plane_client=fake, engine=engine, ledger=_ledger(tmp_path))
    assert code == 1
    assert calls == []
    failed = _events(event_halted_program_name_check_failed)
    assert len(failed) == 1
    assert failed[0]["detail"]["disposition"] == "refused"
    assert _events(event_halted_program_name_refused) == []


def test_halted_name_matches_reuses_adoption_match(engine):
    """halted_name_matches iterates own_program_sources (the save-time adoption match):
    same slug on another repo -> [], empty slug -> [], halted on the same repo -> one
    entry. SIMULATION scenario 5."""
    fake = FakePlane()
    pid = _seed(engine, fake, _REPO, "high_severity_failure")
    notes: list[dict] = []
    with Session(engine) as session:
        assert persist.halted_name_matches(session, repo=_OTHER_REPO, slug=_SLUG,
                                           ledger=notes.append) == []
        assert persist.halted_name_matches(session, repo=_REPO, slug="",
                                           ledger=notes.append) == []
        assert [s.program_id for s in persist.own_program_sources(
            session, repo=_REPO, slug=_SLUG, ledger=notes.append)] == [pid]
        matches = persist.halted_name_matches(session, repo=_REPO, slug=_SLUG,
                                              ledger=notes.append)
    assert len(matches) == 1
    assert matches[0]["program_id"] == pid
    assert matches[0]["reason"] == "high_severity_failure"
