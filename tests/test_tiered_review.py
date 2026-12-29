"""B27: tiered drift review in wave_review — cheap first pass on
config().reviewer_model, escalate-once to config().reviewer_escalation_model on
any verdict >= minor or any suspicion, escalated verdict wins, escalation-call
failure keeps the first verdict and records an event, and a 'major' citing zero
concrete violations downgrades to 'warn' (non-blocking). The first-pass prompt is
armed with the refute stance, the three lenses, and the workspace docs/TRAPS.md.

Hermetic: a run_agent seam scripted BY MODEL, a real tmp sqlite engine for the
quota ledger, a real EventLedger, a recording Plane double, _pl_transition
monkeypatched to a no-op. Direct _wave_review calls (like test_wave_lint drives
_wave_execute) — the full graph is not needed to exercise the tier.
SIMULATION: B27 (tiered review escalation; §3 wave_review).
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlmodel import Session, select

import loom.core.graph as G
from loom.config import reset_config
from loom.context import build_reviewer_context, reviewer_contract_chars
from loom.core.contracts import PlanContract
from loom.core.events import (
    EventLedger,
    event_review_drift_contract_input,
    event_review_input_declared_missing,
)
from loom.core.graph import GraphDeps, _wave_review
from loom.core.transports import AgentResult, TokenUsage
from loom.storage import QuotaLedger, Run, RunStatus, init_db, make_engine
from loom.workspace.git import run_git

pytestmark = pytest.mark.unit

SLUG = "p1"


def _verdict(severity, violations=(), suspicion=False, *, is_error=False) -> AgentResult:
    body = json.dumps({"severity": severity, "violations": list(violations),
                       "suspicion": suspicion})
    return AgentResult(text=body, usage=TokenUsage(input_tokens=1, output_tokens=1),
                       is_error=is_error)


class ScriptAgent:
    """run_agent seam scripted BY MODEL: each model maps to a queue of results
    (popped per call); an unscripted model returns a clean verdict. Records the
    model and prompt of every call."""

    def __init__(self, scripts) -> None:
        self.scripts = {m: list(v) for m, v in scripts.items()}
        self.calls: list[str] = []
        self.prompts: list[tuple[str, str]] = []

    def __call__(self, workspace, prompt, *, model, **kwargs) -> AgentResult:
        self.calls.append(model)
        self.prompts.append((model, prompt))
        q = self.scripts.get(model)
        if q:
            return q.pop(0)
        return _verdict("clean")

    def prompt_for(self, model: str) -> str:
        return next(p for m, p in self.prompts if m == model)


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


def _make(base, agent, *, traps=None):
    root = Path(base)
    root.mkdir(parents=True, exist_ok=True)
    engine = make_engine(f"sqlite:///{root / 'loom.db'}")
    init_db(engine)
    with Session(engine) as session:
        session.add(Run(run_id="r1", user_id="u1", need="n",
                        repo_url="https://x/y", status=RunStatus.running))
        session.commit()
    plane = RecordingPlane()
    ledger = EventLedger(root / "events.jsonl", now=lambda: 111.0)
    deps = GraphDeps(plane=plane, engine=engine, run_agent=agent, ledger=ledger,
                     run_gate2=lambda workspace, contract: (0, ""),
                     sleep=lambda s: None, monotonic=lambda: 0.0, now=lambda: 0.0)
    wt = root / "wt" / SLUG
    wt.mkdir(parents=True)
    if traps is not None:
        (wt / "docs").mkdir()
        (wt / "docs" / "TRAPS.md").write_text(traps)
    state = {
        "user_id": "u1", "run_id": "r1", "waves": [[SLUG]], "wave_index": 0,
        "failed_plans": [],
        "plane_refs": {SLUG: {"project_id": "P", "issue_id": "I"}},
        "worktree_paths": {SLUG: {"path": str(wt), "branch": f"loom/{SLUG}",
                                  "mode": "worktree", "lease_id": "L1"}},
        "log": [],
    }
    return deps, plane, ledger, engine, state


def _quota_count(engine) -> int:
    with Session(engine) as session:
        return len(session.exec(select(QuotaLedger)).all())


def test_clean_first_pass_makes_no_escalation_call(tmp_path, env):
    """B27: a clean first-pass verdict never consults the escalation model."""
    agent = ScriptAgent({"rev-cheap": [_verdict("clean")]})
    deps, plane, _ledger, engine, state = _make(tmp_path, agent)
    _wave_review(deps, state)
    assert agent.calls == ["rev-cheap"]           # exactly one review call
    assert "rev-strong" not in agent.calls        # no escalation
    assert _quota_count(engine) == len(agent.calls) == 1
    assert plane.comments and "drift report" in plane.comments[0][1]


def test_minor_triggers_one_escalation_whose_verdict_wins(tmp_path, env):
    """B27: verdict >= minor escalates exactly once; the stronger model's verdict
    (and its text) wins the drift report."""
    agent = ScriptAgent({
        "rev-cheap": [_verdict("minor", ["maybe off"])],
        "rev-strong": [_verdict("major", ["confirmed: reader X not migrated"])],
    })
    deps, _plane, _ledger, engine, state = _make(tmp_path, agent)
    delta = _wave_review(deps, state)
    assert agent.calls == ["rev-cheap", "rev-strong"]   # exactly one escalation
    assert "confirmed: reader X not migrated" in delta["drift_reports"][SLUG]
    assert _quota_count(engine) == len(agent.calls) == 2


def test_suspicion_without_minor_still_escalates(tmp_path, env):
    """B27 intent: 'any suspicion, not just confirmed findings' escalates even at
    a sub-minor severity."""
    agent = ScriptAgent({
        "rev-cheap": [_verdict("warn", suspicion=True)],
        "rev-strong": [_verdict("clean")],
    })
    deps, _plane, _ledger, _engine, state = _make(tmp_path, agent)
    _wave_review(deps, state)
    assert agent.calls == ["rev-cheap", "rev-strong"]


def test_escalation_failure_keeps_first_verdict_and_records_event(tmp_path, env):
    """B27: an is_error escalation call keeps the first verdict (its text stays
    the drift report) and appends a review_escalation_failed event; the run keeps
    moving (wave_review returns its delta)."""
    agent = ScriptAgent({
        "rev-cheap": [_verdict("major", ["real violation"])],
        "rev-strong": [_verdict("clean", is_error=True)],
    })
    deps, _plane, ledger, engine, state = _make(tmp_path, agent)
    delta = _wave_review(deps, state)
    assert agent.calls == ["rev-cheap", "rev-strong"]
    assert "real violation" in delta["drift_reports"][SLUG]   # first verdict stands
    events = [e for e in ledger.read() if e["kind"] == "review_escalation_failed"]
    assert len(events) == 1 and events[0]["plan_slug"] == SLUG
    assert _quota_count(engine) == len(agent.calls) == 2       # both calls recorded
    assert delta["drift_reports"][SLUG]                        # run kept moving


def test_major_with_zero_violations_downgrades_to_warn_no_escalation(tmp_path, env):
    """B27 SIZE IS NOT DRIFT: a 'major' citing zero concrete violations downgrades
    to 'warn' — logged, non-blocking — and does NOT escalate."""
    agent = ScriptAgent({"rev-cheap": [_verdict("major", [])]})
    deps, plane, _ledger, _engine, state = _make(tmp_path, agent)
    delta = _wave_review(deps, state)
    assert agent.calls == ["rev-cheap"]           # no escalation
    assert "rev-strong" not in agent.calls
    assert any("downgraded" in line for line in delta["log"])
    assert plane.comments                          # still non-blocking: comment posted


def test_first_pass_prompt_is_lens_armed_with_traps(tmp_path, env):
    """B27 criterion #3: the first-pass prompt carries the refute stance, all
    three lens names, and the workspace docs/TRAPS.md content."""
    agent = ScriptAgent({"rev-cheap": [_verdict("clean")]})
    deps, _plane, _ledger, _engine, state = _make(
        tmp_path, agent, traps="- git: diff never lists untracked files\n")
    _wave_review(deps, state)
    prompt = agent.prompt_for("rev-cheap")
    assert "REFUTE" in prompt
    assert "CLAIMS" in prompt
    assert "STATE READERS" in prompt
    assert "EDGE/ERROR PATHS" in prompt
    assert "diff never lists untracked files" in prompt   # TRAPS injected


def test_prompt_builds_when_traps_absent_or_empty(tmp_path, env):
    """B27 criterion #3 degenerate case (captured-text-shapes): an absent or
    empty docs/TRAPS.md must not crash the prompt build; the lens block still
    ships."""
    agent = ScriptAgent({"rev-cheap": [_verdict("clean")]})
    deps, _p, _l, _e, state = _make(tmp_path / "absent", agent)   # no TRAPS file
    _wave_review(deps, state)
    assert "CLAIMS" in agent.prompt_for("rev-cheap")
    agent2 = ScriptAgent({"rev-cheap": [_verdict("clean")]})
    deps2, _p2, _l2, _e2, state2 = _make(tmp_path / "empty", agent2, traps="   \n")
    _wave_review(deps2, state2)
    assert "CLAIMS" in agent2.prompt_for("rev-cheap")


def test_prose_wrapped_verdict_recovers_and_escalates(tmp_path, env, monkeypatch):
    """Red-review F1: a cheap model wrapping the verdict JSON in prose must
    still parse — a real major escalates instead of silently reading clean."""
    from loom.core.graph import _parse_verdict

    verdict, ok = _parse_verdict(
        'Here is my verdict: {"severity": "major", '
        '"violations": ["reader X unmigrated"], "suspicion": true}')
    assert ok is True
    assert verdict["severity"] == "major"
    assert verdict["violations"] == ["reader X unmigrated"]


def test_unparseable_verdict_reports_not_ok():
    """Red-review F1: truly unparseable output is fail-soft clean but flagged
    ok=False so the caller ledgers the degradation — never silent."""
    from loom.core.graph import _parse_verdict

    verdict, ok = _parse_verdict("I could not review this diff, sorry.")
    assert ok is False
    assert verdict["severity"] == "clean"


def test_string_violations_coerce_to_list_not_dropped():
    """Red-review F3: a non-list violations value must not become [] (which
    mis-triggered the size-only downgrade and suppressed escalation)."""
    from loom.core.graph import _downgrade_unsupported_major, _parse_verdict

    verdict, ok = _parse_verdict(
        '{"severity": "major", "violations": "reader X unmigrated"}')
    assert ok is True
    assert verdict["violations"] == ["reader X unmigrated"]
    v, downgraded = _downgrade_unsupported_major(verdict)
    assert downgraded is False and v["severity"] == "major"


def test_verdict_format_offers_both_suspicion_literals():
    """Red-review F4: the output template must not hardcode 'suspicion': false
    — a format-obedient model would dead-end the suspicion channel."""
    from loom.core.graph import _VERDICT_FORMAT

    assert "true|false" in _VERDICT_FORMAT


def _contract_events(ledger) -> list[dict]:
    return [e for e in ledger.read() if e["kind"] == event_review_drift_contract_input]


def _with_contract(state, objective="o") -> str:
    plan = PlanContract(slug=SLUG, title="t", objective=objective, allowed_files=["a.py"])
    state["plan_contracts"] = {SLUG: plan.model_dump()}
    return plan.model_dump_json()


def test_contract_event_one_per_tier_when_escalated(tmp_path, env):
    """B27/B48: one record per reviewer tier that ran."""
    agent = ScriptAgent({
        "rev-cheap": [_verdict("minor", ["maybe off"])],
        "rev-strong": [_verdict("major", ["confirmed"])],
    })
    deps, _plane, ledger, _engine, state = _make(tmp_path, agent)
    contract = _with_contract(state)
    delta = _wave_review(deps, state)
    assert contract in agent.prompt_for("rev-cheap")
    assert contract in agent.prompt_for("rev-strong")
    events = _contract_events(ledger)
    assert [e["detail"] for e in events] == [
        {"tier": tier, "contract_supplied": True, "contract_chars": len(contract)}
        for tier in ("first_pass", "escalation")]
    assert all(e["run_id"] == "r1" and e["plan_slug"] == SLUG for e in events)
    assert agent.calls == ["rev-cheap", "rev-strong"]
    assert "confirmed" in delta["drift_reports"][SLUG]


@pytest.mark.parametrize("is_error", [False, True])
def test_contract_event_absent_contract_is_false_and_zero(tmp_path, env, is_error):
    """B27/B48: a review handed no contract says so, errored replies included."""
    agent = ScriptAgent({"rev-cheap": [_verdict("clean", is_error=is_error)]})
    deps, _plane, ledger, _engine, state = _make(tmp_path, agent)
    delta = _wave_review(deps, state)
    events = _contract_events(ledger)
    assert len(events) == 1
    assert events[0]["detail"] == {"tier": "first_pass", "contract_supplied": False,
                                   "contract_chars": 0}
    assert agent.calls == ["rev-cheap"]
    assert ("review unavailable" in delta["drift_reports"][SLUG]) is is_error


@pytest.mark.parametrize("budget", [200, 10])
def test_contract_event_measures_trimmed_contract(tmp_path, env, budget):
    """B27/B48: the size is what the reviewer received after budget trimming,
    not the stored contract's size."""
    env.setenv("CTX_BUDGET_REVIEWER", str(budget))
    reset_config()
    agent = ScriptAgent({"rev-cheap": [_verdict("clean")]})
    deps, _plane, ledger, _engine, state = _make(tmp_path, agent)
    contract = _with_contract(state, objective="X" * 5000)
    _wave_review(deps, state)
    events = _contract_events(ledger)
    assert len(events) == 1
    detail = events[0]["detail"]
    if budget == 10:
        assert detail == {"tier": "first_pass", "contract_supplied": False, "contract_chars": 0}
        return
    after_header = agent.prompt_for("rev-cheap").rpartition("# CONTRACT\n")[2]
    handed, marker, _rest = after_header.partition("\n\n[CTX-TRUNCATED role=reviewer")
    assert marker
    assert detail["contract_chars"] == len(handed)
    assert contract.startswith(handed) and len(handed) < len(contract)
    assert detail["contract_supplied"] is True


