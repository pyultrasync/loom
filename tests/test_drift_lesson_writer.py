"""drift-lesson-writer: _wave_review appends
ONE DriftLesson per plan whose FINAL drift verdict is above clean (the escalated
verdict wins over the first pass), capped at DRIFT_LESSON_MAX_CHARS, in the same
format and ledger run_planning reads. Clean, unreadable, unavailable and
violation-less verdicts write nothing and emit drift_lesson_skipped with the reason;
an unwritable ledger emits drift_lesson_write_failed and never raises.

Hermetic: a run_agent seam scripted BY MODEL, a real tmp sqlite engine, a real
EventLedger, a recording Plane double, _pl_transition monkeypatched to a no-op
(minimal copy of the tests/test_tiered_review.py harness).
SIMULATION: B27 (tiered review; §3 wave_review) + B48 observability lens.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlmodel import Session

import loom.core.graph as G
import loom.plan.drift_lessons as DL
from loom.config import reset_config
from loom.core import events
from loom.core.events import EventLedger
from loom.core.graph import GraphDeps, _wave_review
from loom.core.transports import AgentResult, TokenUsage
from loom.plan.contracts import IssueSpec, PlanReviewVerdict, ProgramBrief, ProgramPlan
from loom.plan.pipeline import run_planning
from loom.storage import Run, RunStatus, init_db, make_engine

pytestmark = pytest.mark.unit

SLUG = "p1"
_DRIFT_KINDS = (events.event_drift_lesson_recorded, events.event_drift_lesson_skipped,
                events.event_drift_lesson_write_failed)


def _result(text: str, is_error: bool = False) -> AgentResult:
    return AgentResult(text=text, usage=TokenUsage(input_tokens=1, output_tokens=1),
                       is_error=is_error)


def _verdict(severity: str, violations=(), *, missing=None) -> AgentResult:
    body = {"severity": severity, "violations": list(violations), "suspicion": False}
    if missing is not None:
        body["missing_input"] = missing
    return _result(json.dumps(body))


class ScriptAgent:
    """run_agent seam scripted BY MODEL: each model maps to a queue of results
    (popped per call); an unscripted model returns a clean verdict."""

    def __init__(self, scripts) -> None:
        self.scripts = {m: list(v) for m, v in scripts.items()}

    def __call__(self, workspace, prompt, *, model, **kwargs) -> AgentResult:
        q = self.scripts.get(model)
        if q:
            return q.pop(0)
        return _verdict("clean")


class RecordingPlane:
    def __init__(self) -> None:
        self.comments: list[tuple[str, str]] = []

    def create_comment(self, project_id, issue_id, comment_html):
        self.comments.append((issue_id, comment_html))
        return SimpleNamespace(id="c1")


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("REVIEWER_MODEL", "rev-cheap")
    monkeypatch.setenv("REVIEWER_ESCALATION_MODEL", "rev-strong")
    reset_config()
    monkeypatch.setattr(G, "_pl_transition", lambda *a, **k: None)
    yield monkeypatch
    reset_config()


def _run(base, agent, *, lessons_path) -> list[dict]:
    root = Path(base)
    root.mkdir(parents=True, exist_ok=True)
    engine = make_engine(f"sqlite:///{root / 'loom.db'}")
    init_db(engine)
    with Session(engine) as session:
        session.add(Run(run_id="r1", user_id="u1", need="n",
                        repo_url="https://x/y", status=RunStatus.running))
        session.commit()
    ledger = EventLedger(root / "events.jsonl", now=lambda: 111.0)
    deps = GraphDeps(plane=RecordingPlane(), engine=engine, run_agent=agent, ledger=ledger,
                     drift_lessons_path=lessons_path,
                     sleep=lambda s: None, monotonic=lambda: 0.0, now=lambda: 5.0)
    wt = root / "wt" / SLUG
    wt.mkdir(parents=True)
    state = {
        "user_id": "u1", "run_id": "r1", "waves": [[SLUG]], "wave_index": 0,
        "failed_plans": [],
        "plane_refs": {SLUG: {"project_id": "P", "issue_id": "I"}},
        "worktree_paths": {SLUG: {"path": str(wt), "branch": f"loom/{SLUG}",
                                  "mode": "worktree", "lease_id": "L1"}},
        "log": [],
    }
    _wave_review(deps, state)
    return [e for e in ledger.read() if e["kind"] in _DRIFT_KINDS]


def test_flagged_final_verdict_writes_one_capped_lesson_round_trip(tmp_path, env):
    """B27/B48: the escalated (FINAL) verdict's violations become ONE capped lesson,
    attributed to the run and plan, readable and renderable by the planning reader."""
    lessons = tmp_path / "drift_lessons.jsonl"
    agent = ScriptAgent({
        "rev-cheap": [_verdict("minor", ["first-pass only"])],
        "rev-strong": [_verdict("major", ["edited forbidden file", "x" * 2000])],
    })
    evs = _run(tmp_path / "run", agent, lessons_path=lessons)
    rows = DL.read_drift_lessons_tolerant(lessons)
    assert len(rows) == 1
    assert (rows[0].run_id, rows[0].slug) == ("r1", "p1")
    assert rows[0].lesson.startswith("edited forbidden file")
    assert "first-pass only" not in rows[0].lesson
    assert len(rows[0].lesson) <= DL.DRIFT_LESSON_MAX_CHARS
    assert "[p1] edited forbidden file" in DL.render_drift_lessons(rows)
    assert [e["kind"] for e in evs] == [events.event_drift_lesson_recorded]
    assert (evs[0]["run_id"], evs[0]["plan_slug"]) == ("r1", "p1")


def test_clean_final_verdict_writes_nothing(tmp_path, env):
    """B27/B48: a clean final verdict writes nothing and names verdict_clean."""
    lessons = tmp_path / "drift_lessons.jsonl"
    evs = _run(tmp_path / "run", ScriptAgent({}), lessons_path=lessons)
    assert not lessons.exists()
    assert [(e["kind"], e["detail"]["reason"]) for e in evs] == [
        (events.event_drift_lesson_skipped, DL.SKIP_VERDICT_CLEAN)]


@pytest.mark.parametrize(("scripts", "reason"), [
    ({"rev-cheap": [_result("not a verdict")]}, DL.SKIP_REVIEW_UNREADABLE),
    ({"rev-cheap": [_result("CLI exploded", is_error=True)]}, DL.SKIP_REVIEW_UNAVAILABLE),
    ({"rev-cheap": [_verdict("minor", ["v1"])], "rev-strong": [_result("garbage")]},
     DL.SKIP_REVIEW_UNREADABLE),
])
def test_unreadable_review_writes_nothing_and_names_reason(tmp_path, env, scripts, reason):
    """B27/B48: an unparseable or errored final review writes nothing; the skip
    event names the exact reason token."""
    lessons = tmp_path / "drift_lessons.jsonl"
    evs = _run(tmp_path / "run", ScriptAgent(scripts), lessons_path=lessons)
    assert not lessons.exists()
    assert [(e["kind"], e["detail"]["reason"]) for e in evs] == [
        (events.event_drift_lesson_skipped, reason)]


def test_unwritable_ledger_emits_typed_failure_never_raises(tmp_path, env):
    """B48: an OSError on the lesson write is a typed write_failed event; the review
    completes normally."""
    blocker = tmp_path / "afile"
    blocker.write_text("not a directory")
    lessons = blocker / "drift_lessons.jsonl"
    agent = ScriptAgent({"rev-cheap": [_verdict("minor", ["v1"])],
                         "rev-strong": [_verdict("minor", ["v1"])]})
    evs = _run(tmp_path / "run", agent, lessons_path=lessons)
    assert [e["kind"] for e in evs] == [events.event_drift_lesson_write_failed]
    assert evs[0]["detail"]["error"]


def test_lesson_text_caps_and_joins():
    """B27: lesson text is a deterministic '; '-join of stripped violations, capped."""
    assert DL.lesson_text(["a", " ", "b"]) == "a; b"
    assert len(DL.lesson_text(["y" * (DL.DRIFT_LESSON_MAX_CHARS + 50)])) == \
        DL.DRIFT_LESSON_MAX_CHARS


def test_legacy_row_without_run_id_still_reads(tmp_path):
    """B27: rows written before the producer landed (no run_id) still read."""
    p = tmp_path / "drift_lessons.jsonl"
    p.write_text('{"ts": 1.0, "slug": "s", "lesson": "old"}\n')
    assert [(r.run_id, r.slug) for r in DL.read_drift_lessons_tolerant(p)] == [("", "s")]


def _planner_payload() -> str:
    """run_planning over the DEFAULT drift_lessons seam (production ledger path);
    returns the PLANNER prompt's user_payload."""
    brief = ProgramBrief(goal="ship X")
    issue = IssueSpec(title="t", need="t", complexity="standard", model_hint="opus",
                      priority="high", acceptance=["ruff"], estimate_pts=1, scope_tag="core")
    plan_json = ProgramPlan(brief=brief, issues=[issue], edges=[],
                            rationale="r").model_dump_json()
    verdict_json = PlanReviewVerdict(approved=True).model_dump_json()
    captured: list[dict] = []

    def transport(prompt: dict) -> str:
        captured.append(prompt)
        return verdict_json if "PLAN_REVIEWER" in prompt["system_brief"] else plan_json

    run_planning(brief, transport, traps=lambda _ws: "")
    return next(p["user_payload"] for p in captured
                if "PLAN_REVIEWER" not in p["system_brief"])


