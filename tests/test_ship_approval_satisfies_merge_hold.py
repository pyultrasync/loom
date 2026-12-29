"""ship-approval-satisfies-merge-hold — under MERGE_POLICY=enforce the owner's page approval
at the ship gate also answers the merge policy's operator hold, but only while the commit
about to be pushed is exactly the one the page showed. Everything else holds and asks again.

Hermetic: real git in tmp_path, LocalBoard, THE GitHub fake, a canned agent, injected
sleep/monotonic/now. The page and the approve route come from the production create_app."""
from __future__ import annotations

import html
import json
import re
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from loom.config import config, reset_config
from loom.core import graph
from loom.core.events import (
    MERGE_POLICY_HOLD_KIND,
    EventLedger,
    event_merge_policy_auto_approved,
    event_merge_policy_ship_approval_accepted,
)
from loom.core.graph import GraphDeps, build_graph
from loom.core.graph_main import main
from loom.core.reconciler import _checkpoint_refs
from loom.gate2.evidence import write_bundle
from loom.local_board import LocalBoard
from loom.plan.contracts import RunBrief
from loom.plane.schemas import IssueUpdate
from loom.server.app import create_app
from loom.server.approval import APPROVAL_PATH
from loom.server.sessions import SESSION_COOKIE
from loom.storage import Run, RunStatus, init_db, make_engine
from loom.workspace.git import run_git
from loom.workspace.isolation import Workspace
from tests.conftest import IDENT
from tests.fakes.github import FakeGitHub
from tests.fakes.oauth import FakeOAuthProvider
from tests.fakes.prepush_gate import FakeRunLint
from tests.test_graph_gates import FakeAgent, _fake_monotonic, _plan, _roadmap_json
from tests.test_shared_approval_step import _owner
from tests.test_webhooks import _FakeRunner

pytestmark = pytest.mark.unit

RUN_ID = "r1"
BRANCH = "loom/p1"
REPO_URL = "https://github.com/acme/demo"
_HIDDEN = re.compile(r'<input type="hidden" name="([^"]*)" value="([^"]*)">')
_FORM = re.compile(r'<form method="post" action="([^"]*)">(.*?)</form>', re.DOTALL)


class _EditingAgent(FakeAgent):
    """FakeAgent whose calls also leave the same one-line edit in a.py."""

    def __call__(self, workspace, prompt, *, model, **kwargs):
        result = super().__call__(workspace, prompt, model=model, **kwargs)
        if isinstance(workspace, Workspace):
            (workspace.path / "a.py").write_text("X = 2\n")
        return result