@pytest.mark.parametrize("is_error", [False, True])
def test_contract_event_absent_contract_recorded_for_both_tiers(tmp_path, env, is_error):
    """B27/B48: both tiers say they had no contract, an errored re-review included."""
    agent = ScriptAgent({
        "rev-cheap": [_verdict("minor", ["x"])],
        "rev-strong": [_verdict("clean", is_error=is_error)],
    })
    deps, _plane, ledger, _engine, state = _make(tmp_path, agent)
    delta = _wave_review(deps, state)
    assert [e["detail"] for e in _contract_events(ledger)] == [
        {"tier": t, "contract_supplied": False, "contract_chars": 0}
        for t in ("first_pass", "escalation")]
    assert delta["drift_reports"][SLUG]


def test_escalation_prompt_carries_contract_and_each_violation(tmp_path, env):
    """B27/B48: the re-review sees the plan contract and every first-pass violation."""
    # The 20000-char violation exceeds the context budget: it must not displace the contract.
    violations = ["reader X not migrated", 'claim "y" has no test', "V" * 20000]
    agent = ScriptAgent({
        "rev-cheap": [_verdict("minor", violations)],
        "rev-strong": [_verdict("clean")],
    })
    deps, _plane, _ledger, _engine, state = _make(tmp_path, agent)
    contract = _with_contract(state)
    _wave_review(deps, state)
    prompt = agent.prompt_for("rev-strong")
    assert contract in prompt
    assert all(v in prompt for v in violations)


