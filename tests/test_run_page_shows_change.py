"""approve-page-shows-change — the run page (/runs/{run_id}) shows what is being approved
beside its Approve button: the plan, its drift report, the files changed and the diff from
the recorded base to the workspace as it is at request time (SIMULATION E5).

Hermetic — tmp git repos, tmp SQLite, a bare FastAPI with only register_ui mounted."""
from __future__ import annotations

import html
import json
import re
import sqlite3
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from langgraph.checkpoint.base import empty_checkpoint
from langgraph.checkpoint.sqlite import SqliteSaver
from markupsafe import escape
from sqlmodel import Session as DBSession

from loom.config import reset_config
from loom.core import mechcheck
from loom.core.events import event_approval_change_unreadable
from loom.local_board import LocalBoard
from loom.plane.schemas import IssueCreate, ProjectCreate
from loom.server.approval import APPROVAL_PATH
from loom.server.sessions import SESSION_COOKIE
from loom.server.ui import register_ui
from loom.storage import Run, RunStatus, init_db, make_engine
from loom.ui import gate_panel
from loom.workspace.git import run_git
from tests.conftest import IDENT
from tests.test_run_page_approve_button import _WAITING, _approve_actions, _seed_run, _user

pytestmark = pytest.mark.unit

_UNREAD = "The change could not be read"


class _Rig:
    """One owner's logged-in client plus helpers to seed runs, workspaces and checkpoints."""

    def __init__(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        self.checkpoints = tmp_path / "state" / "checkpoints.sqlite"
        self.checkpoints.parent.mkdir(parents=True)
        self.events_path = tmp_path / "events.jsonl"
        self.engine = make_engine(f"sqlite:///{tmp_path}/ui.db")
        init_db(self.engine)
        self.owner_id, token = _user(self.engine, "owner")
        app = FastAPI()
        register_ui(app, engine=self.engine, events_path=self.events_path)
        self.client = TestClient(app)
        self.client.cookies.set(SESSION_COOKIE, token)

    def run(self, case: str = "ship_gate") -> str:
        return _seed_run(self.engine, self.owner_id, *_WAITING[case])

    def set_need(self, run_id: str, need: str) -> None:
        with DBSession(self.engine) as session:
            run = session.get(Run, run_id)
            run.need = need
            session.add(run)
            session.commit()

    def workspace(self, name: str = "ws") -> tuple[Path, str]:
        """A git repo with one committed file, app.txt; returns (path, base sha)."""
        repo = self.tmp_path / name
        run_git(["init", "-b", "main", str(repo)])
        (repo / "app.txt").write_text("original line\n")
        commit(repo, "app.txt")
        return repo, head(repo)

    def checkpoint(self, run_id: str, *plans: dict) -> None:
        """Record the plans' channel values under the run's thread, as the graph does."""
        def by_slug(key: str) -> dict:
            return {p["slug"]: p[key] for p in plans}

        cp = empty_checkpoint()
        cp["channel_values"] = {
            "plan_contracts": by_slug("contract"), "drift_reports": by_slug("drift"),
            "base_shas": by_slug("base"), "commit_shas": by_slug("base"),
            "plane_refs": by_slug("ref"), "worktree_paths": by_slug("worktree"),
        }
        conn = sqlite3.connect(str(self.checkpoints), check_same_thread=False)
        try:
            SqliteSaver(conn).put(
                {"configurable": {"thread_id": run_id, "checkpoint_ns": ""}}, cp, {}, {})
        finally:
            conn.close()

    def page(self, run_id: str) -> str:
        r = self.client.get(f"/runs/{run_id}")
        assert r.status_code == 200
        return r.text

    def unreadable_events(self) -> list[dict]:
        if not self.events_path.exists():
            return []
        records = [json.loads(line) for line in self.events_path.read_text().splitlines()]
        return [r for r in records if r["kind"] == event_approval_change_unreadable]


def commit(repo: Path, name: str) -> None:
    run_git(["-C", str(repo), "add", "--", name])
    run_git(["-C", str(repo), *IDENT, "commit", "-m", f"change {name}"])


def head(repo: Path) -> str:
    return run_git(["-C", str(repo), "rev-parse", "HEAD"]).stdout.strip()


def plan(repo: Path, base: str, *, slug: str = "plan-one", issue_id: str = "iss-1") -> dict:
    return {"slug": slug, "base": base, "drift": f"drift text of {slug}",
            "contract": {"objective": f"objective of {slug}",
                         "allowed_files": [f"docs/{slug}.md"]},
            "ref": {"issue_id": issue_id}, "worktree": {"path": str(repo)}}


def listed_files(page: str) -> list[str]:
    block = re.search(r'<ul class="gate-panel__files">(.*?)</ul>', page, re.DOTALL)
    return re.findall(r"<li>(.*?)</li>", block.group(1)) if block else []


def shown_diff(page: str) -> str:
    block = re.search(r'<pre class="gate-panel__diff">(.*?)</pre>', page, re.DOTALL)
    assert block, "the page shows no diff"
    return html.unescape(block.group(1))


@pytest.fixture
def rig(monkeypatch, tmp_path):
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "checkpoints.sqlite"))
    monkeypatch.setenv("BOARD_COMMENTS_ON_PAGES", "false")
    reset_config()
    yield _Rig(tmp_path)
    reset_config()


