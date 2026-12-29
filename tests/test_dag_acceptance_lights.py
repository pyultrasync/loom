"""DAG use-case acceptance lights (program-dag-use-case-acceptance-lights, DARK).

SIMULATION scenario 5 (wave/DAG composition): with DAG_ACCEPTANCE_LIGHTS on, /ui/dag
shows one light per brief use case — pass / fail / not-yet-run — read from the program's
recorded battery ledger (same key + latest-wins rules as the program pages). Every
no-result path is a typed dag_acceptance_lights_skipped; knob off renders no lights
and fires no event. Fixtures are written ONLY through the real writers
(add_edge, upsert_program_node, set_program_source, record_red_status); the app is built
through the production configure_ui seam. In-tmpdir SQLite, no network, no Plane.
"""

from __future__ import annotations

import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlmodel import Session as DBSession

from loom.battery.scenario import ScenarioResult, record_red_status
from loom.config import config, reset_config
from loom.plan.contracts import ProgramBrief, UseCase
from loom.plan.edges import Edge, add_edge, set_program_source, upsert_program_node
from loom.programs import program_evidence
from loom.storage import init_db, make_engine
from loom.ui import dag_acceptance
from loom.ui.bus import EventBus
from loom.ui.routes import configure_ui

pytestmark = pytest.mark.unit