def test_contract_event_write_failure_keeps_verdict(tmp_path, env):
    """B27/B48: a failed event write is named in the run log and never costs
    the review its verdict."""
    clean = _verdict("clean")
    agent = ScriptAgent({"rev-cheap": [clean]})
    deps, _plane, ledger, _engine, state = _make(tmp_path, agent)
    original = ledger.append

    def failing_append(*args, **kwargs):
        if kwargs.get("kind") == event_review_drift_contract_input:
            raise OSError("disk full")
        return original(*args, **kwargs)

    env.setattr(ledger, "append", failing_append)
    delta = _wave_review(deps, state)
    assert clean.text in delta["drift_reports"][SLUG]
    assert any("contract event not recorded (p1)" in line for line in delta["log"])


@pytest.mark.slow
def test_escalation_gets_same_contract_and_diff_context(tmp_path, env):
    """B27: both tiers review the identical contract and diff context."""
    agent = ScriptAgent({"rev-cheap": [_verdict("minor", ["x"])],
                         "rev-strong": [_verdict("clean")]})
    deps, _plane, _ledger, _engine, state = _make(tmp_path, agent)
    _with_contract(state)
    wt = state["worktree_paths"][SLUG]["path"]
    run_git(["-C", wt, "init", "-q"])

    def commit(content, message) -> str:
        Path(wt, "a.py").write_text(content)
        run_git(["-C", wt, "add", "-A"])
        run_git(["-C", wt, "-c", "user.email=t@t", "-c", "user.name=t",
                 "commit", "-q", "-m", message])
        return run_git(["-C", wt, "rev-parse", "HEAD"]).stdout.strip()

    state["base_shas"] = {SLUG: commit("x = 1\n", "base")}
    state["commit_shas"] = {SLUG: commit("x = 2\n", "head")}
    _wave_review(deps, state)
    first, second = (agent.prompt_for(m).partition("# CONTRACT\n")[2]
                     for m in ("rev-cheap", "rev-strong"))
    assert "+x = 2" in first
    assert second == first


