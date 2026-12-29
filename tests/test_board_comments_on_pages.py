"""board-comments-on-run-program-pages — with the dark BOARD_COMMENTS_ON_PAGES switch on, the
run page (/runs/{run_id}) and the program page (/ui/programs/{program_id}) show the comments the
local board holds for their issue(s), HTML-escaped; every skip or failed read is a typed event and
the page still renders. With the switch off both pages make no board read and are byte-identical.

SIMULATION E8/E12: the pause-remedy comment a board carries ("raise X & resume") is visible on
the pages an operator watches. Hermetic — tmp SQLite, tmp ledger, no network, no Plane."""
from __future__ import annotations

import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from jinja2 import Environment
from sqlmodel import Session as DBSession

from loom.config import reset_config
from loom.local_board import LocalBoard
from loom.plan.edges import upsert_program_node
from loom.plane.schemas import IssueCreate, PlaneAPIError, ProjectCreate
from loom.server.sessions import SESSION_COOKIE, create_session
from loom.server.ui import _BADGE_CLASS, _BASE_CSS, register_ui
from loom.storage import Run, RunStatus, User, init_db, make_engine
from loom.ui.bus import EventBus
from loom.ui.routes import configure_ui

pytestmark = pytest.mark.unit

_COMMENT = "Raise RUN_BUDGET_TOKENS & resume <b>now</b>"
_ESCAPED = "Raise RUN_BUDGET_TOKENS &amp; resume &lt;b&gt;now&lt;/b&gt;"
_SWITCH = "BOARD_COMMENTS_ON_PAGES"

# The run page template without its board comments block.
_PRE_CHANGE_DETAIL_TEMPLATE = """<!doctype html>
<html><head><title>loom — run {{ run_id }}</title><style>{{ css }}</style></head>
<body>
<h1>Run {{ run_id }}</h1>
<p><span class="badge {{ badge }}">{{ status }}</span></p>{% if approve_url %}
<form method="post" action="{{ approve_url }}"><button type="submit">Approve</button></form>{% endif %}
<p>repo: {{ repo_url }}</p>
<p>need:</p>
<pre>{{ need }}</pre>
{% if not events %}
<p>No events recorded for this run.</p>
{% endif %}
{% if pause_state or pending_gate or events %}
<details><summary>Technical details</summary>
{% if pause_state %}
<h2>Pause state</h2>
<pre>{{ pause_state }}</pre>
{% endif %}
{% if pending_gate %}
<h2>Pending gate</h2>
<pre>{{ pending_gate }}</pre>
{% endif %}
{% if events %}
<h2>Log tail</h2>
<pre>{% for line in events %}{{ line }}
{% endfor %}</pre>
{% endif %}
</details>
{% endif %}
<p><a href="/runs">back to runs</a> · live: <a href="/runs/{{ run_id }}/events">/runs/{{ run_id }}/events</a></p>
</body></html>
"""


def _env(monkeypatch, *, switch: bool, local: bool) -> None:
    if switch:
        monkeypatch.setenv(_SWITCH, "true")
    else:
        monkeypatch.setenv(_SWITCH, "false")
    if local:
        monkeypatch.setenv("BOARD_BACKEND", "local")
    else:
        monkeypatch.delenv("BOARD_BACKEND", raising=False)
    reset_config()


def _seed_board(engine, *comments: str) -> tuple[str, str]:
    board = LocalBoard(engine)
    project = board.create_project(ProjectCreate(name="Board", identifier="BRD"))
    issue = board.create_issue(project.id, IssueCreate(name="node"))
    for text in comments:
        board.create_comment(project.id, issue.id, text)
    return project.id, issue.id