def _isolate_default_ledger(tmp_path, mp) -> Path:
    mp.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "state" / "ckpt.sqlite"))
    reset_config()
    return tmp_path / "state" / "drift_lessons.jsonl"


def test_default_on_run_appends_one_lesson_reaching_next_planning_prompt(tmp_path, env):
    """B27/B48 end to end: a review with a first pass and an
    escalated FINAL flagged verdict appends exactly ONE lesson to the default ledger and
    the next planning prompt carries its text."""
    ledger = _isolate_default_ledger(tmp_path, env)
    agent = ScriptAgent({"rev-cheap": [_verdict("minor", ["first-pass only"])],
                         "rev-strong": [_verdict("major", ["edited forbidden file zz9"])]})
    evs = _run(tmp_path / "run", agent, lessons_path=None)
    rows = DL.read_drift_lessons_tolerant(ledger)
    assert len(rows) == 1
    assert rows[0].lesson == "edited forbidden file zz9"
    assert [e["kind"] for e in evs] == [events.event_drift_lesson_recorded]
    payload = _planner_payload()
    assert "[p1] edited forbidden file zz9" in payload
    assert "first-pass only" not in payload


@pytest.mark.parametrize("scripts", [
    {"rev-cheap": [_verdict("warn", ["cannot see the diff"], missing="diff")]},
    {"rev-cheap": [_verdict("minor", ["v1"])],
     "rev-strong": [_verdict("major", ["edited forbidden file"], missing="plan contract")]},
    {"rev-cheap": [_verdict("minor", ["v1"], missing="diff")],
     "rev-strong": [_result("CLI exploded", is_error=True)]},
    {"rev-cheap": [_verdict("clean", missing="diff")]},
], ids=["first-pass-final", "escalated-final", "escalation-errored", "clean-severity"])
def test_final_verdict_declaring_missing_input_stores_nothing(tmp_path, env, scripts):
    """B27/B48: a FINAL verdict that declares a missing review input stores no lesson,
    whatever its severity or violations; the skip event names review_input_missing."""
    lessons = tmp_path / "drift_lessons.jsonl"
    evs = _run(tmp_path / "run", ScriptAgent(scripts), lessons_path=lessons)
    assert not lessons.exists()
    assert [(e["kind"], e["detail"]["reason"]) for e in evs] == [
        (events.event_drift_lesson_skipped, DL.SKIP_REVIEW_INPUT_MISSING)]


@pytest.mark.parametrize("first_missing", [None, "diff"])
def test_real_finding_mentioning_missing_input_still_stores_one_lesson(
        tmp_path, env, first_missing):
    """B27/B48: only the FINAL verdict's typed declaration skips the lesson; a finding
    whose text mentions missing input is stored, even if the first pass declared one."""
    lessons = tmp_path / "drift_lessons.jsonl"
    finding = "missing_input: handler ignores a missing input file"
    agent = ScriptAgent({"rev-cheap": [_verdict("minor", ["v1"], missing=first_missing)],
                         "rev-strong": [_verdict("major", [finding])]})
    evs = _run(tmp_path / "run", agent, lessons_path=lessons)
    assert [r.lesson for r in DL.read_drift_lessons_tolerant(lessons)] == [finding]
    assert [e["kind"] for e in evs] == [events.event_drift_lesson_recorded]