class _Rig:
    """One seeded run over a real repo, its graph deps, and the owner's logged-in client."""

    def __init__(self, tmp_path: Path) -> None:
        self.repo = tmp_path / "wt" / "p1"
        self.repo.mkdir(parents=True)
        self.git("init", "-q", "-b", BRANCH)
        (self.repo / "a.py").write_text("X = 1\n")
        self.git("add", "a.py")
        self.git(*IDENT, "commit", "-q", "-m", "seed")

        self.engine = make_engine(f"sqlite:///{tmp_path / 'loom.db'}")
        init_db(self.engine)
        self.board = LocalBoard(self.engine)
        self.github = FakeGitHub()
        self.pushed: list[str] = []
        self.red: set[str] = set()  # commits whose CI check fails
        self.ledger = EventLedger(tmp_path / "state" / "events.jsonl", now=lambda: 111.0)
        self.deps = GraphDeps(
            plane=self.board, engine=self.engine,
            run_agent=_EditingAgent([_roadmap_json(_plan("p1", ["a.py"]))]),
            push=self._push, run_gate2=self._gate2,
            github_transport=self.github.transport, ledger=self.ledger,
            provision=lambda **_kw: Workspace(path=self.repo, branch=BRANCH,
                                              mode="worktree", lease_id="L1"),
            run_lint=lambda *_a, **_k: (0, ""), import_smoke=lambda *_a, **_k: None,
            drift_lessons_path=tmp_path / "drift-lessons.jsonl",
            ship_token=lambda _user_id: "tok",
            sleep=lambda _seconds: None, monotonic=_fake_monotonic(), now=lambda: 1000.0)

        user_id, token = _owner(self.engine)
        with Session(self.engine) as session:
            session.add(Run(run_id=RUN_ID, user_id=user_id, need="build",
                            repo_url=REPO_URL, status=RunStatus.running))
            session.commit()
        # No approval_refs_for: the default resolver reads the issue from the checkpoint.
        self.client = TestClient(create_app(
            provider=FakeOAuthProvider(), engine=self.engine, secret_key="a" * 32,
            runner=_FakeRunner(), cookie_secure=False, plane=self.board, now=lambda: 1000.0))
        self.client.cookies.set(SESSION_COOKIE, token)

    # ── seams ─────────────────────────────────────────────────────────
    def git(self, *args: str) -> str:
        return run_git(["-C", str(self.repo), *args]).stdout.strip()

    def _push(self, lease, _url, _token, **_kw) -> None:
        sha = self.git("rev-parse", f"refs/heads/{lease['branch']}")
        self.pushed.append(sha)
        self.github.set_checks(sha, ("completed", "failure" if sha in self.red else "success"))

    @staticmethod
    def _gate2(workspace, contract):
        write_bundle(workspace, contract=contract, code=0, report="gate2: pass",
                     clock=lambda: "2026-01-01T00:00:00Z", tool_versions={})
        return 0, ""

    # ── steps ─────────────────────────────────────────────────────────
    def head(self) -> str:
        return self.git("rev-parse", "HEAD")

    def commit(self, text: str) -> str:
        (self.repo / "a.py").write_text(text)
        self.git(*IDENT, "commit", "-q", "-am", "later change")
        return self.head()

    def run_to_gate(self) -> str:
        """Start the run; it stops at the ship gate. Returns the waiting issue id."""
        assert main(["--run", RUN_ID], deps=self.deps) == 0
        row = self.row()
        assert row.status == RunStatus.awaiting_approval
        assert row.pending_gate["kind"] == "ship_gate"
        return row.pending_gate["issue_id"]

    def form(self) -> tuple[str, dict[str, str]]:
        """The run page's Approve form: (action, hidden fields)."""
        page = self.client.get(f"/runs/{RUN_ID}")
        assert page.status_code == 200
        (action, body), = [f for f in _FORM.findall(page.text) if ">Approve</button>" in f[1]]
        return action, {html.unescape(k): html.unescape(v) for k, v in _HIDDEN.findall(body)}

    def approve(self, action: str, fields: dict[str, str]) -> None:
        reply = self.client.post(action, data=fields)
        assert reply.status_code == 200
        assert reply.json()["status"] == "claimed"

    def resume(self) -> None:
        assert main(["--resume", RUN_ID], deps=self.deps) == 0

    # ── reads ─────────────────────────────────────────────────────────
    def row(self) -> Run:
        with Session(self.engine) as session:
            return session.get(Run, RUN_ID)

    def events(self, kind: str) -> list[dict]:
        return [e for e in self.ledger.read() if e["kind"] == kind]

    def assert_held(self) -> str:
        """Held by the merge policy: nothing pushed, no acceptance. Returns the reason."""
        row = self.row()
        assert row.status == RunStatus.resource_paused
        assert row.pending_gate["kind"] == MERGE_POLICY_HOLD_KIND
        assert self.pushed == []
        assert self.events(event_merge_policy_ship_approval_accepted) == []
        (entry,) = row.pause_state.values()
        assert entry["reason"].startswith("merge-policy hold: tier operator_gate")
        return entry["reason"]