def test_reviewer_contract_chars_blank_is_zero():
    """B27/B48: blank contract text counts as not supplied."""
    for blank in ("", "  \n"):
        assert reviewer_contract_chars(build_reviewer_context("d", blank, []), blank) == 0


def _declaring(severity, missing, violations=()) -> AgentResult:
    body = json.dumps({"severity": severity, "violations": list(violations),
                       "suspicion": False, "missing_input": missing})
    return AgentResult(text=body, usage=TokenUsage(input_tokens=1, output_tokens=1),
                       is_error=False)


def _missing_events(ledger) -> list[dict]:
    return [e for e in ledger.read() if e["kind"] == event_review_input_declared_missing]


def test_declared_missing_input_is_typed_and_recorded_once(tmp_path, env):
    """B27/B48: a declared missing input is a typed verdict field, recorded once,
    and causes no escalation."""
    from loom.core.graph import _parse_verdict

    reply = _declaring("clean", " plan contract ")
    verdict, ok = _parse_verdict(reply.text)
    assert ok is True
    assert verdict["missing_input"] == "plan contract"
    agent = ScriptAgent({"rev-cheap": [reply]})
    deps, _plane, ledger, _engine, state = _make(tmp_path, agent)
    _wave_review(deps, state)
    events = _missing_events(ledger)
    assert len(events) == 1
    assert events[0]["run_id"] == "r1" and events[0]["plan_slug"] == SLUG
    assert events[0]["detail"] == {"missing_inputs": {"first_pass": "plan contract"}}
    assert agent.calls == ["rev-cheap"]