def _events(path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _board_events(path) -> list[dict]:
    return [e for e in _events(path) if e["kind"].startswith("board_comments_")]


@pytest.fixture
def run_rig(monkeypatch, tmp_path):
    """Run page: bare FastAPI + register_ui (pattern of test_run_page_approve_button)."""
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "checkpoints.sqlite"))
    _env(monkeypatch, switch=False, local=False)
    engine = make_engine(f"sqlite:///{tmp_path}/ui.db")
    init_db(engine)
    user = User(provider_user_id="pid-owner", login="owner")
    user_id = user.id
    with DBSession(engine) as db:
        db.add(user)
        db.commit()
    token = create_session(engine, user_id, ttl_hours=1)
    events = tmp_path / "events.jsonl"
    app = FastAPI()
    register_ui(app, engine=engine, events_path=events)
    client = TestClient(app)
    client.cookies.set(SESSION_COOKIE, token)

    def seed_run(program_id: str | None, issue_id: str | None) -> str:
        run = Run(user_id=user_id, status=RunStatus.running, need="ship it",
                  repo_url="https://github.com/a/r", program_id=program_id,
                  plane_issue_id=issue_id)
        run_id = run.run_id
        with DBSession(engine) as db:
            db.add(run)
            db.commit()
        return run_id

    yield {"engine": engine, "client": client, "events": events, "seed_run": seed_run}
    reset_config()


@pytest.fixture
def program_rig(monkeypatch, tmp_path):
    """Program page: production configure_ui assembly (pattern of test_ui_programs::_client)."""
    import loom.server.sessions as S
    import loom.ui.dag_panel as D
    import loom.ui.gate_panel as G
    import loom.ui.programs_router as PR
    import loom.ui.routes as R

    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "checkpoints.sqlite"))
    _env(monkeypatch, switch=False, local=False)
    for mod in (R, D, PR, S):
        monkeypatch.setattr(mod, "resolve_session", lambda *a, **k: object())
    monkeypatch.setattr(
        G, "read_gate_evidence", lambda _rid, **_k: {"run_id": _rid, "plans": []})
    engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
    init_db(engine)
    app = FastAPI()
    configure_ui(app, bus=EventBus(), engine=engine)
    client = TestClient(app, raise_server_exceptions=False)

    def seed_program(program_id: str, issue_id: str) -> None:
        with DBSession(engine) as db:
            db.add(Run(user_id="u", need="need", status=RunStatus.running,
                       program_id=program_id))
            upsert_program_node(db, program_id=program_id, issue_id=issue_id,
                                need="node-need", status="running", pr_url="")
            db.commit()

    yield {"engine": engine, "client": client, "seed_program": seed_program,
           "events": tmp_path / "state" / "events.jsonl"}
    reset_config()


def test_local_board_list_comments_insertion_order(tmp_path):
    """SIMULATION E8/E12 — list_comments returns an issue's comments in insertion order;
    an unknown issue is a loud PlaneAPIError 404, never an empty list."""
    engine = make_engine(f"sqlite:///{tmp_path}/b.db")
    init_db(engine)
    pid, iid = _seed_board(engine, "second-alpha", "first-zulu")
    listed = LocalBoard(engine).list_comments(pid, iid)
    assert listed.count == 2
    assert [c.comment_html for c in listed.results] == ["second-alpha", "first-zulu"]
    assert all(c.issue == iid and c.project == pid for c in listed.results)
    with pytest.raises(PlaneAPIError) as exc:
        LocalBoard(engine).list_comments(pid, "no-such-issue")
    assert exc.value.status == 404


def test_run_page_shows_board_comment_when_on(run_rig, monkeypatch):
    """SIMULATION E8/E12 — switch on + local board: the run page shows the pause-remedy
    comment HTML-escaped and the ledger records board_comments_shown count 1."""
    _env(monkeypatch, switch=True, local=True)
    pid, iid = _seed_board(run_rig["engine"], _COMMENT)
    run_id = run_rig["seed_run"](pid, iid)
    r = run_rig["client"].get(f"/runs/{run_id}")
    assert r.status_code == 200
    assert "<h2>Board comments</h2>" in r.text
    assert _ESCAPED in r.text
    assert "<b>now</b>" not in r.text
    shown = _board_events(run_rig["events"])
    assert [e["kind"] for e in shown] == ["board_comments_shown"]
    assert shown[0]["run_id"] == run_id
    assert shown[0]["detail"] == {"page": "run", "project_id": pid, "issue_id": iid, "count": 1}