@pytest.mark.parametrize("case", sorted(_WAITING))
def test_waiting_run_shows_plan_and_change(rig, case):
    """SIMULATION E5 — at both approvals the page shows the plan, its drift report and
    the committed and uncommitted change beside exactly one Approve form."""
    repo, base = rig.workspace()
    (repo / "app.txt").write_text("original line\ncommitted text\n")
    commit(repo, "app.txt")
    (repo / "app.txt").write_text("original line\ncommitted text\nuncommitted text\n")
    run_id = rig.run(case)
    rig.checkpoint(run_id, plan(repo, base))

    page = rig.page(run_id)

    assert _approve_actions(page) == [APPROVAL_PATH.format(run_id=run_id)]
    assert listed_files(page) == ["app.txt"]
    assert "+committed text\n+uncommitted text\n" in shown_diff(page)
    assert "objective of plan-one" in page
    assert "docs/plan-one.md" in page
    assert "drift text of plan-one" in page
    assert _UNREAD not in page
    assert rig.unreadable_events() == []


def test_plan_of_another_issue_is_not_shown(rig):
    """SIMULATION E5 — only the plans whose issue is being approved are shown."""
    repo, base = rig.workspace()
    (repo / "app.txt").write_text("text of the approved plan\n")
    other, other_base = rig.workspace("other")
    (other / "app.txt").write_text("text of the other plan\n")
    run_id = rig.run()
    rig.checkpoint(run_id, plan(repo, base),
                   plan(other, other_base, slug="plan-two", issue_id="iss-2"))

    page = rig.page(run_id)

    assert "text of the approved plan" in page
    assert "plan-two" not in page
    assert "text of the other plan" not in page


def test_running_run_shows_no_change(rig):
    """SIMULATION E5 — a run that waits on no approval has no Approve form and no evidence."""
    repo, base = rig.workspace()
    (repo / "app.txt").write_text("text in progress\n")
    run_id = _seed_run(rig.engine, rig.owner_id, RunStatus.running)
    rig.checkpoint(run_id, plan(repo, base))

    page = rig.page(run_id)

    assert _approve_actions(page) == []
    assert "gate-panel" not in page
    assert "text in progress" not in page


def test_each_load_reads_the_workspace_again(rig):
    """SIMULATION E5 — an edit made after the first load is on the next load."""
    repo, base = rig.workspace()
    (repo / "app.txt").write_text("first edit\n")
    run_id = rig.run()
    rig.checkpoint(run_id, plan(repo, base))
    first = shown_diff(rig.page(run_id))
    assert "+first edit" in first
    assert "later edit" not in first

    (repo / "app.txt").write_text("first edit\nlater edit\n")

    assert "+later edit" in shown_diff(rig.page(run_id))


def test_untracked_file_is_shown_and_index_untouched(rig):
    """SIMULATION E5 — a new untracked file is listed and in the diff, and reading it
    leaves the live run's own git index byte-identical."""
    repo, base = rig.workspace()
    (repo / "new.txt").write_text("text of the new file\n")
    run_id = rig.run()
    rig.checkpoint(run_id, plan(repo, base))
    index = repo / ".git" / "index"
    before = index.read_bytes()

    page = rig.page(run_id)

    assert listed_files(page) == ["new.txt"]
    assert "+text of the new file" in shown_diff(page)
    assert index.read_bytes() == before


def test_changed_content_is_escaped(rig):
    """SIMULATION E5 — markup inside a changed file reaches the page only escaped."""
    repo, base = rig.workspace()
    (repo / "app.txt").write_text("<script>alert(1)</script>\n")
    run_id = rig.run()
    rig.checkpoint(run_id, plan(repo, base))

    page = rig.page(run_id)

    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    assert "<script>alert(1)</script>" not in page