@pytest.fixture
def rig(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "ckpt.sqlite"))
    monkeypatch.setenv("LOOM_HOME", str(tmp_path / "home"))
    for name in ("MERGE_POLICY", "SHIP_APPROVAL", "BOARD_BACKEND"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("loom.core.graph.provision_locked_env", lambda *_a, **_k: None)
    reset_config()
    yield _Rig(tmp_path)
    reset_config()


def test_owner_approval_of_shown_commit_ships_without_second_hold(rig):
    """(a) One page approval ships the shown commit; the acceptance is recorded once."""
    issue_id = rig.run_to_gate()
    shown = rig.head()
    action, fields = rig.form()
    assert action == APPROVAL_PATH.format(run_id=RUN_ID)
    assert fields == {issue_id: shown}

    rig.approve(action, fields)
    rig.resume()

    row = rig.row()
    assert row.status == RunStatus.done
    assert not row.pause_state
    assert rig.pushed == [shown]
    assert len(rig.github.merged) == 1
    (event,) = rig.events(event_merge_policy_ship_approval_accepted)
    assert event["run_id"] == RUN_ID
    assert event["plan_slug"] == "p1"
    assert event["detail"] == {"commit": shown, "tier": "operator_gate"}
    ((project_id, _issue),) = _checkpoint_refs(RUN_ID)
    comments = rig.board.list_comments(project_id, issue_id).results
    assert not any("merge-policy hold" in c.comment_html for c in comments)


def test_commit_after_approval_holds(rig):
    """(b) A commit made after the approval is not the one the owner saw."""
    rig.run_to_gate()
    rig.approve(*rig.form())
    rig.commit("X = 3\n")
    rig.resume()
    rig.assert_held()


def test_approval_without_shown_commit_holds(rig):
    """(c) An empty POST still approves the ship gate, but not the merge hold."""
    rig.run_to_gate()
    action, _fields = rig.form()
    rig.approve(action, {})
    rig.resume()
    rig.assert_held()


def test_direct_board_approval_holds(rig):
    """(d) Approved set on the board names no owner and no shown commit."""
    rig.run_to_gate()
    ((project_id, issue_id),) = _checkpoint_refs(RUN_ID)
    states = {s.name: s.id for s in rig.board.list_states(project_id).results}
    rig.board.update_issue(project_id, issue_id, IssueUpdate(state=states["Approved"]))
    rig.resume()
    rig.assert_held()


def test_auto_ship_approval_records_no_owner_acceptance(rig, monkeypatch):
    """(d) SHIP_APPROVAL=auto keeps its own standing approval and event."""
    monkeypatch.setenv("SHIP_APPROVAL", "auto")
    reset_config()
    assert main(["--run", RUN_ID], deps=rig.deps) == 0
    assert rig.row().status == RunStatus.done
    assert len(rig.events(event_merge_policy_auto_approved)) == 1
    assert rig.events(event_merge_policy_ship_approval_accepted) == []


def _set_policies(rig, monkeypatch, *, instance: str, project: str | None) -> None:
    """Set the instance approval setting and the seeded run's project policy."""
    monkeypatch.setenv("SHIP_APPROVAL", instance)
    reset_config()
    with Session(rig.engine) as session:
        run = session.get(Run, RUN_ID)
        run.brief = RunBrief(program="demo", approval_policy=project).model_dump()
        session.add(run)
        session.commit()


def test_plane_project_on_auto_instance_holds_commit_after_approval(rig, monkeypatch):
    """A plane project holds an unseen commit on an auto instance; re-approval ships it."""
    _set_policies(rig, monkeypatch, instance="auto", project="plane")
    rig.run_to_gate()
    rig.approve(*rig.form())
    later = rig.commit("X = 3\n")
    rig.resume()
    rig.assert_held()
    assert rig.github.merged == []
    assert rig.events(event_merge_policy_auto_approved) == []

    rig.approve(APPROVAL_PATH.format(run_id=RUN_ID), {})
    rig.resume()
    assert rig.row().status == RunStatus.done
    assert rig.pushed == [later]


def test_plane_project_on_auto_instance_ships_the_approved_commit(rig, monkeypatch):
    """A plane project on an auto instance ships the commit the owner approved."""
    _set_policies(rig, monkeypatch, instance="auto", project="plane")
    rig.run_to_gate()
    shown = rig.head()
    rig.approve(*rig.form())
    rig.resume()
    assert rig.row().status == RunStatus.done
    assert rig.pushed == [shown]
    assert len(rig.events(event_merge_policy_ship_approval_accepted)) == 1
    assert rig.events(event_merge_policy_auto_approved) == []


@pytest.mark.parametrize(("instance", "project"), [("auto", None), ("plane", "auto")])
def test_resolved_auto_policy_ships_without_asking(rig, monkeypatch, instance, project):
    """A resolved auto policy, from the instance or the project, ships without a wait."""
    _set_policies(rig, monkeypatch, instance=instance, project=project)
    assert main(["--run", RUN_ID], deps=rig.deps) == 0
    assert rig.row().status == RunStatus.done
    assert len(rig.github.merged) == 1
    assert len(rig.events(event_merge_policy_auto_approved)) == 1


def test_prepush_repair_commit_holds_at_the_push(rig, monkeypatch):
    """(e) The first check passes; a commit made by the prepush gate fails the second."""
    repaired: list[str] = []

    def _repairing_gate(*_a, **_k):
        repaired.append(rig.commit("X = 4\n"))
        return True, repaired[-1], "", []

    rig.run_to_gate()
    monkeypatch.setattr(graph, "_prepush_gate", _repairing_gate)
    rig.approve(*rig.form())
    rig.resume()
    assert len(repaired) == 1  # reached: the check before the prepush gate accepted
    rig.assert_held()


def test_unreadable_change_offers_approve_without_commit(rig):
    """(f) The page could not show the change, so its form carries no commit."""
    rig.run_to_gate()
    head = rig.head()
    (rig.repo / ".git" / "objects" / head[:2] / head[2:]).unlink()
    action, fields = rig.form()
    assert action == APPROVAL_PATH.format(run_id=RUN_ID)
    assert fields == {}


def test_missing_branch_ref_holds_and_says_so(rig):
    """(g) A commit that cannot be checked holds, and the reason says why."""
    rig.run_to_gate()
    rig.approve(*rig.form())
    rig.git("checkout", "-q", "--detach")
    rig.git("branch", "-q", "-D", BRANCH)
    rig.resume()
    assert "approved commit could not be checked" in rig.assert_held()


class _RepairingAgent(_EditingAgent):
    """_EditingAgent that leaves the fixed line from the prepush repair prompt onwards."""

    fixed = False

    def __call__(self, workspace, prompt, *, model, **kwargs):
        self.fixed = self.fixed or "own full gate" in prompt
        result = super().__call__(workspace, prompt, model=model, **kwargs)
        if self.fixed and isinstance(workspace, Workspace):
            (workspace.path / "a.py").write_text("X = 3\n")
        return result


def _declare_check(rig, monkeypatch, script) -> FakeRunLint:
    """Give the repo one declared pre-push command, answered by ``script``."""
    monkeypatch.setattr(graph, "_discover_full_gate_cmds", lambda *_a, **_k: [["pytest"]])
    check = FakeRunLint(script)
    rig.deps = replace(rig.deps, run_lint=check)
    return check


def test_unrepairable_check_fails_without_asking(rig, monkeypatch):
    """(h) A check that stays red fails the run; the owner is never asked."""
    check = _declare_check(rig, monkeypatch, lambda *_a: (1, "FAILED t.py::test_x"))
    assert main(["--run", RUN_ID], deps=rig.deps) == 1
    row = rig.row()
    assert row.status == RunStatus.failed
    assert not row.pending_gate
    assert len(check.calls) == 1 + graph._LINT_REPAIR_MAX
    # A run-level work_failure follows the plan's own, so read the first.
    assert "FAILED t.py::test_x" in rig.events("work_failure")[0]["detail"]["error"]
    ((project_id, issue_id),) = _checkpoint_refs(RUN_ID)
    names = {s.id: s.name for s in rig.board.list_states(project_id).results}
    assert names[rig.board.get_issue(project_id, issue_id).state] == "Blocked"
    assert rig.pushed == []


def test_repaired_commit_is_the_one_shown_reviewed_and_pushed(rig, monkeypatch):
    """(i) The repair lands before review and approval, so all three see one commit."""
    agent = _RepairingAgent([_roadmap_json(_plan("p1", ["a.py"]))])
    rig.deps = replace(rig.deps, run_agent=agent)
    check = _declare_check(
        rig, monkeypatch,
        lambda _cmd, cwd, _kw: (int((Path(cwd) / "a.py").read_text() != "X = 3\n"), "red"))
    issue_id = rig.run_to_gate()
    assert len(check.calls) == 2
    shown = rig.head()
    assert rig.git("show", f"{shown}:a.py") == "X = 3"
    assert "+X = 3" in agent.prompts[-1]  # the drift review
    action, fields = rig.form()
    assert fields == {issue_id: shown}

    rig.approve(action, fields)
    rig.resume()
    assert rig.row().status == RunStatus.done
    assert rig.pushed == [shown]


def test_check_runs_again_after_approval(rig, monkeypatch):
    """(j) The check runs once before the wait and once more before the push."""
    check = _declare_check(rig, monkeypatch, None)
    rig.run_to_gate()
    shown = rig.head()
    assert len(check.calls) == 1
    rig.approve(*rig.form())
    rig.resume()
    assert len(check.calls) == 2
    assert rig.pushed == [shown]


def test_red_check_after_approval_is_not_pushed(rig, monkeypatch):
    """(k) An approval does not carry a commit past a check that has turned red."""
    _declare_check(rig, monkeypatch, None)
    rig.run_to_gate()
    rig.approve(*rig.form())
    _declare_check(rig, monkeypatch, lambda *_a: (1, "red"))
    assert main(["--resume", RUN_ID], deps=rig.deps) == 1
    assert rig.row().status == RunStatus.failed
    assert rig.pushed == []


def test_replayed_check_records_the_commit_already_repaired(rig):
    """(l) A replay after a crash finds the repair committed and records that commit."""
    rig.run_to_gate()
    state = build_graph(rig.deps).get_state({"configurable": {"thread_id": RUN_ID}}).values
    repaired = rig.commit("X = 3\n")
    assert graph._wave_prepush(rig.deps, state)["commit_shas"] == {"p1": repaired}


_PREPUSH = "own full gate"
_CI_RED = "CI checks went red"
_RED_REVIEW = "independent red-review found HIGH"
_HIGH = json.dumps({"findings": [
    {"severity": "HIGH", "file": "a.py", "claim": "c", "scenario": "s"}]})


class _LaterCommitAgent(_EditingAgent):
    """_EditingAgent whose repair named by ``marker`` writes ``edits``; the red review
    answers from ``reviews`` first."""

    def __init__(self, marker: str = "", edits: dict[str, str] | None = None,
                 reviews: tuple[str, ...] = ()) -> None:
        super().__init__([_roadmap_json(_plan("p1", ["a.py"]))])
        self.marker, self.edits, self.reviews = marker, edits or {}, list(reviews)
        self.written: dict[str, str] = {}

    def __call__(self, workspace, prompt, *, model, **kwargs):
        if self.marker and self.marker in prompt:
            self.written = self.edits
        result = super().__call__(workspace, prompt, model=model, **kwargs)
        for name, text in self.written.items():
            (workspace.path / name).write_text(text)
        if self.reviews and model == config().reviewer_escalation_model:
            return result.model_copy(update={"text": self.reviews.pop(0)})
        return result


def _permit(rig, monkeypatch, permissive: str) -> None:
    """Settings under which the merge policy alone would not ask the owner again."""
    if permissive == "policy_off":
        monkeypatch.setenv("MERGE_POLICY", "off")
        brief = RunBrief(program="demo", frozen_files=["frozen.txt"])
    else:  # an eligible change under the project's own risk tier
        monkeypatch.setenv("MERGE_GATE_DETERMINISTIC", "true")
        monkeypatch.setenv("SHIP_EVIDENCE_POPULATE", "false")
        brief = RunBrief(program="demo", frozen_files=["frozen.txt"], risk_tier="high")

        def _eligible_gate2(workspace, contract):
            result = rig._gate2(workspace, contract)
            path = Path(workspace) / "evidence.json"
            path.write_text(json.dumps({
                **json.loads(path.read_text()), "review": {"findings": []},
                "gate2": {"passed": True, "checks": [{"id": "boundary", "status": "passed"}]},
                "battery": {"regressed": False},
                "diff": {"delta_lines": 2, "docs_test_only": False}}))
            return result

        rig.deps = replace(rig.deps, run_gate2=_eligible_gate2)
    reset_config()
    with Session(rig.engine) as session:
        run = session.get(Run, RUN_ID)
        run.brief = brief.model_dump()
        session.add(run)
        session.commit()


def _red_review_repair(rig, _monkeypatch) -> None:
    rig.deps = replace(rig.deps, run_agent=_LaterCommitAgent(
        _RED_REVIEW, {"a.py": "X = 5\n"}, reviews=(_HIGH,)))


def _prepush_repair(rig, monkeypatch) -> None:
    """The declared check is green before the approval and red once after it."""
    rig.deps = replace(rig.deps, run_agent=_LaterCommitAgent(_PREPUSH, {"a.py": "X = 5\n"}))
    codes = [0, 1]
    _declare_check(rig, monkeypatch, lambda *_a: (codes.pop(0) if codes else 0, "red"))


def _frozen_restore(rig, _monkeypatch) -> None:
    """The red-review repair edits a frozen file; the push guard restores it."""
    (rig.repo / "frozen.txt").write_text("base\n")
    rig.git("add", "frozen.txt")
    rig.git(*IDENT, "commit", "-q", "-m", "frozen")
    rig.deps = replace(rig.deps, run_agent=_LaterCommitAgent(
        _RED_REVIEW, {"frozen.txt": "edited\n"}, reviews=(_HIGH,)))


@pytest.mark.parametrize("permissive", ["policy_off", "eligible_tier"])
@pytest.mark.parametrize(("later_commit", "subject"), [
    (_red_review_repair, "Repair p1 after red-review"),
    (_prepush_repair, "Prepush gate repair p1"),
    (_frozen_restore, "Restore frozen files p1"),
])
def test_new_commit_after_approval_waits_for_the_owner(
        rig, monkeypatch, later_commit, subject, permissive):
    """(m) A commit loom makes after the approval is shown, approved and only then pushed,
    also where the merge policy would let it through."""
    _permit(rig, monkeypatch, permissive)
    later_commit(rig, monkeypatch)
    issue_id = rig.run_to_gate()
    shown = rig.head()
    action, fields = rig.form()
    assert fields == {issue_id: shown}
    rig.approve(action, fields)
    rig.resume()

    new = rig.head()
    assert new != shown
    assert rig.git("log", "-1", "--format=%s").startswith(subject)
    row = rig.row()
    assert row.status == RunStatus.resource_paused
    assert row.pending_gate == {"kind": MERGE_POLICY_HOLD_KIND}
    (entry,) = row.pause_state.values()
    assert f"approved {shown}, now {new}" in entry["reason"]
    assert rig.pushed == []
    assert rig.github.merged == []

    action, fields = rig.form()
    assert fields == {issue_id: new}
    rig.approve(action, fields)
    rig.resume()
    assert rig.row().status == RunStatus.done
    assert rig.pushed == [new]
    assert len(rig.github.merged) == 1


@pytest.mark.parametrize("record_commit", [True, False])
def test_only_an_approval_that_recorded_a_commit_is_compared(rig, monkeypatch, record_commit):
    """(n) With MERGE_POLICY=off an approval without a commit ships what is there."""
    _permit(rig, monkeypatch, "policy_off")
    rig.run_to_gate()
    action, fields = rig.form()
    rig.approve(action, fields if record_commit else {})
    later = rig.commit("X = 3\n")
    rig.resume()
    assert rig.pushed == ([] if record_commit else [later])


def test_commit_after_the_second_approval_holds_again(rig, monkeypatch):
    """(o) The second approval names a commit too, so a later one is held again."""
    _permit(rig, monkeypatch, "policy_off")
    rig.run_to_gate()
    rig.approve(*rig.form())
    for text in ("X = 3\n", "X = 4\n"):
        rig.commit(text)
        rig.resume()
        assert rig.row().pending_gate == {"kind": MERGE_POLICY_HOLD_KIND}
        assert rig.pushed == []
        rig.approve(*rig.form())
    rig.resume()
    assert rig.pushed == [rig.head()]


def test_second_approval_survives_a_later_pause(rig, monkeypatch):
    """(p) A pause at the push does not ask again for the commit already approved."""
    _permit(rig, monkeypatch, "policy_off")
    rig.run_to_gate()
    rig.approve(*rig.form())
    later = rig.commit("X = 3\n")
    rig.resume()
    rig.approve(*rig.form())
    working = rig.deps

    def _limit(_user_id):
        raise graph.ResourceUnavailableError("token", "later", resume_after_ts=1.0)

    rig.deps = replace(working, ship_token=_limit)
    rig.resume()
    assert rig.row().status == RunStatus.resource_paused
    with Session(rig.engine) as session:  # any later pause may replace the gate
        run = session.get(Run, RUN_ID)
        run.pending_gate = {"resume_after": 1.0}
        session.add(run)
        session.commit()
    rig.deps = working
    rig.resume()
    assert rig.row().status == RunStatus.done
    assert rig.pushed == [later]


def _to_ci_repair_hold(rig, monkeypatch) -> tuple[str, str, str]:
    """Approve and push a commit whose CI is red, so that loom commits a repair.
    Returns (issue id, approved commit, repair commit)."""
    _permit(rig, monkeypatch, "policy_off")
    rig.deps = replace(rig.deps, run_agent=_LaterCommitAgent(_CI_RED, {"a.py": "X = 5\n"}))
    issue_id = rig.run_to_gate()
    shown = rig.head()
    rig.red.add(shown)
    rig.approve(*rig.form())
    rig.resume()
    return issue_id, shown, rig.head()


def _assert_waits_for(rig, issue_id: str, commit: str, *, pushed: list[str]) -> None:
    """The run waits for the owner to approve ``commit``; only ``pushed`` left the machine."""
    row = rig.row()
    assert row.status == RunStatus.resource_paused
    assert row.pending_gate == {"kind": MERGE_POLICY_HOLD_KIND}
    assert rig.form()[1] == {issue_id: commit}
    assert rig.pushed == pushed
    assert rig.github.merged == []


def test_ci_repair_commit_waits_then_ships_on_the_same_pull_request(rig, monkeypatch):
    """(q) A CI repair commit is pushed only once approved, onto the open pull request."""
    issue_id, shown, repaired = _to_ci_repair_hold(rig, monkeypatch)
    assert repaired != shown
    assert rig.git("log", "-1", "--format=%s").startswith("Ship red-check repair p1")
    _assert_waits_for(rig, issue_id, repaired, pushed=[shown])
    (entry,) = rig.row().pause_state.values()
    assert f"approved {shown}, now {repaired}" in entry["reason"]

    rig.resume()  # without an approval
    _assert_waits_for(rig, issue_id, repaired, pushed=[shown])

    rig.approve(*rig.form())
    rig.resume()
    assert rig.row().status == RunStatus.done
    assert rig.pushed == [shown, repaired]
    assert len(rig.github.create_attempts) == 1
    assert rig.github.merged == [101]


def test_second_ci_repair_is_held_again(rig, monkeypatch):
    """(r) An approved repair whose CI is red too leads to another commit and another wait."""
    issue_id, shown, repaired = _to_ci_repair_hold(rig, monkeypatch)
    rig.red.add(repaired)
    rig.deps.run_agent.edits = {"a.py": "X = 6\n"}
    rig.approve(*rig.form())
    rig.resume()
    second = rig.head()
    assert second not in (shown, repaired)
    _assert_waits_for(rig, issue_id, second, pushed=[shown, repaired])


def test_ci_repair_ships_without_asking_when_no_commit_was_recorded(rig, monkeypatch):
    """(s) An approval that recorded no commit lets the CI repair ship without a wait."""
    _permit(rig, monkeypatch, "policy_off")
    rig.deps = replace(rig.deps, run_agent=_LaterCommitAgent(_CI_RED, {"a.py": "X = 5\n"}))
    rig.run_to_gate()
    shown = rig.head()
    rig.red.add(shown)
    rig.approve(rig.form()[0], {})
    rig.resume()
    assert rig.row().status == RunStatus.done
    assert rig.head() != shown
    assert rig.pushed == [shown, rig.head()]
    assert rig.github.merged == [101]


def test_environment_retry_does_not_push_an_unapproved_repair(rig, monkeypatch):
    """(t) The retry after an environment failure does not push the repair commit either."""
    real_gate = graph._prepush_gate

    def _gate(*args, **kwargs):
        if rig.pushed:  # the check of the CI repair
            raise graph.EnvironmentFailureError("tool missing")
        return real_gate(*args, **kwargs)

    monkeypatch.setattr(graph, "_prepush_gate", _gate)
    issue_id, shown, repaired = _to_ci_repair_hold(rig, monkeypatch)
    assert repaired != shown
    _assert_waits_for(rig, issue_id, repaired, pushed=[shown])