def test_program_page_shows_board_comment_when_on(program_rig, monkeypatch):
    """SIMULATION E8/E12 — switch on + local board: the program page shows the node's
    comment HTML-escaped and the ledger records board_comments_shown count 1."""
    _env(monkeypatch, switch=True, local=True)
    pid, iid = _seed_board(program_rig["engine"], _COMMENT)
    program_rig["seed_program"](pid, iid)
    r = program_rig["client"].get(f"/ui/programs/{pid}")
    assert r.status_code == 200
    assert f"data-node-comments='{iid}'" in r.text
    assert _ESCAPED in r.text
    assert "<b>now</b>" not in r.text
    shown = _board_events(program_rig["events"])
    assert [e["kind"] for e in shown] == ["board_comments_shown"]
    assert shown[0]["run_id"] == pid
    assert shown[0]["detail"] == {"page": "program", "project_id": pid, "issue_id": iid,
                                  "count": 1}


def test_switch_off_run_page_byte_identical(run_rig):
    """SIMULATION E8/E12 — switch off with a comment seeded: the run page is byte-identical
    to the pre-change template render and no board_comments_* event is written."""
    pid, iid = _seed_board(run_rig["engine"], _COMMENT)
    run_id = run_rig["seed_run"](pid, iid)
    r = run_rig["client"].get(f"/runs/{run_id}")
    assert r.status_code == 200
    golden = Environment(autoescape=True).from_string(_PRE_CHANGE_DETAIL_TEMPLATE).render(
        css=_BASE_CSS,
        run_id=run_id,
        status=RunStatus.running.value,
        badge=_BADGE_CLASS[RunStatus.running],
        repo_url="https://github.com/a/r",
        need="ship it",
        pause_state="",
        pending_gate="",
        events=[],
        approve_url="",
    )
    assert r.text == golden
    assert _board_events(run_rig["events"]) == []


def test_switch_off_program_page_no_board_read(program_rig, monkeypatch):
    """SIMULATION E8/E12 — switch off with a comment seeded: the program page makes no board
    read and equals render_program_detail built from the same inputs without comments."""
    import loom.ui.board_comments as BC
    import loom.ui.programs_router as PR
    from loom.programs import program_evidence

    def _no_read(*_a, **_k):
        raise AssertionError("board read with the switch off")

    monkeypatch.setattr(BC, "read_board_comments", _no_read)
    engine = program_rig["engine"]
    pid, iid = _seed_board(engine, _COMMENT)
    program_rig["seed_program"](pid, iid)
    r = program_rig["client"].get(f"/ui/programs/{pid}")
    assert r.status_code == 200
    with DBSession(engine) as db:
        nodes = PR._display_nodes(PR.get_program_nodes(db, pid), PR.runs_by_node(db))
        program = next((p for p in PR.list_programs(db) if p.program_id == pid), None)
    key, reason = program_evidence.battery_ledger_key(engine, pid)
    battery = PR._current_rows(PR.read_battery_results(PR._battery_root(), key))
    proofs = PR.read_proof_artifacts(PR._proof_dir(), pid)
    expected = PR.render_program_detail(pid, nodes, battery, proofs, program,
                                        battery_key_reason=reason)
    assert r.text == expected
    assert "board-comments" not in r.text
    assert _board_events(program_rig["events"]) == []


def test_failed_read_renders_and_emits_typed_event(run_rig, monkeypatch):
    """SIMULATION E8/E12 — a run pointing at a missing board issue: the page still renders
    (200, no comments section) and the ledger records board_comments_read_failed."""
    _env(monkeypatch, switch=True, local=True)
    pid, _iid = _seed_board(run_rig["engine"], _COMMENT)
    run_id = run_rig["seed_run"](pid, "missing-issue")
    r = run_rig["client"].get(f"/runs/{run_id}")
    assert r.status_code == 200
    assert "Board comments" not in r.text
    failed = _board_events(run_rig["events"])
    assert [e["kind"] for e in failed] == ["board_comments_read_failed"]
    assert failed[0]["detail"]["reason"] == "board_read_error"
    assert failed[0]["detail"]["issue_id"] == "missing-issue"