@pytest.mark.parametrize("reply", [
    _verdict("warn", ["v"]),
    _declaring("warn", None, ["v"]),
], ids=["key-absent", "key-null"])
def test_verdict_without_declaration_unchanged(tmp_path, env, reply):
    """B27/B48: with no declaration the verdict, calls, report and events are
    what they were before the field existed."""
    from loom.core.graph import _parse_verdict

    assert _parse_verdict(reply.text) == (
        {"severity": "warn", "violations": ["v"], "suspicion": False,
         "missing_input": None}, True)
    agent = ScriptAgent({"rev-cheap": [reply]})
    deps, plane, ledger, _engine, state = _make(tmp_path, agent)
    delta = _wave_review(deps, state)
    assert agent.calls == ["rev-cheap"]
    assert delta["drift_reports"][SLUG] == reply.text
    assert len(plane.comments) == 1
    assert _missing_events(ledger) == []
    assert [e for e in ledger.read() if e["kind"] == "review_unparseable"] == []


def test_both_tiers_declaring_write_one_event(tmp_path, env):
    """B27/B48: declarations from both tiers land in one event, keyed by tier."""
    agent = ScriptAgent({
        "rev-cheap": [_declaring("minor", "contract", ["x"])],
        "rev-strong": [_declaring("clean", "diff")],
    })
    deps, _plane, ledger, _engine, state = _make(tmp_path, agent)
    _wave_review(deps, state)
    events = _missing_events(ledger)
    assert len(events) == 1
    assert events[0]["detail"] == {
        "missing_inputs": {"first_pass": "contract", "escalation": "diff"}}