@pytest.mark.parametrize("broken", ["missing_workspace", "unknown_base"])
def test_unreadable_change_is_stated(rig, broken):
    """SIMULATION E5 — a change that cannot be read is stated on the page and recorded as
    one event; Approve is still offered and no diff is shown."""
    repo, base = rig.workspace()
    (repo / "app.txt").write_text("changed\n")
    if broken == "missing_workspace":
        repo = rig.tmp_path / "gone"
    else:
        base = "1" * 40
    run_id = rig.run()
    rig.checkpoint(run_id, plan(repo, base))

    page = rig.page(run_id)

    assert _approve_actions(page) == [APPROVAL_PATH.format(run_id=run_id)]
    assert _UNREAD in page
    assert "gate-panel__diff" not in page
    [event] = rig.unreadable_events()
    assert (event["run_id"], event["plan_slug"]) == (run_id, "plan-one")
    assert event["detail"]["reason"]


def test_no_checkpoint_is_stated(rig):
    """SIMULATION E5 — with nothing recorded for the run the page says so."""
    run_id = rig.run()

    page = rig.page(run_id)

    assert f"{_UNREAD}: no recorded plan matches this approval" in page
    [event] = rig.unreadable_events()
    assert (event["run_id"], event["plan_slug"]) == (run_id, None)


def test_undecodable_change_keeps_the_file_list(rig):
    """SIMULATION E5 — a changed file that is not UTF-8 (and has no NUL, so git treats it
    as text) is still listed, and the page says the change could not be read."""
    repo, base = rig.workspace()
    (repo / "app.txt").write_bytes(b"caf\xe9\n")
    run_id = rig.run()
    rig.checkpoint(run_id, plan(repo, base))

    page = rig.page(run_id)

    assert listed_files(page) == ["app.txt"]
    assert _UNREAD in page
    assert "gate-panel__diff" not in page


def test_cut_diff_says_so_and_lists_every_file(rig, monkeypatch):
    """SIMULATION E5 — a diff over the limit is cut, the page names both lengths, and
    every changed file is still listed."""
    repo, base = rig.workspace()
    (repo / "app.txt").write_text("changed\n")
    (repo / "new.txt").write_text("new\n")
    run_id = rig.run()
    rig.checkpoint(run_id, plan(repo, base))
    whole_page = rig.page(run_id)
    whole = shown_diff(whole_page)
    assert "Diff cut" not in whole_page

    monkeypatch.setattr(gate_panel, "_DIFF_MAX_CHARS", 20)
    page = rig.page(run_id)

    assert f"Diff cut: showing the first 20 of {len(whole)} characters." in page
    assert shown_diff(page) == whole[:20]
    assert listed_files(page) == ["app.txt", "new.txt"]


def test_waiting_page_reads_as_plain_text(rig):
    """SIMULATION E5 — the need, the review verdict and the mechanical check read as
    plain text, with no markup or JSON key names."""
    repo, base = rig.workspace()
    run_id = rig.run()
    rig.set_need(run_id, "Title\n\n<div><p>First words</p>"
                         "<p>acceptance: a &lt; b for <name></p></div>")
    verdict = {"severity": "minor", "violations": ["first violation", "second violation"],
               "suspicion": False, "missing_input": "the claims section was empty"}
    check = mechcheck.render(mechcheck.MechReport(out_of_scope=["docs/extra.md"]))
    rig.checkpoint(run_id, {**plan(repo, base), "drift": json.dumps(verdict) + check})

    page = rig.page(run_id)

    for shown in ("Review result: minor — first violation; second violation",
                  "Reviewer note: the claims section was empty", "First words",
                  "a &lt; b for &lt;name&gt;", "mechanical check:",
                  "OUT_OF_SCOPE (warn): docs/extra.md"):
        assert shown in page
    for hidden in ("&lt;p&gt;", "&lt;/p&gt;", "&lt;div&gt;", "&lt;b&gt;",
                   "missing_input", "violations"):
        assert hidden not in page


_CLEAN = json.dumps({"severity": "clean", "violations": [], "suspicion": False})


@pytest.mark.parametrize("drift", [_CLEAN, f"```json\n{_CLEAN}\n```"], ids=["bare", "fenced"])
def test_clean_verdict_shows_only_its_severity(rig, drift):
    """SIMULATION E5 — a clean verdict, bare or in a code fence, shows only its severity."""
    repo, base = rig.workspace()
    run_id = rig.run()
    rig.checkpoint(run_id, {**plan(repo, base), "drift": drift})

    page = rig.page(run_id)

    assert ">Review result: clean</p>" in page
    assert "Reviewer note" not in page