_USE_CASES = ("uc-pass", "uc-fail", "uc-none")


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "checkpoints.sqlite"))
    monkeypatch.setenv("LOOM_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("DAG_ACCEPTANCE_LIGHTS", raising=False)
    monkeypatch.setattr(program_evidence, "default_battery_root", lambda: tmp_path / "battery")
    reset_config()
    yield tmp_path
    reset_config()


def _client(tmp_path, monkeypatch):
    """Production-assembly client (same construction as
    tests/test_ui_programs_battery_status_parity.py)."""
    import loom.server.sessions as S
    import loom.ui.dag_panel as D
    import loom.ui.gate_panel as G
    import loom.ui.routes as R

    monkeypatch.setattr(R, "resolve_session", lambda *a, **k: object())
    monkeypatch.setattr(D, "resolve_session", lambda *a, **k: object())
    monkeypatch.setattr(S, "resolve_session", lambda *a, **k: object())
    monkeypatch.setattr(
        G, "read_gate_evidence", lambda _rid, **_k: {"run_id": _rid, "plans": []})
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    app = FastAPI()
    configure_ui(app, bus=EventBus(), engine=engine)
    return engine, TestClient(app, raise_server_exceptions=False)


def _seed(engine, *, with_source=True):
    with DBSession(engine) as db:
        add_edge(db, Edge(program_id="P", from_issue_id="A", to_issue_id="B"))
        for issue_id in ("A", "B"):
            upsert_program_node(
                db, program_id="P", issue_id=issue_id, need=f"need-{issue_id}",
                status="done", pr_url="")
        db.commit()
        if with_source:
            set_program_source(
                db,
                program_id="P",
                repo="r",
                brief_json=ProgramBrief(
                    goal="g",
                    config_answers={"program": "batt-p"},
                    use_cases=[
                        UseCase(id=i, actor="op", scenario="s", expected_outcome="o")
                        for i in _USE_CASES
                    ],
                ).model_dump_json(),
            )


def _write_battery():
    bdir = program_evidence.default_battery_root() / "batt-p"
    rows = (
        ("uc-pass", "red", "r"), ("uc-pass", "green", ""),
        ("uc-fail", "green", ""), ("uc-fail", "red", "r"),
        ("uc-orphan", "green", ""),
    )
    for sid, status, detail in rows:
        record_red_status(
            ScenarioResult(program_id="P", scenario_id=sid, theme="t", status=status,
                           detail=detail),
            battery_dir=bdir,
        )


def _events(tmp_path) -> list[dict]:
    path = tmp_path / "state" / "events.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]


def _of_kind(tmp_path, kind) -> list[dict]:
    return [e for e in _events(tmp_path) if e["kind"] == kind]


def _light(text, use_case_id) -> str:
    marker = f'data-use-case="{use_case_id}" data-light="'
    assert text.count(marker) == 1, use_case_id
    start = text.index(marker) + len(marker)
    return text[start:text.index('"', start)]


def test_lights_on_one_per_use_case(env, monkeypatch):
    """SIMULATION scenario 5: knob on → one light per brief use case, latest row wins
    (red→green = pass, green→red = fail, no row = not-yet-run); an orphan scenario with
    no use case renders nothing; one typed shown event carries the counts."""
    monkeypatch.setenv("DAG_ACCEPTANCE_LIGHTS", "true")
    reset_config()
    engine, client = _client(env, monkeypatch)
    _seed(engine)
    _write_battery()

    resp = client.get("/ui/dag")
    assert resp.status_code == 200
    assert resp.text.count("data-use-case=") == 3
    assert _light(resp.text, "uc-pass") == "pass"
    assert _light(resp.text, "uc-fail") == "fail"
    assert _light(resp.text, "uc-none") == "not-yet-run"
    assert "uc-orphan" not in resp.text

    shown = _of_kind(env, "dag_acceptance_lights_shown")
    assert len(shown) == 1
    assert shown[0]["detail"] == {
        "program_id": "P", "battery_key": "batt-p", "pass": 1, "fail": 1, "not_yet_run": 1}


def test_no_result_never_pass(env, monkeypatch):
    """SIMULATION scenario 5: knob on, no battery ledger written → every light is
    not-yet-run (never pass) and a typed skipped event names no-battery-result."""
    monkeypatch.setenv("DAG_ACCEPTANCE_LIGHTS", "true")
    reset_config()
    engine, client = _client(env, monkeypatch)
    _seed(engine)

    resp = client.get("/ui/dag")
    assert resp.status_code == 200
    for uc in _USE_CASES:
        assert _light(resp.text, uc) == "not-yet-run"
    assert 'data-light="pass"' not in resp.text

    skipped = _of_kind(env, "dag_acceptance_lights_skipped")
    assert len(skipped) == 1
    assert skipped[0]["detail"]["reason"] == "no-battery-result"


def test_unreadable_ledger_not_yet_run_typed(env, monkeypatch):
    """SIMULATION scenario 5: knob on, an unparseable ledger → all not-yet-run, the page
    still renders 200, and a typed skipped event names battery-unreadable."""
    monkeypatch.setenv("DAG_ACCEPTANCE_LIGHTS", "true")
    reset_config()
    engine, client = _client(env, monkeypatch)
    _seed(engine)
    bdir = env / "battery" / "batt-p"
    bdir.mkdir(parents=True)
    (bdir / "red_status.jsonl").write_text("not json\n", encoding="utf-8")

    resp = client.get("/ui/dag")
    assert resp.status_code == 200
    for uc in _USE_CASES:
        assert _light(resp.text, uc) == "not-yet-run"
    assert 'data-light="pass"' not in resp.text

    skipped = _of_kind(env, "dag_acceptance_lights_skipped")
    assert len(skipped) == 1
    assert skipped[0]["detail"]["reason"] == "battery-unreadable"


def test_no_program_source_typed_skip(env, monkeypatch):
    """SIMULATION scenario 5: knob on, a program with edges/nodes but no persisted
    source → no lights, a typed skipped event names no-program-source."""
    monkeypatch.setenv("DAG_ACCEPTANCE_LIGHTS", "true")
    reset_config()
    engine, client = _client(env, monkeypatch)
    _seed(engine, with_source=False)

    resp = client.get("/ui/dag")
    assert resp.status_code == 200
    assert "data-use-case=" not in resp.text

    skipped = _of_kind(env, "dag_acceptance_lights_skipped")
    assert len(skipped) == 1
    assert skipped[0]["detail"]["reason"] == "no-program-source"


def test_light_for_exact():
    """SIMULATION scenario 5: light state is exact equality — no row is not-yet-run,
    exactly 'green' is pass, any other recorded status (even '') is fail."""
    assert dag_acceptance.light_for(None) == "not-yet-run"
    assert dag_acceptance.light_for("green") == "pass"
    assert dag_acceptance.light_for("red") == "fail"
    assert dag_acceptance.light_for("") == "fail"


def test_lights_default_on_when_unset(env, monkeypatch):
    """SIMULATION scenario 5: knob unset (the default) → one labelled light per brief use
    case with pass, fail and not-yet-run each represented, and one typed shown event."""
    engine, client = _client(env, monkeypatch)
    _seed(engine)
    _write_battery()

    resp = client.get("/ui/dag")
    assert resp.status_code == 200
    assert resp.text.count("data-use-case=") == 3
    assert _light(resp.text, "uc-pass") == "pass"
    assert _light(resp.text, "uc-fail") == "fail"
    assert _light(resp.text, "uc-none") == "not-yet-run"
    assert len(_of_kind(env, "dag_acceptance_lights_shown")) == 1


@pytest.mark.parametrize("raw", ["", "true", "1", " TRUE "])
def test_resolver_on_for_unset_blank_and_on_words(env, monkeypatch, raw):
    """SIMULATION scenario 5: unset and blank resolve ON; only an off word turns it off."""
    assert config().dag_acceptance_lights is True
    monkeypatch.setenv("DAG_ACCEPTANCE_LIGHTS", raw)
    reset_config()
    assert config().dag_acceptance_lights is True


@pytest.mark.parametrize("raw", ["false", "0", "no", "off", "OFF", " False "])
def test_knob_off_inert(env, monkeypatch, raw):
    """SIMULATION scenario 5: knob explicitly off → use_case_lights is never called, the
    view model keeps exactly its pre-change keys, the page shows no light, no event fires."""
    import loom.ui.dag_panel as D

    monkeypatch.setenv("DAG_ACCEPTANCE_LIGHTS", raw)
    reset_config()
    assert config().dag_acceptance_lights is False
    engine, client = _client(env, monkeypatch)
    _seed(engine)
    _write_battery()

    def _boom(*_a, **_k):
        raise AssertionError("use_case_lights called with the knob off")

    monkeypatch.setattr(dag_acceptance, "use_case_lights", _boom)

    resp = client.get("/ui/dag")
    assert resp.status_code == 200
    dag = D.read_dag(engine)
    assert dag["programs"]
    for program in dag["programs"]:
        assert set(program) == {"program_id", "layers", "nodes"}
    assert "data-use-case=" not in resp.text
    assert not [e for e in _events(env) if e["kind"].startswith("dag_acceptance_")]