def test_non_local_backend_skips_typed(run_rig, monkeypatch):
    """SIMULATION E8/E12 — switch on, BOARD_BACKEND=plane: no board read is made;
    the page renders and the ledger records board_comments_read_skipped."""
    _env(monkeypatch, switch=True, local=False)
    monkeypatch.setenv("BOARD_BACKEND", "plane")
    reset_config()
    pid, iid = _seed_board(run_rig["engine"], _COMMENT)
    run_id = run_rig["seed_run"](pid, iid)
    r = run_rig["client"].get(f"/runs/{run_id}")
    assert r.status_code == 200
    assert "Board comments" not in r.text
    skipped = _board_events(run_rig["events"])
    assert [e["kind"] for e in skipped] == ["board_comments_read_skipped"]
    assert skipped[0]["detail"]["reason"] == "board_backend_not_local"
    assert skipped[0]["detail"]["value"] == "plane"


def test_run_without_board_issue_skips_typed(run_rig, monkeypatch):
    """SIMULATION E8/E12 — switch on, the run carries no program_id: no board read is made
    and the ledger records board_comments_read_skipped reason no_board_issue."""
    _env(monkeypatch, switch=True, local=True)
    run_id = run_rig["seed_run"](None, None)
    r = run_rig["client"].get(f"/runs/{run_id}")
    assert r.status_code == 200
    assert "Board comments" not in r.text
    skipped = _board_events(run_rig["events"])
    assert [e["kind"] for e in skipped] == ["board_comments_read_skipped"]
    assert skipped[0]["detail"]["reason"] == "no_board_issue"


def test_unset_backend_reads_local_board(run_rig, monkeypatch):
    """SIMULATION E8/E12 (board-unset-means-local-everywhere): switch on and BOARD_BACKEND
    unset reads the local board, so the run page shows the comment."""
    _env(monkeypatch, switch=True, local=False)
    pid, iid = _seed_board(run_rig["engine"], _COMMENT)
    run_id = run_rig["seed_run"](pid, iid)
    r = run_rig["client"].get(f"/runs/{run_id}")
    assert r.status_code == 200
    assert _ESCAPED in r.text
    shown = _board_events(run_rig["events"])
    assert [e["kind"] for e in shown] == ["board_comments_shown"]


def _unset_switch_local(monkeypatch) -> None:
    monkeypatch.delenv(_SWITCH, raising=False)
    monkeypatch.setenv("BOARD_BACKEND", "local")
    reset_config()


def test_unset_switch_run_page_shows_board_comment(run_rig, monkeypatch):
    """SIMULATION E8/E12 — default-on: BOARD_COMMENTS_ON_PAGES unset + local board: the run
    page shows the issue's comment text HTML-escaped."""
    _unset_switch_local(monkeypatch)
    pid, iid = _seed_board(run_rig["engine"], _COMMENT)
    run_id = run_rig["seed_run"](pid, iid)
    r = run_rig["client"].get(f"/runs/{run_id}")
    assert r.status_code == 200
    assert _ESCAPED in r.text


def test_unset_switch_program_page_shows_board_comment(program_rig, monkeypatch):
    """SIMULATION E8/E12 — default-on: BOARD_COMMENTS_ON_PAGES unset + local board: the
    program page of the run's program shows the node issue's comment text HTML-escaped."""
    _unset_switch_local(monkeypatch)
    pid, iid = _seed_board(program_rig["engine"], _COMMENT)
    program_rig["seed_program"](pid, iid)
    r = program_rig["client"].get(f"/ui/programs/{pid}")
    assert r.status_code == 200
    assert _ESCAPED in r.text


@pytest.mark.parametrize("off", ["false", "0", "no", "off", " OFF "])
def test_explicit_off_both_pages_omit_comment(run_rig, program_rig, monkeypatch, off):
    """SIMULATION E8/E12 — an explicit off spelling keeps both pages free of the comment."""
    monkeypatch.setenv(_SWITCH, off)
    monkeypatch.setenv("BOARD_BACKEND", "local")
    reset_config()
    pid, iid = _seed_board(run_rig["engine"], _COMMENT)
    run_id = run_rig["seed_run"](pid, iid)
    r = run_rig["client"].get(f"/runs/{run_id}")
    assert r.status_code == 200
    assert _ESCAPED not in r.text
    ppid, piid = _seed_board(program_rig["engine"], _COMMENT)
    program_rig["seed_program"](ppid, piid)
    p = program_rig["client"].get(f"/ui/programs/{ppid}")
    assert p.status_code == 200
    assert _ESCAPED not in p.text