@pytest.mark.parametrize("text", [
    "review unavailable: <error>",
    '{"severity": "odd"}',
    'Here it is: {"severity": "clean", "violations": []}',
])
def test_other_review_text_is_shown_as_stored(rig, text):
    """SIMULATION E5 — review text that is not exactly one valid verdict is shown as stored."""
    repo, base = rig.workspace()
    run_id = rig.run()
    rig.checkpoint(run_id, {**plan(repo, base), "drift": text})

    page = rig.page(run_id)

    assert f'\n    <pre class="gate-panel__drift">{escape(text)}</pre>\n' in page
    assert "Review result" not in page


def test_script_in_need_or_check_is_never_live(rig):
    """SIMULATION E5 — script markup in the need or the mechanical check, raw or already
    escaped, reaches the page only escaped."""
    repo, base = rig.workspace()
    run_id = rig.run()
    rig.set_need(run_id, "<p>x</p><script>alert(1)</script>"
                         "&lt;script&gt;alert(2)&lt;/script&gt;")
    check = mechcheck.render(
        mechcheck.MechReport(forbidden_hits=["<script>alert(3)</script>"]))
    rig.checkpoint(run_id, {**plan(repo, base), "drift": "text" + check})

    page = rig.page(run_id)

    assert "<script" not in page
    for n in (1, 2, 3):
        assert f"&lt;script&gt;alert({n})&lt;/script&gt;" in page


_TECHNICAL = "<details><summary>Technical details</summary>"


@pytest.mark.parametrize("comments", [False, True])
def test_raw_blocks_sit_in_one_closed_section(rig, monkeypatch, comments):
    """SIMULATION E5 — pause state, pending gate and log tail are each on the page once,
    escaped, in one closed section after the approval panel, the need and the comments."""
    repo, base = rig.workspace()
    gate = _WAITING["ship_gate"][1]
    pause = {"iss-1": {"reason": "<b>limit</b> & wait"}}
    run_id = _seed_run(rig.engine, rig.owner_id, RunStatus.awaiting_approval, gate, pause)
    rig.checkpoint(run_id, plan(repo, base))
    rig.events_path.write_text(json.dumps({"run_id": run_id, "kind": "<i>seeded</i>"}) + "\n")
    before = ["</section>", "<pre>ship the button</pre>"]
    if comments:
        monkeypatch.setenv("BOARD_COMMENTS_ON_PAGES", "true")
        monkeypatch.setenv("BOARD_BACKEND", "local")
        reset_config()
        board = LocalBoard(rig.engine)
        project = board.create_project(ProjectCreate(name="Board", identifier="BRD"))
        issue = board.create_issue(project.id, IssueCreate(name="node"))
        board.create_comment(project.id, issue.id, "a board comment")
        with DBSession(rig.engine) as session:
            run = session.get(Run, run_id)
            run.program_id, run.plane_issue_id = project.id, issue.id
            session.add(run)
            session.commit()
        before.append("<li>a board comment</li>")

    page = rig.page(run_id)

    assert page.count(_TECHNICAL) == 1
    start = page.index(_TECHNICAL)
    section = page[start:page.index("</details>", start)]
    for title, raw in (("Pause state", json.dumps(pause, indent=2)),
                       ("Pending gate", json.dumps(gate, indent=2)),
                       ("Log tail", rig.events_path.read_text())):
        block = f"<h2>{title}</h2>\n<pre>{escape(raw)}</pre>"
        assert page.count(f"<h2>{title}</h2>") == page.count(str(escape(raw))) == 1
        assert block in section
    for text in before:
        assert page.count(text) == 1
        assert page.index(text) < start


@pytest.mark.parametrize("present", [None, "Pause state", "Pending gate", "Log tail"])
def test_technical_details_holds_only_what_the_run_has(rig, present):
    """SIMULATION E5 — a run with none of the raw blocks has no section; a run with one of
    them has only that one."""
    run_id = _seed_run(rig.engine, rig.owner_id, RunStatus.running,
                       {"kind": "k"} if present == "Pending gate" else None,
                       {"reason": "r"} if present == "Pause state" else None)
    if present == "Log tail":
        rig.events_path.write_text(json.dumps({"run_id": run_id, "kind": "seeded"}) + "\n")

    page = rig.page(run_id)

    assert page.count(_TECHNICAL) == (present is not None)
    assert re.findall(r"<h2>(.*?)</h2>", page) == ([present] if present else [])
    assert ("No events recorded for this run." in page) == (present != "Log tail")