@pytest.mark.parametrize("is_error", [False, True])
def test_first_pass_declaration_survives_escalation(tmp_path, env, is_error):
    """B27/B48: the first-pass declaration is kept whether the escalated verdict
    wins or its call fails."""
    agent = ScriptAgent({
        "rev-cheap": [_declaring("minor", "contract", ["x"])],
        "rev-strong": [_verdict("clean", is_error=is_error)],
    })
    deps, _plane, ledger, _engine, state = _make(tmp_path, agent)
    _wave_review(deps, state)
    assert agent.calls == ["rev-cheap", "rev-strong"]
    events = _missing_events(ledger)
    assert len(events) == 1
    assert events[0]["detail"] == {"missing_inputs": {"first_pass": "contract"}}


@pytest.mark.parametrize("missing", [["a"], 7, False, "  "])
def test_malformed_declaration_takes_unparseable_path(tmp_path, env, missing):
    """B27/B48: a declaration that is not a non-blank string is a malformed
    verdict, ledgered as unparseable and never as a missing input."""
    from loom.core.graph import _parse_verdict

    reply = _declaring("major", missing, ["x"])
    verdict, ok = _parse_verdict(reply.text)
    assert ok is False
    assert verdict["severity"] == "clean"
    assert verdict["missing_input"] is None
    agent = ScriptAgent({"rev-cheap": [reply]})
    deps, _plane, ledger, _engine, state = _make(tmp_path, agent)
    _wave_review(deps, state)
    assert len([e for e in ledger.read() if e["kind"] == "review_unparseable"]) == 1
    assert _missing_events(ledger) == []


def test_missing_input_event_write_failure_keeps_verdict(tmp_path, env):
    """B27/B48: a failed missing-input event write is named in the run log and
    never costs the review its verdict."""
    reply = _declaring("clean", "contract")
    agent = ScriptAgent({"rev-cheap": [reply]})
    deps, _plane, ledger, _engine, state = _make(tmp_path, agent)
    original = ledger.append

    def failing_append(*args, **kwargs):
        if kwargs.get("kind") == event_review_input_declared_missing:
            raise OSError("disk full")
        return original(*args, **kwargs)

    env.setattr(ledger, "append", failing_append)
    delta = _wave_review(deps, state)
    assert reply.text in delta["drift_reports"][SLUG]
    assert any("missing review input event not recorded (p1)" in line
               for line in delta["log"])


def test_both_reviewer_prompts_explain_missing_input(tmp_path, env):
    """B27/B48: both reviewer tiers are told how and when to declare a missing
    input."""
    agent = ScriptAgent({
        "rev-cheap": [_verdict("minor", ["x"])],
        "rev-strong": [_verdict("clean")],
    })
    deps, _plane, _ledger, _engine, state = _make(tmp_path, agent)
    _wave_review(deps, state)
    for model in ("rev-cheap", "rev-strong"):
        prompt = agent.prompt_for(model)
        assert '"missing_input"' in prompt
        assert "Only when an input you needed" in prompt
