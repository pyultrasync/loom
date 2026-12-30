"""The LangGraph cascade — loom's execution graph (GRAPH-SPEC v4 §1-§8).

One LangGraph thread per run (``thread_id = run_id``), checkpointed by a
``SqliteSaver`` at ``config().graph_checkpoint_path`` (WAL). Every external
effect — Plane writes, agent invocations, ship calls, worktree provisioning,
clocks — goes through an injected :class:`GraphDeps` seam, so the whole graph
is exercised hermetically (THE fakes, canned clocks, no subprocess).

Determinism spine:
- Every Plane state write goes through :func:`_pl_transition`, which asks
  ``mapping.transition_allowed`` FIRST — the single transition authority is
  never reimplemented here, and an illegal edge raises before any write.
- Pause return-states live in ``runs.pause_state`` (DB), never in the issue
  body (§5.2) — the issue gets only a human-readable comment, so the
  single-token-strict contract codec never sees a second token.
- Ship failures are mapped BY EXCEPTION TYPE to the DESIGN §15 classes
  (§6.1): resource/environment pause (no failure record), work fails the
  PLAN (typed record via events.py), anything unrecognized re-raises loud.

graph.py does not write credentials/materials into run/build workspaces — provisioning is read-only at workspace boundaries.
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from html import escape
from pathlib import Path
from re import compile as _re_compile
from time import monotonic as _time_monotonic
from time import sleep as _time_sleep
from time import time as _time_time
from typing import Any, TypedDict

import httpx
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt
from pydantic import ValidationError
from sqlmodel import Session

from loom.battery.authoring_gate import declared_command_tokens
from loom.battery.command_runner import resolve_declared_program
from loom.battery.probe import ProbeResult
from loom.budget import RunBudgetExceeded, check_budget, resolve_cap
from loom.config import config
from loom.context import (
    SIMPLE_CODE_RULES,
    ContextBundle,
    build_implementer_context,
    build_reviewer_context,
    build_vp_context,
    reviewer_contract_chars,
)
from loom.core import mechcheck, prepush_battery, repair_head_guard, ship, ship_repair
from loom.core.check_sandbox import run_check
from loom.core.contracts import (
    ContractError,
    ParkCheckEvidence,
    ParkedPlan,
    ParkRefusal,
    PlanContract,
    RoadmapContract,
    SatisfiedPlan,
    SatisfiedUnverified,
    SatisfiedVerdict,
    WiringConsumer,
    census_absent_deliverables,
    census_dropped_entries,
    census_write_paths,
    parallel_eligible,
)
from loom.core.dep_guard import (
    NearMissDependencyError,
    TooYoungDependencyError,
    default_registry_lookup,
    near_misses_among,
    too_young_among,
    workspace_new_dependencies,
)
from loom.core.events import (
    MERGE_POLICY_HOLD_KIND,
    EventLedger,
    event_agent_permission_refused,
    event_build_selector_collect_empty,
    event_build_selector_collect_exhausted,
    event_build_selector_collect_passed,
    event_build_selector_collect_repair_iteration,
    event_build_selector_collect_skipped,
    event_build_selector_collect_tree_dirty,
    event_check_command_env_withheld,
    event_commit_adopted,
    event_drift_lesson_recorded,
    event_drift_lesson_skipped,
    event_drift_lesson_write_failed,
    event_frozen_file_plan_refused,
    event_frozen_file_restored,
    event_gate2_boundary_census_dropped,
    event_merge_policy_auto_approved,
    event_merge_policy_ship_approval_accepted,
    event_merge_policy_tier_resolved,
    event_plan_dropped,
    event_prepush_exhaustion_output_fitted,
    event_repair_head_guard_refused,
    event_repair_output_fitted,
    event_review_drift_contract_input,
    event_review_input_declared_missing,
    event_run_contract_census_diverged,
    event_run_contract_repo_constraints_applied,
    event_run_contract_repo_constraints_skipped,
    event_run_contract_seeded_from_census,
    event_ship_approval_policy_resolved,
    event_ship_ci_wait_pushed_head_diverged,
    event_ship_ci_wait_pushed_head_unresolved,
    event_ship_deliverable_absent,
    event_ship_first_attempt_failed,
    event_ship_log_tail_unavailable,
    event_ship_open_pr_adopted,
    event_ship_retry_reuse_unavailable,
    event_ship_retry_reused_pr,
    event_unchanged_workspace_decided,
    event_wiring_consumers_derived_from_dag,
    event_wiring_consumers_derived_from_program_downstream,
    event_wiring_excused_by_downstream_program_node,
    event_wiring_library_test_tracked_skipped,
    event_wiring_library_test_use_credited,
)
from loom.core.failures import classify_failure, error_tail
from loom.core.import_smoke import ImportSmokeError, _default_import_smoke
from loom.core.output_fit import fit_gate_output
from loom.core.review import ReviewError
from loom.core.review_node import review_wave
from loom.core.transports import AgentResult, _probe_sandbox, build_withheld_env
from loom.gate2 import EXIT_BOUNDARY
from loom.gate2 import evidence as gate2_evidence
from loom.jsonrepair import extract_balanced_json
from loom.park_checkout import ParkCheckoutTransportError
from loom.park_verify import CheckResult, Verdict, WorkspaceUnresolvedError
from loom.plan.brief_shape import normalize_frozen_files, normalize_frozen_path
from loom.plan.contracts import FileCensusEntry
from loom.plan.drift_lessons import (
    SKIP_NO_VIOLATIONS,
    SKIP_REVIEW_INPUT_MISSING,
    SKIP_REVIEW_UNAVAILABLE,
    SKIP_REVIEW_UNREADABLE,
    SKIP_VERDICT_CLEAN,
    record_drift_lesson,
)
from loom.plan.repo_constraints import (
    REPO_CONSTRAINTS_FILE,
    RepoConstraintsRead,
    constraints_block,
    read_repo_constraints,
)
from loom.plane.mapping import (
    ESCALATION_LABEL,
    gate_state_creates,
    plan_to_issue,
    transition_allowed,
)
from loom.plane.schemas import IssueCreate, IssueUpdate
from loom.ship.merge_policy import TIER_OPERATOR_GATE
from loom.ship.merge_policy import decide as _merge_decide
from loom.ship.merge_policy import load_tier_config as _load_tier_config
from loom.ship.merge_policy import resolve_tier_config as _resolve_tier_config
from loom.storage import Run, record_quota, run_spend
from loom.wiring_census import WiringCensusError, symbols_used_by_tests, wiring_census
from loom.workspace.env_provision import _default_install_locked_env, provision_locked_env
from loom.workspace.git import GitError
from loom.workspace.isolation import Workspace
from loom.workspace.isolation import provision as _real_provision
from loom.workspace.mirrors import mirror_path
from loom.workspace.worktrees import Lease

_TAG_RE = _re_compile(r"<[^>]+>")
# B25 evidence pass: file-like tokens (a dotted extension) named in the free-text
# need. Free text → regex is the sanctioned tool (determinism doctrine); the
# match set is made deterministic (sorted+deduped) and feeds an INFORMATION-ONLY
# prompt block, never a transition.
_HEAD_PATH_RE = _re_compile(r"[A-Za-z0-9_][A-Za-z0-9_./-]*\.[A-Za-z0-9]+")


class GraphError(RuntimeError):
    """Base for graph-level failures. Always loud."""


class IllegalTransitionError(GraphError):
    """A node asked for a Plane edge transition_allowed refuses."""


class ResourceUnavailableError(GraphError):
    """RESOURCE-class failure (§6.1): checkpoint + exit; DB ``resource_paused``;
    the reconciler resumes after resume-at/probe. Never a failure record."""

    def __init__(self, resource: str, detail: str = "", resume_after_ts: float | None = None,
                 pending_gate: dict[str, Any] | None = None):
        self.resource = resource
        self.resume_after_ts = resume_after_ts
        self.pending_gate = pending_gate
        super().__init__(f"resource unavailable: {resource}: {detail}")


class EnvironmentFailureError(GraphError):
    """ENVIRONMENT-class failure (§6.1): repair → retry once → pause with the
    remediation in the remedy comment. Never blamed on the work."""


class ProvisioningStageError(GraphError):
    """A run died in provisioning (mirror clone, worktree add, clone) BEFORE any
    implementation work began — an ENVIRONMENT failure by STAGE, never the change's
    fault (regression run f7ff6f26, classified 'work'). ``stage`` is the record-facing
    provisioning-stage name; the underlying failure is chained as ``__cause__`` so its
    verbatim tail stays the evidence."""

    def __init__(self, stage: str, cause: BaseException) -> None:
        self.stage = stage
        super().__init__(f"provisioning failed at {stage}: {cause}")


class LintRepairExhausted(GraphError):
    """B52 (DESIGN §15 REPAIR state): the bounded lint repair loop ran its full
    budget and the pinned linter is still red. Carries the final linter output as
    Blocked evidence (§15: blocked is the exhaustion outcome only, with evidence).
    A WORK-class failure of the plan — like import smoke — never a new terminal
    state."""

    def __init__(self, slug: str, output: str):
        self.slug = slug
        self.output = output
        super().__init__(f"lint repair exhausted for {slug}")


class SelectorCollectExhausted(GraphError):
    """build-gate-pinned-selector-collect: the bounded builder repair loop ran its full
    budget and a pinned battery selector still collects no test. Carries the final collect
    evidence; a WORK-class failure of the plan (mirror of LintRepairExhausted)."""

    def __init__(self, slug: str, output: str):
        self.slug = slug
        self.output = output
        super().__init__(f"selector collect repair exhausted for {slug}")


@dataclass(frozen=True)
class WiringGateRefusal:
    """wave-gate-orphan-refuse-ship typed gate outcome. ``reason`` is
    'orphan_unexcused' (new non-test symbols with no wiring inventory_tag) or
    'census_unanalyzable' (a diff file could not be parsed/read — fail loud, never
    a silent pass). ``orphans`` names every unexcused 'module::symbol' (sorted);
    ``detail`` is the ledger/PL message. Both reasons fail the PLAN as WORK
    (Approved->Blocked, into failed_plans, NO push): the plan owns its own diff."""

    slug: str
    reason: str
    orphans: tuple[str, ...]
    detail: str


# ── RunState (§2) ─────────────────────────────────────────────────────


class RunState(TypedDict, total=False):
    """LG state schema — all values JSON-serializable (contracts ride as
    ``.model_dump()`` dicts so SqliteSaver can serialize them)."""

    run_id: str
    user_id: str
    project_id: str
    need: str
    repo_url: str
    roadmap: dict[str, Any]
    plan_contracts: dict[str, Any]
    plane_refs: dict[str, Any]
    escalation_ref: dict[str, Any] | None
    waves: list[list[str]]
    wave_index: int
    task_results: dict[str, Any]
    commit_shas: dict[str, str]
    base_shas: dict[str, str]  # pre-agent baseline per slug (s16 no-op-ship guard)
    worktree_paths: dict[str, Any]
    drift_reports: dict[str, str]
    approvals: dict[str, bool]
    approved_commits: dict[str, str]  # slug -> commit the owner was shown and approved, at the ship gate or a later hold; "" == none recorded
    shipped: list[str]
    failed_plans: list[str]
    parked: dict[str, Any]  # B25: slug → {project_id, issue_id, blocked_reason}
    log: list[str]
    vp_escalation: dict[str, Any] | None
    review_notes: dict[str, Any]  # B45: slug -> [MEDIUM note strings] carried into the PR body
    brief: dict[str, Any] | None  # typed run-input brief carrier (program slug + use_cases); None == absent
    program_id: str | None  # B49: a program run's Plane project id (== the program id); None for ad-hoc runs
    ship_battery: dict[str, Any] | None  # forward-wired ship-time battery result (battery-at-ship fills it); absent in prod today -> None
    ship_targeted_tests: dict[str, Any] | None  # forward-wired targeted-test result carrier; absent today -> None
    ship_lint: dict[str, Any] | None  # forward-wired lint result carrier; absent today -> None
    already_delivered: list[str]  # unchanged-workspace decision: slugs ended Done with no diff (switch on only)
    plan_drop_reasons: dict[str, str]  # plan-drop-reason-events: slug -> reason token


# ── GraphDeps — every injected seam ───────────────────────────────────


def _default_push(lease: dict[str, Any], repo_url: str, token: str, *,
                  sleep: Callable[[float], None] | None = None,
                  monotonic: Callable[[], float] | None = None) -> None:
    """Production push wiring: rebuild the Lease and go through the ship seam."""
    ship.push(Lease(**lease), repo_url, token, sleep=sleep, monotonic=monotonic)


def _default_commit_workspace(path: str, message: str) -> bool:
    """V2 doctrine (soak run 34c6d8da: the real agent wrote envdrift.py and
    committed NOTHING — three branches shipped vacuously at the seed sha):
    the ORCHESTRATOR commits; agents are never trusted to. Returns True when a
    commit was created. Ephemeral artifacts excluded by pathspec, not config."""
    from loom.workspace.git import LOOM_COMMIT_EMAIL, LOOM_COMMIT_NAME, run_git

    status = run_git(["-C", path, "status", "--porcelain"]).stdout.strip()
    if not status:
        return False
    run_git(["-C", path, "add", "-A", "--",
             ":(exclude,glob)**/__pycache__/**", ":(exclude,glob)**/*.pyc",
             ":(exclude).env"])
    staged = run_git(["-C", path, "diff", "--cached", "--name-only"]).stdout.strip()
    if not staged:
        return False
    run_git(["-C", path, "-c", f"user.email={LOOM_COMMIT_EMAIL}", "-c", f"user.name={LOOM_COMMIT_NAME}",
             "commit", "-q", "-m", message])
    return True


def _default_integrate_local(path: str, repo_url: str, slug: str) -> None:
    """Advance the local origin's default branch to this branch's HEAD.
    Serial plans in a run fork before earlier ships land, so integrate is
    fetch -> rebase -> push: stack this plan's commits on origin's live main,
    then FF-push (non-ff still refused loud by git). A conflicting rebase is
    aborted (workspace left clean) and the GitError propagates as a ship
    failure — soak run 30f9504's lesson."""
    from loom.workspace.git import LOOM_COMMIT_EMAIL, LOOM_COMMIT_NAME, GitError, run_git

    run_git(["-C", path, "fetch", repo_url, "main"])
    try:
        # Rebase RE-CREATES commits, which requires a COMMITTER identity in the
        # environment. Pin one explicitly: a host with no global git identity
        # (fresh server, CI runner) otherwise fails `rebase` with exit 128 —
        # loom main was CI-red for 7h on exactly this (2026-08-03 root-cause:
        # the s18 test passed locally, failed on every ubuntu-latest runner).
        run_git(["-C", path, "-c", f"user.name={LOOM_COMMIT_NAME}", "-c", f"user.email={LOOM_COMMIT_EMAIL}",
                 "rebase", "FETCH_HEAD"])
    except GitError:
        run_git(["-C", path, "rebase", "--abort"])
        raise
    run_git(["-C", path, "push", repo_url, "HEAD:refs/heads/main"])


def _default_head_sha(path: str) -> str:
    """HEAD sha of a workspace — behind the git seam (never bare subprocess)."""
    from loom.workspace.git import run_git

    return run_git(["-C", path, "rev-parse", "HEAD"]).stdout.strip()


def _default_commit_author(path: str, sha: str) -> tuple[str, str]:
    """(author name, author email) of `sha` from git's own record — behind the git seam."""
    from loom.workspace.git import run_git

    out = run_git(["-C", path, "log", "-1", "--format=%an%x00%ae", sha]).stdout.rstrip("\n")
    name, _, email = out.partition("\x00")
    return name, email


def _default_run_lint(cmd: list[str], cwd: str, *,
                      timeout_sec: float | None = None,
                      env: dict[str, str] | None = None,
                      run: Callable[..., Any] | None = None) -> tuple[int, str]:
    """Run a discovered lint command in the workspace; return (exit_code, output).
    B52 captures stdout+stderr so residual lint findings can be fed VERBATIM back
    to the implementer in the bounded repair loop. Behind a seam (like head_sha)
    so no bare subprocess is reachable from a node — tests inject a fake that
    records the command and scripts (code, output). timeout_sec (keyword) is passed
    only by the prepush battery-command check. env (keyword) is passed only when CHECK_COMMANDS_WITHHELD_ENV is on; None inherits the server env (today).
    run (keyword) is passed only when AGENT_SANDBOX is on for the lint/selector-collect gates: check_sandbox.run_check bound to the workspace; None -> subprocess.run (today)."""
    import subprocess

    run = run or subprocess.run
    if timeout_sec is None:
        proc = run(cmd, cwd=cwd, check=False, capture_output=True, text=True, env=env)
    else:  # ship-prepush-battery-command-check: no input + hard limit (TimeoutExpired propagates)
        proc = run(cmd, cwd=cwd, check=False, capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=timeout_sec, env=env)
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def _default_head_path_exists(repo_ref: str, path: str) -> bool:
    """B25 HEAD-deliverable probe: does ``path`` resolve at ``repo_ref``'s HEAD?
    Read-only ``git cat-file -e HEAD:<path>`` through the git seam; ANY GitError
    (repo_ref not a git dir — e.g. a remote URL at VP time — or no such object)
    means absent → False. Behind a seam like head_sha so no bare subprocess is
    reachable from a node and tests inject a fake instead."""
    from loom.workspace.git import GitError, run_git

    try:
        run_git(["-C", repo_ref, "cat-file", "-e", f"HEAD:{path}"])
    except GitError:
        return False
    return True


def _default_run_gate2(workspace: str, contract: dict, *, run=None) -> tuple[int, str]:
    """Layer-2 second gate as a SEPARATE process (SECOND-GATE-SPEC §2): write the
    gate2 contract to a temp JSON file and invoke ``python -m loom.gate2
    <workspace> <contract-json-path>`` with the orchestrator interpreter. Returns
    ``(exit_code, report)`` — the child's stdout; a non-zero exit blocks the plan
    at ship (fail-closed). Behind a seam like import_smoke/run_lint so no bare
    subprocess is reachable from a node; the child is SPAWNED (never imported), so
    the gate shares zero code with loom.core (§3). The inner ``run`` is keyword-only
    injectable for tests (defaults to subprocess.run)."""
    import subprocess
    import sys

    run = run or subprocess.run
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
        json.dump(contract, fh)
        contract_path = fh.name
    try:
        proc = run([sys.executable, "-m", "loom.gate2", workspace, contract_path],
                   capture_output=True, text=True)
    finally:
        Path(contract_path).unlink(missing_ok=True)
    return (proc.returncode, proc.stdout)


def _default_workspace_changed(path: str, base_sha: str) -> bool:
    """unchanged-workspace decision seam: True when the build left something to deliver --
    HEAD moved off the pre-agent base (agent committed) or the tree carries a change the
    orchestrator commit would stage (same pathspec as _default_commit_workspace). Behind the
    git seam (never bare subprocess)."""
    from loom.workspace.git import run_git

    if run_git(["-C", path, "rev-parse", "HEAD"]).stdout.strip() != base_sha:
        return True
    status = run_git(["-C", path, "status", "--porcelain", "--", ".",
                      ":(exclude,glob)**/__pycache__/**", ":(exclude,glob)**/*.pyc",
                      ":(exclude).env"]).stdout.strip()
    return bool(status)


@dataclass
class GraphDeps:
    """Every seam a node may touch. Tests inject fakes for all of them; the
    real wiring lives in ``graph_main``. NO bare clock or subprocess is
    reachable from a node except through these fields."""

    plane: Any  # PlaneClientProtocol — real loom.plane.client in prod, FakePlane in tests
    engine: Any  # SQLAlchemy engine (loom.storage.make_engine)
    run_agent: Callable[..., AgentResult]  # the ONLY agent-invocation seam
    push: Callable[..., None] = _default_push
    open_pr: Callable[..., int] = ship.open_pr
    find_open_pr: Callable[..., tuple[int, str] | None] = ship.find_open_pr  # ship-adopt-open-pr lookup seam
    merge_pr: Callable[..., str] = ship.merge_pr
    wait_ci_green: Callable[..., None] = ship.wait_ci_green
    github_transport: httpx.BaseTransport | None = None
    ledger: EventLedger | None = None  # §6.1 work-failure records
    provision: Callable[..., Workspace] | None = None  # None → real isolation.provision
    teardown: Callable[[dict[str, Any]], None] | None = None  # None → skipped (logged)
    head_sha: Callable[[str], str] = _default_head_sha
    commit_workspace: Callable[[str, str], bool] = _default_commit_workspace
    commit_author: Callable[[str, str], tuple[str, str]] = _default_commit_author  # commit-adoption author seam
    integrate_local: Callable[[str, str, str], None] = _default_integrate_local
    run_lint: Callable[..., tuple[int, str]] = _default_run_lint  # B9/B52 lint seam (+ prepush battery commands, timeout_sec=)
    import_smoke: Callable[[str, str], None] = _default_import_smoke  # B28 import-smoke seam
    install_locked_env: Callable[..., tuple[int, str]] = _default_install_locked_env  # workspace-locked-env-provision installer seam
    sandbox_run: Callable[..., Any] | None = None  # AGENT_SANDBOX probe + check_sandbox.run_check subprocess seam (None -> subprocess.run)
    run_gate2: Callable[..., tuple[int, str]] = _default_run_gate2  # Layer-2 gate2 ship seam
    head_path_exists: Callable[[str, str], bool] = _default_head_path_exists  # B25 evidence seam
    workspace_changed: Callable[[str, str], bool] = _default_workspace_changed  # unchanged-workspace decision seam
    registry_lookup: Callable[[str, str], float] = default_registry_lookup  # new-dependency-minimum-age-gate registry seam (tests inject a fake)
    drift_lessons_path: Path | None = None  # drift-lesson-writer seam (None -> default ledger)
    probe_satisfied: Callable[[SatisfiedPlan], ProbeResult] | None = None  # B60 satisfied verdict-gate probe seam
    verify_park: Callable[[str], CheckResult] | None = None  # park-evidence-gate: per-run clone+verify seam (wired in graph_main)
    ship_token: Callable[[str], str] = lambda user_id: ""  # vault wiring lands with e2d
    sleep: Callable[[float], None] = _time_sleep
    monotonic: Callable[[], float] = _time_monotonic
    now: Callable[[], float] = _time_time


# ── Plane helpers — the single state-write choke point ────────────────


def _state_ids(deps: GraphDeps, project_id: str) -> dict[str, str]:
    """Gate-name → state UUID, a dict lookup over list_states — never guessed."""
    return {s.name: s.id for s in deps.plane.list_states(project_id).results}


def _pl_transition(deps: GraphDeps, project_id: str, issue_id: str,
                   from_name: str, to_name: str) -> None:
    """THE choke point for every Plane state write. transition_allowed first
    (raises on unknown states); an illegal edge raises here; then the write."""
    if not transition_allowed(from_name, to_name):
        raise IllegalTransitionError(f"{from_name!r} -> {to_name!r} on issue {issue_id}")
    ids = _state_ids(deps, project_id)
    if to_name not in ids:
        raise GraphError(f"gate state {to_name!r} not provisioned in project {project_id}")
    deps.plane.update_issue(project_id, issue_id, IssueUpdate(state=ids[to_name]))


def _issue_state_name(deps: GraphDeps, project_id: str, issue_id: str) -> str:
    issue = deps.plane.get_issue(project_id, issue_id)
    names = {s.id: s.name for s in deps.plane.list_states(project_id).results}
    if issue.state not in names:
        raise GraphError(f"issue {issue_id} carries unknown state uuid {issue.state!r}")
    return names[issue.state]


# ── §5.1-5.2 pause / resume ───────────────────────────────────────────


def _pause(deps: GraphDeps, run_id: str, project_id: str, issue_id: str,
           return_state: str, reason: str) -> None:
    """Blocked via the choke point; return_state into runs.pause_state (DB is
    the source of truth — an existing entry is PRESERVED on re-pause, so no
    Blocked→Blocked return loop); remedy as a COMMENT, never in the body."""
    current = _issue_state_name(deps, project_id, issue_id)
    _pl_transition(deps, project_id, issue_id, current, "Blocked")
    with Session(deps.engine) as session:
        run = session.get(Run, run_id)
        pause_state = dict(run.pause_state or {})
        if issue_id not in pause_state:  # preserve on re-pause (§5.2)
            pause_state[issue_id] = {
                "return_state": return_state, "reason": reason, "ts": deps.now(),
            }
            run.pause_state = pause_state
            run.updated_ts = deps.now()
            session.add(run)
            session.commit()
    deps.plane.create_comment(
        project_id, issue_id,
        f"<p><b>loom paused this issue.</b></p><p>{escape(reason)}</p>"
        f"<p>Remedy, then transition the issue out of Blocked to resume.</p>")


def _resume_issue(deps: GraphDeps, run_id: str, project_id: str, issue_id: str) -> None:
    """Blocked → recorded return_state through the choke point; the pause_state
    entry is deleted only AFTER the transition succeeds (§5.2 [V3-1])."""
    with Session(deps.engine) as session:
        run = session.get(Run, run_id)
        entry = (run.pause_state or {}).get(issue_id)
    if entry is None:
        return
    _pl_transition(deps, project_id, issue_id, "Blocked", entry["return_state"])
    with Session(deps.engine) as session:
        run = session.get(Run, run_id)
        pause_state = dict(run.pause_state or {})
        pause_state.pop(issue_id, None)
        run.pause_state = pause_state
        run.updated_ts = deps.now()
        session.add(run)
        session.commit()


# ── shared node plumbing ──────────────────────────────────────────────


def _agent(deps: GraphDeps, state: RunState, workspace: Workspace, prompt: str,
           *, model: str, role: str) -> AgentResult:
    """run_agent through the seam + ONE quota_ledger row per call (§6.2).
    role/model ride explicit caller context onto the row (never ambient state)."""
    result = deps.run_agent(workspace, prompt, model=model, sleep=deps.sleep)
    with Session(deps.engine) as session:
        record_quota(
            session, user_id=state["user_id"], run_id=state["run_id"],
            input_tokens=result.usage.input_tokens,
            input_chars=len(prompt),
            role=role, model=model,
            output_tokens=result.usage.output_tokens,
            cache_read_input_tokens=result.usage.cache_read_input_tokens,
            cache_creation_input_tokens=result.usage.cache_creation_input_tokens, now=deps.now)
    return result


def _throwaway_workspace() -> Workspace:
    """A scratch directory for VP/PM prompts that need no repo checkout."""
    return Workspace(path=Path(tempfile.mkdtemp(prefix="loom-vp-")),
                     branch="", mode="throwaway", lease_id="")


def _log(state: RunState, *messages: str) -> list[str]:
    return list(state.get("log", [])) + list(messages)


def _ensure_project(deps: GraphDeps, state: RunState) -> str:
    """Provision the run's Plane project + the gate states mapping requires."""
    from loom.plane.schemas import ProjectCreate

    program_id = state.get("program_id")
    if program_id:
        # B49: a program run's Plane project already exists (program_id IS the
        # Plane project id). SKIP create_project — the create-per-run path 409s
        # on the duplicate name (run 811a104a). Bind to program_id; gate-state
        # seeding still runs idempotently against it.
        project_id = program_id
    else:
        rid = state["run_id"][:8]
        project_id = deps.plane.create_project(
            ProjectCreate(name=f"loom run {rid}", identifier=f"R{rid}".upper()[:12])).id
    existing = {s.name for s in deps.plane.list_states(project_id).results}
    for sc in gate_state_creates():
        if sc.name not in existing:
            deps.plane.create_state(project_id, sc)
    return project_id


def _ensure_escalation_label(deps: GraphDeps, project_id: str) -> str:
    """Labels are ENTITIES referenced by UUID — a name-string 400s on the real
    CE (err-400-label-uuid.json, soak run a7722096). Find-or-create."""
    from loom.plane.schemas import LabelCreate

    for lbl in deps.plane.list_labels(project_id).results:
        if lbl.name == ESCALATION_LABEL:
            return lbl.id
    return deps.plane.create_label(project_id, LabelCreate(name=ESCALATION_LABEL)).id


def _create_escalation(deps: GraphDeps, project_id: str, question: str) -> dict[str, str]:
    """§3.1: dedicated escalation issue — ESCALATION_LABEL, question in a
    COMMENT, description EMPTY, born directly in In Review (creation is not a
    transition; the graph never widens a gate edge for it)."""
    ids = _state_ids(deps, project_id)
    issue = deps.plane.create_issue(project_id, IssueCreate(
        # description "empty" = <p></p>: the real CE 400s a bare "" with
        # "Invalid HTML passed" (captured err-400-empty-html.json, soak run 3);
        # §3.1 unedited-detection strips markup, so <p></p> still reads empty.
        name="loom VP escalation", description_html="<p></p>",
        labels=[_ensure_escalation_label(deps, project_id)], state=ids["In Review"]))
    deps.plane.create_comment(
        project_id, issue.id,
        f"<p><b>VP escalation.</b></p><p>{escape(question)}</p>"
        f"<p>Write your answer into the (empty) DESCRIPTION, then transition "
        f"this issue to Approved.</p>")
    return {"project_id": project_id, "issue_id": issue.id}


def _create_plan_issues(deps: GraphDeps, project_id: str,
                        plans: list[PlanContract]) -> dict[str, dict[str, str]]:
    refs: dict[str, dict[str, str]] = {}
    for plan in plans:
        issue = deps.plane.create_issue(project_id, IssueCreate(name=plan.title))
        _pl_transition(deps, project_id, issue.id, "Backlog", "Scoped")
        refs[plan.slug] = {"project_id": project_id, "issue_id": issue.id}
    return refs


def _append_satisfied_verdict(deps: GraphDeps, sp: SatisfiedPlan,
                              pr: ProbeResult | None, *, decision: str,
                              run_id: str) -> None:
    """loom-satisfied-verdict-ledger-row: one typed satisfied_verdict row per
    resolution branch on the durable ledger. No-op when no ledger is wired."""
    if deps.ledger is None:
        return
    deps.ledger.append(
        kind="satisfied_verdict", run_id=run_id, plan_slug=sp.slug,
        detail=SatisfiedVerdict(
            run_id=run_id, slug=sp.slug,
            probe_constructed=pr is not None,
            probe_verdict=pr.verdict if pr is not None else None,
            scenario_id_or_none=(
                pr.evidence.scenario_id
                if pr is not None and pr.evidence is not None else None),
            battery_dir_resolved=pr.battery_dir_resolved if pr is not None else False,
            has_use_cases=pr.has_use_cases if pr is not None else False,
            decision=decision).model_dump())


def _resolve_satisfied(deps: GraphDeps, project_id: str, sp: SatisfiedPlan,
                       *, run_id: str) -> None:
    """B25/B60: an already-done plan. 'Satisfied' is a POSITIVE, zero-artifact
    claim (vacuously green under artifact gates, TRAPS.md), so it passes through
    the scenario probe FIRST. verdict=="red" REFUSES the verdict: Scoped→Blocked
    with the scenario evidence + a WORK-class failure record, never terminally
    Done. verdict=="green": Scoped→Done as before. "unmapped" (or no probe seam
    wired): Scoped→Done + one typed satisfied_unverified ledger row (visible
    debt). Issue born in Backlog; NO worktree ever provisioned."""
    issue = deps.plane.create_issue(project_id, IssueCreate(name=sp.slug))
    _pl_transition(deps, project_id, issue.id, "Backlog", "Scoped")
    pr = deps.probe_satisfied(sp) if deps.probe_satisfied is not None else None
    # "red" = mapped scenario failed; "refusal" = use_cases declared + battery
    # present but the issue maps to nothing (broken mapping, #251). Both REFUSE —
    # a probe verdict outside the known vocabulary must never fall through to
    # Done (the "refusal" value did exactly that before this branch widened).
    if pr is not None and pr.verdict in ("red", "refusal"):
        _pl_transition(deps, project_id, issue.id, "Scoped", "Blocked")
        deps.plane.create_comment(
            project_id, issue.id,
            "<p><b>loom: satisfied verdict REFUSED — scenario probe RED.</b></p>"
            f"<p>{escape(sp.satisfied_reason)}</p>")
        if deps.ledger is not None:
            deps.ledger.record_failure(
                failure_class="work", run_id=run_id, plan_slug=sp.slug,
                detail={"reason": "satisfied_refused_red",
                        "scenario_evidence":
                            pr.evidence.model_dump() if pr.evidence is not None else None})
        _append_satisfied_verdict(deps, sp, pr, decision="refused", run_id=run_id)
        return
    _pl_transition(deps, project_id, issue.id, "Scoped", "Done")
    deps.plane.create_comment(
        project_id, issue.id,
        f"<p><b>loom: already satisfied at HEAD.</b></p><p>{escape(sp.satisfied_reason)}</p>")
    if (pr is None or pr.verdict == "unmapped") and deps.ledger is not None:
        deps.ledger.append(
            kind="satisfied_unverified", run_id=run_id, plan_slug=sp.slug,
            detail=SatisfiedUnverified(slug=sp.slug).model_dump())
    if pr is None:
        decision = "not_constructed"
    elif pr.verdict == "unmapped":
        decision = "unmapped"
    else:
        decision = "passed"
    _append_satisfied_verdict(deps, sp, pr, decision=decision, run_id=run_id)


@dataclass(frozen=True)
class _RoutedPark:
    """park-refusal-routes-to-build: _resolve_parked's CONTRADICTED outcome — a
    synthesized buildable PlanContract plus its already-created Scoped issue ref,
    merged into plan_contracts/plane_refs by _roadmap_delta so the refused park
    re-enters provisioning/execute exactly like a normal plan."""

    plan: PlanContract
    ref: dict[str, str]


def _verify_park(deps: GraphDeps, project_id: str, issue_id: str, pp: ParkedPlan,
                 *, run_id: str) -> CheckResult | None:
    """park-verify-transport-env-wiring: run the park-claim verifier (deps.verify_park)
    under the §6.1 ENVIRONMENT disposition for a broken CHECK environment. A
    ParkCheckoutTransportError means the verifier's OWN clone died on transport, so the
    parked plan did nothing wrong (runs aed02376/afe4d4ba mis-blamed it 'work'). Bounded
    retry (config().park_verify_max_attempts) with an injectable deps.sleep cooldown; on
    exhaustion record an ENVIRONMENT ledger row attributed to the check, pause the issue
    with an operator remedy, and raise ResourceUnavailableError so graph_main HOLDs the
    run (resource_paused) — never a work FailureRecord, never quarantine. Returns None
    (pre-gate behavior) when verify_park is unwired; a RUN verdict is returned unchanged,
    so the CONTRADICTED/CONFIRMED/NO_CLAIM paths downstream are byte-identical."""
    if deps.verify_park is None:
        return None
    attempts = config().park_verify_max_attempts
    cooldown = config().park_verify_retry_cooldown_sec
    for attempt in range(1, attempts + 1):
        try:
            return deps.verify_park(pp.blocked_reason)
        except WorkspaceUnresolvedError as exc:
            if deps.ledger is not None:
                deps.ledger.append(
                    kind="park_verify_environment", run_id=run_id, plan_slug=pp.slug,
                    detail={"failure_class": "environment", "attempts": attempt,
                            "attributed_to": "park-verify-check",
                            "reason": "workspace_unresolved", "error": str(exc)})
            _pause(deps, run_id, project_id, issue_id, return_state="Scoped",
                   reason=f"environment failure verifying park claim "
                          f"(workspace unresolved): {exc}")
            raise ResourceUnavailableError("park-verify", str(exc)) from exc
        except ParkCheckoutTransportError as exc:
            if attempt < attempts:
                deps.sleep(cooldown)
                continue
            if deps.ledger is not None:
                deps.ledger.append(
                    kind="park_verify_environment", run_id=run_id, plan_slug=pp.slug,
                    detail={"failure_class": "environment", "attempts": attempts,
                            "attributed_to": "park-verify-check", "error": str(exc)})
            _pause(deps, run_id, project_id, issue_id, return_state="Scoped",
                   reason=f"environment failure verifying park claim (transport down): {exc}")
            raise ResourceUnavailableError("park-verify", str(exc)) from exc
    return None


def _resolve_parked(deps: GraphDeps, project_id: str, pp: ParkedPlan,
                    *, run_id: str) -> _RoutedPark | dict[str, str] | None:
    """B25 + park-evidence-gate: issue born in Backlog → Scoped via the choke
    point. BEFORE the park stands the park-claim verifier (loom/park_verify.py)
    runs its machine-checkable claim against the run's OWN clone (deps.verify_park,
    wired per-run in graph_main; None on ad-hoc/unwired runs keeps pre-gate
    behavior). CONTRADICTED → park REFUSED: no Blocked transition, the issue is
    routed to build (left Scoped) as a synthesized PlanContract (returned via
    _RoutedPark, merged into plan_contracts by _roadmap_delta) carrying the
    refutation in a typed park_refusal field; a typed park_refused row
    (routed_to_build=True) records the check command+output. Excluded from
    state.parked (earns no done-gate evidence — closes run-1787895a). CONFIRMED → park stands with the check output
    attached (+park_verified row); NO_CLAIM → park stands +park_unverified debt
    row. Implementer NEVER invoked; no requeue/retry (that is B26)."""
    issue = deps.plane.create_issue(project_id, IssueCreate(name=pp.slug))
    _pl_transition(deps, project_id, issue.id, "Backlog", "Scoped")
    cr = _verify_park(deps, project_id, issue.id, pp, run_id=run_id)
    if cr is not None and cr.verdict == Verdict.CONTRADICTED:
        deps.plane.create_comment(
            project_id, issue.id,
            f"<p><b>loom: park REFUSED — claim contradicted at HEAD.</b></p>"
            f"<p>{escape(pp.blocked_reason)}</p>")
        if deps.ledger is not None:
            deps.ledger.append(
                kind="park_refused", run_id=run_id, plan_slug=pp.slug,
                detail=ParkCheckEvidence(
                    slug=pp.slug, blocked_reason=pp.blocked_reason,
                    verdict=cr.verdict.value, check_command=cr.command,
                    check_output=cr.output, routed_to_build=True).model_dump())
        # park-refusal-routes-to-build: the issue is left Scoped and re-enters the
        # normal build path as a synthesized PlanContract carrying the refutation
        # in a TYPED park_refusal field so the implementer sees why the excuse was
        # rejected. No second VP hop; no requeue loop (that is B26).
        routed = PlanContract(
            slug=pp.slug, title=pp.slug,
            objective=(f"This plan was parked claiming: {pp.blocked_reason}. "
                       "The claim was refuted against HEAD (see park_refusal). "
                       "Implement the plan."),
            allowed_files=[],
            park_refusal=ParkRefusal(
                blocked_reason=pp.blocked_reason,
                check_command=cr.command, check_output=cr.output))
        return _RoutedPark(plan=routed,
                           ref={"project_id": project_id, "issue_id": issue.id})
    _pl_transition(deps, project_id, issue.id, "Scoped", "Blocked")
    deps.plane.create_comment(
        project_id, issue.id,
        f"<p><b>loom: parked (blocked).</b></p><p>{escape(pp.blocked_reason)}</p>")
    record: dict[str, Any] = {"project_id": project_id, "issue_id": issue.id,
                               "blocked_reason": pp.blocked_reason}
    if cr is not None and cr.verdict == Verdict.CONFIRMED:
        record["check_command"] = cr.command
        record["check_output"] = cr.output
        if deps.ledger is not None:
            deps.ledger.append(
                kind="park_verified", run_id=run_id, plan_slug=pp.slug,
                detail=ParkCheckEvidence(
                    slug=pp.slug, blocked_reason=pp.blocked_reason,
                    verdict=cr.verdict.value, check_command=cr.command,
                    check_output=cr.output).model_dump())
    elif cr is not None and cr.verdict == Verdict.NO_CLAIM and deps.ledger is not None:
        deps.ledger.append(
            kind="park_unverified", run_id=run_id, plan_slug=pp.slug,
            detail=ParkCheckEvidence(
                slug=pp.slug, blocked_reason=pp.blocked_reason,
                verdict=cr.verdict.value).model_dump())
    return record


def _strip_fences(text: str) -> str:
    """V2 cli_runner ancestry: real models wrap JSON in markdown fences."""
    t = text.strip()
    if t.startswith("```"):
        first_nl = t.find("\n")
        t = t[first_nl + 1:] if first_nl != -1 else t
        if t.rstrip().endswith("```"):
            t = t.rstrip()[:-3]
    return t.strip()


def _parse_roadmap(result: AgentResult) -> RoadmapContract:
    if result.is_error:
        raise ContractError(f"vp agent returned is_error: {result.text[:200]}")
    stripped = _strip_fences(result.text)
    try:
        return RoadmapContract.model_validate_json(stripped)
    except ValidationError as e:
        # b41: one deterministic balanced-JSON repair (prose-prefixed / EOF-truncated)
        # BEFORE any parse-failure disposition; genuinely unrepairable output still
        # raises ContractError so the VP retry/escalation path stays authoritative.
        repaired = extract_balanced_json(stripped)
        if repaired is not None and repaired != stripped:
            try:
                return RoadmapContract.model_validate_json(repaired)
            except ValidationError:
                pass
        raise ContractError(f"vp output failed RoadmapContract validation: {e}") from e


def _roadmap_delta(deps: GraphDeps, state: RunState, project_id: str,
                   roadmap: RoadmapContract) -> dict[str, Any]:
    # B25: partition the union. ONLY real PlanContracts reach plan_contracts, so
    # schedule/execute/ship see EXACTLY the pre-B25 set and a plain-PlanContract
    # roadmap flows byte-identically. Satisfied/parked variants resolve here and
    # never enter the wave machinery.
    real = [p for p in roadmap.plans if isinstance(p, PlanContract)]
    satisfied = [p for p in roadmap.plans if isinstance(p, SatisfiedPlan)]
    parked = [p for p in roadmap.plans if isinstance(p, ParkedPlan)]
    refs = _create_plan_issues(deps, project_id, real)
    for sp in satisfied:
        _resolve_satisfied(deps, project_id, sp, run_id=state["run_id"])
    parked_record: dict[str, Any] = {}
    routed: list[PlanContract] = []
    for pp in parked:
        rec = _resolve_parked(deps, project_id, pp, run_id=state["run_id"])
        if isinstance(rec, _RoutedPark):
            routed.append(rec.plan)          # refused park re-enters the build path
            refs[rec.plan.slug] = rec.ref
        elif rec is not None:
            parked_record[pp.slug] = rec
    build_plans = real + routed
    return {
        "project_id": project_id,
        "roadmap": roadmap.model_dump(),
        "plan_contracts": {p.slug: p.model_dump() for p in build_plans},
        "plane_refs": refs,
        "parked": parked_record,
        "escalation_ref": None,
        "log": _log(state, f"vp roadmap: {len(roadmap.plans)} plan(s)",
                    *(f"satisfied {p.slug}" for p in satisfied),
                    *(f"parked {p.slug}" for p in parked),
                    *(f"routed-to-build {p.slug}" for p in routed)),
    }


# ── §3 nodes ──────────────────────────────────────────────────────────


def _head_evidence_block(deps: GraphDeps, state: RunState) -> str:
    """B25 INFORMATION-ONLY evidence for the VP prompt: for each file-like path
    named in the need, whether it resolves at the target repo's HEAD. Advisory
    only — existence at HEAD is NOT satisfaction (allowed_files routinely name
    existing files being edited); a plan is satisfied solely when the VP emits a
    SatisfiedPlan. Deterministic: sorted+deduped matches; when the need names no
    path the block still renders and the git seam is never called."""
    paths = sorted(set(_HEAD_PATH_RE.findall(state["need"])))
    header = ("HEAD DELIVERABLE EVIDENCE (information only — existence at HEAD is "
              "NOT satisfaction; mark a plan done ONLY by emitting a SatisfiedPlan):")
    if not paths:
        return f"{header}\n(no concrete file paths named in the need)"
    lines = [f"- {p}: {'present' if deps.head_path_exists(state['repo_url'], p) else 'absent'}"
             for p in paths]
    return header + "\n" + "\n".join(lines)


_RUN_CONSTRAINTS_SUBJECT = "every plan in the RoadmapContract"


def _run_repo_constraints_block(deps: GraphDeps, state: RunState) -> str:
    """run-contract-standing-constraints: the run repo's standing constraints rendered by the
    planner's constraints_block ('' when off / none on record / unusable). Same reader + file
    as the program planner, keyed by the run's typed repo_url (exact equality; == the brief's
    config_answers['repo'] for program runs). Unusable -> one typed skipped event; none on
    record -> silent; applied -> one typed applied event."""
    if not config().run_contract_repo_constraints:
        return ""
    repo = state.get("repo_url", "").strip()
    read = (read_repo_constraints(
                repo, Path(config().graph_checkpoint_path).parent / REPO_CONSTRAINTS_FILE)
            if repo else RepoConstraintsRead(skip_reason="run_has_no_repo"))
    if read.skip_reason is not None:
        if deps.ledger is not None:
            deps.ledger.append(kind=event_run_contract_repo_constraints_skipped,
                               run_id=state.get("run_id", ""),
                               detail={"reason": read.skip_reason, "repo": read.repo})
        return ""
    if not read.constraints:
        return ""
    if deps.ledger is not None:
        deps.ledger.append(kind=event_run_contract_repo_constraints_applied,
                           run_id=state.get("run_id", ""),
                           detail={"repo": read.repo, "count": len(read.constraints)})
    return constraints_block(read.repo, read.constraints, subject=_RUN_CONSTRAINTS_SUBJECT)


def _vp(deps: GraphDeps, state: RunState) -> dict[str, Any]:
    """Roadmap from need. The agent call runs BEFORE any Plane write, so a
    resource failure here is a DB-only pause with zero issues (E13-at-vp)."""
    schema_block = json.dumps(RoadmapContract.model_json_schema(), indent=2)
    vctx = build_vp_context(state["need"], [], [], budget=config().ctx_budget_vp)
    constraints = _run_repo_constraints_block(deps, state)
    result = _agent(deps, state, _throwaway_workspace(),
                    f"Produce a RoadmapContract for this need:\n{vctx.text}\n\n"
                    f"{_head_evidence_block(deps, state)}{constraints}\n\n"
                    f"{SIMPLE_CODE_RULES}\n\n"
                    f"OUTPUT FORMAT — respond with ONLY a JSON object valid against "
                    f"this schema, no markdown fences, no prose:\n{schema_block}",
                    model=config().vp_model, role="vp")
    project_id = state.get("project_id") or _ensure_project(deps, state)
    try:
        roadmap = _parse_roadmap(result)
    except ContractError as first_err:
        # V2 doctrine: ONE validation retry carrying the exact error before any
        # escalation — real transports wrap/imperfect JSON on the first try.
        retry = _agent(deps, state, _throwaway_workspace(),
                       f"Your previous response failed validation:\n{first_err}\n"
                       f"Respond again with ONLY a JSON object valid against this "
                       f"schema (no fences, no prose) for this need:\n{state['need']}{constraints}\n"
                       f"{SIMPLE_CODE_RULES}\n"
                       f"SCHEMA:\n{schema_block}",
                       model=config().vp_model, role="vp")
        try:
            roadmap = _parse_roadmap(retry)
        except ContractError as e:
            esc = _create_escalation(deps, project_id, str(e))
            return {"project_id": project_id, "escalation_ref": esc,
                    "vp_escalation": {"question": str(e)},
                    "log": _log(state, f"vp escalated after retry: {e}")}
    return _roadmap_delta(deps, state, project_id, roadmap)


def _user_gate(deps: GraphDeps, state: RunState) -> dict[str, Any]:
    """§3.1 escalation gate. Interrupts; on resume reads the DESCRIPTION —
    'unedited' is exact emptiness (after markup strip). Still empty → reminder
    comment + re-block + interrupt again; filled → carry the answer forward."""
    ref = state["escalation_ref"]
    project_id, issue_id = ref["project_id"], ref["issue_id"]
    payload = {"kind": "escalation", "issue_id": issue_id}
    interrupt(payload)
    while True:
        issue = deps.plane.get_issue(project_id, issue_id)
        answer = _TAG_RE.sub("", issue.description_html).strip()
        if answer:
            question = (state.get("vp_escalation") or {}).get("question", "")
            return {"vp_escalation": {"question": question, "answer": answer},
                    "log": _log(state, "escalation answered")}
        deps.plane.create_comment(
            project_id, issue_id,
            "<p>Reminder: the DESCRIPTION is still empty. Write the answer "
            "there, then transition the issue to Approved.</p>")
        current = _issue_state_name(deps, project_id, issue_id)
        _pl_transition(deps, project_id, issue_id, current, "Blocked")
        interrupt(payload)


def _vp_retry(deps: GraphDeps, state: RunState) -> dict[str, Any]:
    """Re-run the VP with the operator's answer; loop to the gate on another
    invalid roadmap (same escalation issue: new question, description reset)."""
    answer = (state.get("vp_escalation") or {}).get("answer", "")
    result = _agent(
        deps, state, _throwaway_workspace(),
        f"Produce a RoadmapContract JSON for this need:\n{state['need']}\n"
        f"Operator guidance:\n{answer}{_run_repo_constraints_block(deps, state)}\n\n"
        f"{SIMPLE_CODE_RULES}",
        model=config().vp_model, role="vp")
    project_id = state["project_id"]
    try:
        roadmap = _parse_roadmap(result)
    except ContractError as e:
        ref = state["escalation_ref"]
        deps.plane.create_comment(
            ref["project_id"], ref["issue_id"],
            f"<p><b>VP escalation (again).</b></p><p>{escape(str(e))}</p>")
        deps.plane.update_issue(ref["project_id"], ref["issue_id"],
                                IssueUpdate(description_html=""))
        current = _issue_state_name(deps, ref["project_id"], ref["issue_id"])
        _pl_transition(deps, ref["project_id"], ref["issue_id"], current, "Blocked")
        return {"vp_escalation": {"question": str(e)},
                "log": _log(state, f"vp retry escalated: {e}")}
    return _roadmap_delta(deps, state, project_id, roadmap)


def _preflight(deps: GraphDeps, state: RunState) -> dict[str, Any]:
    """Repo shape check — validate_repo_url is the loud typed gate (ssh and
    foreign hosts refused; deeper credential probes land with e2d)."""
    ship.validate_repo_url(state["repo_url"])
    return {"log": _log(state, "preflight ok")}


def _pm_contracts(deps: GraphDeps, state: RunState) -> dict[str, Any]:
    """Embed each plan contract into its issue body; Scoped → Planned.
    (Cycle 'wave-N' bookkeeping deferred: the client seam has no cycle surface.)"""
    for slug, plan_dict in state["plan_contracts"].items():
        plan = PlanContract.model_validate(plan_dict)
        ref = state["plane_refs"][slug]
        body = plan_to_issue(plan).description_html
        deps.plane.update_issue(ref["project_id"], ref["issue_id"],
                                IssueUpdate(description_html=body))
        _pl_transition(deps, ref["project_id"], ref["issue_id"], "Scoped", "Planned")
    return {"log": _log(state, "contracts embedded")}


def _derive_wiring_consumers(plans: list[PlanContract]) -> dict[str, list[WiringConsumer]]:
    """derive-wiring-consumers-from-dag-edges (PURE, no I/O): for each plan with ≥1
    downstream plan (another plan lists it in depends_on — its outgoing DAG edges),
    return WiringConsumer(symbol=<new production module>, inventory_tag=<downstream
    slug>) entries: one per (non-test .py allowed_file × downstream slug), enumerating
    ALL downstream (never just the first). Entries already on the plan are skipped.
    Plans with NO downstream get none — only a REAL downstream excuses (#421 guard)."""
    downstream: dict[str, list[str]] = {p.slug: [] for p in plans}
    for q in plans:
        for dep in q.depends_on:
            if dep in downstream:
                downstream[dep].append(q.slug)
    derived: dict[str, list[WiringConsumer]] = {}
    for p in plans:
        ds = sorted(set(downstream[p.slug]))
        if not ds:
            continue
        mods = sorted(
            f for f in p.allowed_files
            if f.endswith(".py") and "tests" not in Path(f).parts
            and not Path(f).name.startswith("test_"))
        existing = {(c.symbol, c.inventory_tag) for c in p.wiring_consumers}
        entries = [WiringConsumer(symbol=m, inventory_tag=d)
                   for m in mods for d in ds if (m, d) not in existing]
        if entries:
            derived[p.slug] = entries
    return derived


def _derive_program_downstream_consumers(
    plans: list[PlanContract], program_nodes: frozenset[str],
) -> dict[str, list[WiringConsumer]]:
    """derive-declarations-from-program-downstream (PURE, no I/O): when a run carries
    typed downstream PROGRAM nodes on its RunBrief, emit one
    WiringConsumer(symbol=<new production module>, inventory_tag=<downstream node id>)
    per (non-test .py allowed_file x downstream node) for EVERY plan -- so a single-plan
    foundation node with NO intra-run plan dependency is still excused by the wave
    wiring gate. Entries already on the plan are skipped (#421 no-dup guard). Empty
    program_nodes -> {} (ad-hoc / leaf runs stay byte-identical)."""
    if not program_nodes:
        return {}
    nodes = sorted(program_nodes)
    derived: dict[str, list[WiringConsumer]] = {}
    for p in plans:
        mods = sorted(
            f for f in p.allowed_files
            if f.endswith(".py") and "tests" not in Path(f).parts
            and not Path(f).name.startswith("test_"))
        existing = {(c.symbol, c.inventory_tag) for c in p.wiring_consumers}
        entries = [WiringConsumer(symbol=m, inventory_tag=d)
                   for m in mods for d in nodes if (m, d) not in existing]
        if entries:
            derived[p.slug] = entries
    return derived


def _census_divergence(
    plans: list[PlanContract], census_raw: list[Any],
) -> tuple[list[str], list[str]] | None:
    """run-contract-census-divergence-event (PURE, no I/O): compare the run's contract
    file list (each plan's allowed_files UNION its WRITE-mode file_census -- the gate2
    boundary set) with the node census it received (WRITE-mode paths of
    RunBrief.declared_file_census). Both sides are normalized by normalize_frozen_path and
    compared by exact set arithmetic. Returns (added_files, dropped_files), sorted, or None
    when the sets are equal or the census is empty (a node with no census row is already
    recorded at launch by run_brief_constraints_undeclared)."""
    census = {normalize_frozen_path(p) for p in census_write_paths(
        [FileCensusEntry.model_validate(e) for e in census_raw])} - {""}
    if not census:
        return None
    contract = {normalize_frozen_path(p) for plan in plans
                for p in [*plan.allowed_files, *census_write_paths(plan.file_census)]} - {""}
    if contract == census:
        return None
    return sorted(contract - census), sorted(census - contract)


def _seed_contract_from_census(
    plans: list[PlanContract], census_raw: list[Any], boundaries_raw: list[Any],
) -> dict[str, dict[str, list[str]]]:
    """run-contract-seeded-from-node-census (mutates plans in place, no I/O): union every
    plan's allowed_files with the normalized WRITE-mode paths of the RunBrief node census
    (read-or-exists entries are never write grants) and carry declared_boundaries verbatim
    onto each plan. A census path the plan forbids is NOT added (allowed ∩ forbidden must stay
    empty) and is reported in forbidden_conflicts. Returns {slug: {added_files, boundaries,
    forbidden_conflicts}} for each plan that changed or conflicted; {} when census and
    boundaries are both empty."""
    census = normalize_frozen_files(census_write_paths(
        [FileCensusEntry.model_validate(e) for e in census_raw]))
    boundaries = [str(b) for b in boundaries_raw if str(b)]
    if not census and not boundaries:
        return {}
    seeded: dict[str, dict[str, list[str]]] = {}
    for plan in plans:
        allowed = {normalize_frozen_path(f) for f in plan.allowed_files}
        forbidden = {normalize_frozen_path(f) for f in plan.forbidden_files}
        conflicts = [p for p in census if p in forbidden]
        added = [p for p in census if p not in allowed and p not in forbidden]
        new_bounds = [b for b in boundaries if b not in plan.declared_boundaries]
        if not (added or new_bounds or conflicts):
            continue
        plan.allowed_files = [*plan.allowed_files, *added]
        plan.declared_boundaries = [*plan.declared_boundaries, *new_bounds]
        seeded[plan.slug] = {"added_files": added, "boundaries": new_bounds,
                             "forbidden_conflicts": conflicts}
    return seeded


def _schedule(deps: GraphDeps, state: RunState) -> dict[str, Any]:
    """Waves via parallel_eligible (pure set arithmetic): allowed_files overlap
    or a dependency edge forces serial (E2); zero plans → END (E1)."""
    plans = [PlanContract.model_validate(d) for d in state.get("plan_contracts", {}).values()]
    if not plans:
        return {"waves": [], "wave_index": 0, "log": _log(state, "empty roadmap")}
    # run-contract-seeded-from-node-census (dark): seed every plan from the node's declared
    # census + boundaries before wave grouping. Switch off -> no call -> byte-identical.
    seeded: dict[str, dict[str, list[str]]] = {}
    if config().run_contract_seed_from_census:
        brief = state.get("brief") or {}
        seeded = _seed_contract_from_census(
            plans, brief.get("declared_file_census", []),
            brief.get("declared_boundaries", []))
    waves: list[list[str]] = []
    scheduled: set[str] = set()
    current: list[PlanContract] = []
    for plan in plans:
        fits = (all(parallel_eligible(plan, other) for other in current)
                and all(dep in scheduled for dep in plan.depends_on))
        if current and not fits:
            waves.append([p.slug for p in current])
            scheduled.update(p.slug for p in current)
            current = []
        current.append(plan)
    waves.append([p.slug for p in current])
    # derive-wiring-consumers-from-dag-edges: in a PROGRAM run feed the wave wiring
    # gate correct declarations derived from the run's own DAG (depends_on edges) so a
    # foundation plan's new-module orphans are excused by REAL downstream consumers.
    # Non-program runs (no program_id) are byte-identical.
    plan_contracts = dict(state.get("plan_contracts", {}))
    for slug, detail in seeded.items():
        plan_contracts[slug] = next(p for p in plans if p.slug == slug).model_dump()
        if deps.ledger is not None:
            deps.ledger.append(
                kind=event_run_contract_seeded_from_census, run_id=state["run_id"],
                plan_slug=slug, detail={"program_id": state.get("program_id") or "", **detail})
    if state.get("program_id"):
        for slug, consumers in _derive_wiring_consumers(plans).items():
            plan = next(p for p in plans if p.slug == slug)
            plan.wiring_consumers = [*plan.wiring_consumers, *consumers]
            plan_contracts[slug] = plan.model_dump()
            if deps.ledger is not None:
                deps.ledger.append(
                    kind=event_wiring_consumers_derived_from_dag,
                    run_id=state["run_id"], plan_slug=slug,
                    detail={"program_id": state["program_id"],
                            "modules": sorted({c.symbol for c in consumers}),
                            "downstream": sorted({c.inventory_tag for c in consumers})})
    # derive-declarations-from-program-downstream: a SINGLE-PLAN foundation node has no
    # intra-run downstream, so ALSO derive declarations from the run's typed downstream
    # PROGRAM nodes (RunBrief.program_downstream). Non-program run or empty
    # program_downstream -> no entries -> byte-identical to before.
    if state.get("program_id"):
        program_nodes = frozenset(
            n.get("node_id")
            for n in (state.get("brief") or {}).get("program_downstream", [])
            if n.get("node_id"))
        for slug, consumers in _derive_program_downstream_consumers(
                plans, program_nodes).items():
            plan = next(p for p in plans if p.slug == slug)
            plan.wiring_consumers = [*plan.wiring_consumers, *consumers]
            plan_contracts[slug] = plan.model_dump()
            if deps.ledger is not None:
                deps.ledger.append(
                    kind=event_wiring_consumers_derived_from_program_downstream,
                    run_id=state["run_id"], plan_slug=slug,
                    detail={"program_id": state["program_id"],
                            "modules": sorted({c.symbol for c in consumers}),
                            "downstream": sorted({c.inventory_tag for c in consumers})})
    # run-contract-census-divergence-event: observation only. Emit one typed event when the
    # run's contract file list differs (as a set) from the node census on its RunBrief.
    # _schedule runs once per run (pm_refine loops to wave_execute, never back here).
    divergence = _census_divergence(
        plans, (state.get("brief") or {}).get("declared_file_census", []))
    if divergence is not None and deps.ledger is not None:
        added, dropped = divergence
        deps.ledger.append(
            kind=event_run_contract_census_diverged, run_id=state["run_id"],
            detail={"program_id": state.get("program_id") or "",
                    "plan_slugs": sorted(p.slug for p in plans),
                    "added_files": added, "dropped_files": dropped})
    return {"waves": waves, "wave_index": 0, "task_results": {}, "commit_shas": {},
            "worktree_paths": {}, "drift_reports": {}, "approvals": {},
            "shipped": [], "failed_plans": [], "plan_contracts": plan_contracts,
            "log": _log(state, f"scheduled {len(waves)} wave(s): {waves}")}


_ENV_INSTALL_SANDBOX_LABEL = "workspace_env_install"
_IMPORT_SMOKE_SANDBOX_LABEL = "import_smoke"


def _sandbox_check_run(deps: GraphDeps, state: RunState, slug: str, ws_path: str,
                       label: str) -> Callable[..., Any]:
    """sandboxed-env-install-and-import-check (DARK, AGENT_SANDBOX): probe the runtime+image
    ONCE (missing -> typed agent_sandbox_unavailable + AgentSandboxUnavailableError hold,
    never a host run), then return check_sandbox.run_check bound to the workspace: the SAME
    token-free per-call container route run_declared_command and the lock resync use. Events
    go to the run ledger."""
    import subprocess

    cfg = config()
    run = deps.sandbox_run or subprocess.run

    def _emit(kind: str, detail: dict[str, Any]) -> None:
        if deps.ledger is not None:
            deps.ledger.append(kind=kind, run_id=state["run_id"], plan_slug=slug, detail=detail)

    _probe_sandbox(cfg, run, _emit)
    return partial(run_check, checkout=ws_path, label=label, cfg=cfg, run=run, emit=_emit)


_GATE_PREFLIGHT_STAGE = "workspace_gate_preflight"


def _sandbox_gate_preflight(deps: GraphDeps, state: RunState) -> None:
    """sandbox-workspace-gate-preflight-hold (DARK, AGENT_SANDBOX): ONE _probe_sandbox per
    wave, before any plan is transitioned, provisioned or gated. Runtime/image missing -> the
    existing typed agent_sandbox_unavailable (detail stage=workspace_gate_preflight) and
    AgentSandboxUnavailableError, which graph_main holds as resource_paused (environment);
    never a host fallback, never a work failure. Off -> no probe, no event."""
    if not config().agent_sandbox:
        return
    import subprocess

    run = deps.sandbox_run or subprocess.run

    def _emit(kind: str, detail: dict[str, Any]) -> None:
        if deps.ledger is not None:
            deps.ledger.append(kind=kind, run_id=state["run_id"],
                               detail={**detail, "stage": _GATE_PREFLIGHT_STAGE})

    _probe_sandbox(config(), run, _emit)


def _install_runner(deps: GraphDeps, state: RunState,
                    slug: str) -> Callable[[str], tuple[int, str]]:
    """The installer provision_locked_env gets. AGENT_SANDBOX off -> deps.install_locked_env
    itself (call byte-identical). On -> the same seam with run= routed through
    _sandbox_check_run (label workspace_env_install)."""
    if not config().agent_sandbox:
        return deps.install_locked_env

    def _install(ws_path: str) -> tuple[int, str]:
        return deps.install_locked_env(ws_path, run=_sandbox_check_run(
            deps, state, slug, ws_path, _ENV_INSTALL_SANDBOX_LABEL))

    return _install


def _provision_ws(deps: GraphDeps, state: RunState, slug: str) -> Workspace:
    try:
        if deps.provision is not None:
            ws = deps.provision(repo_url=state["repo_url"], user_id=state["user_id"],
                                run_id=state["run_id"], slug=slug)
        else:
            # Private https origins need the user's token on the READ path too (clone/
            # fetch), through the SAME askpass mechanism as ship.push — never argv or
            # URL embedding. Tokenless https stays anonymous (public repos).
            auth_env = None
            if not state["repo_url"].startswith("/"):
                token = deps.ship_token(state["user_id"])
                if token:
                    auth_env = ship.askpass_env(token)
            ws = _real_provision(
                state["repo_url"], home=config().loom_home, user_id=state["user_id"],
                run_id=state["run_id"], slug=slug, isolation=config().isolation,
                auth_env=auth_env,
                now=deps.now, sleep=deps.sleep, monotonic=deps.monotonic)
    except Exception as exc:
        # work is the ENVIRONMENT's fault by STAGE (never the change's); the terminal
        # handler reads exc.stage. GitError already classifies environment; this also
        # catches the NON-GitError provisioning death f7ff6f26 mis-stamped 'work'.
        raise ProvisioningStageError("provision", exc) from exc
    # workspace-locked-env-provision: outside the provisioning try — an env
    # install failure is a typed ENVIRONMENT event inside provision_locked_env, never a
    # ProvisioningStageError and never a work failure; the checks keep their skip.
    provision_locked_env(
        str(ws.path), install=_install_runner(deps, state, slug), ledger=deps.ledger,
        run_id=state["run_id"], plan_slug=slug)
    return ws


def _note_commit_adoption(deps: GraphDeps, state: RunState, slug: str, ws_path: str,
                          committed: bool, prior_sha: str, *, stage: str) -> str | None:
    """commit-adoption-typed-event: when the commit seam made NO commit but HEAD moved off
    `prior_sha`, an agent committed the work and loom adopts that HEAD — emit exactly one
    commit_adopted carrying the sha and git's recorded author. A loom-made commit emits
    nothing. Run identity comes from the explicit `state`, never ambient context. Returns
    the adopted HEAD sha (None when loom committed or HEAD did not move) so callers hand on
    the adopted head."""
    if committed:
        return None
    head = deps.head_sha(ws_path)
    if head == prior_sha:
        return None
    if deps.ledger is not None:
        name, email = deps.commit_author(ws_path, head)
        deps.ledger.append(kind=event_commit_adopted, run_id=state["run_id"], plan_slug=slug,
                           detail={"sha": head, "author_name": name, "author_email": email,
                                   "prior_sha": prior_sha, "stage": stage})
    return head


def _repair_head_refusal(deps: GraphDeps, state: RunState, ws_path: str, plan: PlanContract,
                         slug: str, *, prior_sha: str, new_sha: str | None,
                         stage: str) -> repair_head_guard.RepairHeadRefusal | None:
    """repair-head-boundary-guard (DARK, REPAIR_HEAD_GUARD): when on and a repair step hands
    on a head different from `prior_sha`, require descent from `prior_sha` and re-run the
    boundary (forbidden / allowed scope, base..head, the gate2 allowed set) on it. A refusal
    emits ONE repair_head_guard_refused; off or an unchanged head == no call, no event."""
    if not config().repair_head_guard or not new_sha or new_sha == prior_sha:
        return None
    from loom.workspace.git import run_git

    allowed = list(dict.fromkeys([*plan.allowed_files, *census_write_paths(plan.file_census)]))
    refusal = repair_head_guard.check_repair_head(
        ws_path, base_sha=state.get("base_shas", {}).get(slug, ""), prior_sha=prior_sha,
        new_sha=new_sha, allowed_files=allowed, forbidden_files=list(plan.forbidden_files),
        run_git=run_git)
    if refusal is not None and deps.ledger is not None:
        deps.ledger.append(kind=event_repair_head_guard_refused, run_id=state["run_id"],
                           plan_slug=slug,
                           detail={"reason": refusal.reason, "stage": stage,
                                   "prior_sha": prior_sha, "new_sha": new_sha,
                                   "paths": list(refusal.paths), "detail": refusal.detail})
    return refusal


#: plan-drop-reason-events: exact reason token -> drop kind (dict lookup, never text scan).
_PLAN_DROP_KINDS: dict[str, str] = {
    "frozen_file_in_plan_scope": "check_refused",
    "unchanged_workspace_repair_exhausted": "repair_exhausted",
    "selector_collect_repair_exhausted": "repair_exhausted",
    "lint_repair_exhausted": "repair_exhausted",
    "import_smoke_refused": "check_refused",
    "red_review_high_persists": "repair_exhausted",
    "gate2_refused": "check_refused",
    "wiring_gate_refused": "check_refused",
    "named_deliverable_absent": "check_refused",
    "prepush_gate_exhausted": "repair_exhausted",
    "ship_work_failure": "ship_failed",
    "near_miss_dependency_refused": "check_refused",
    "too_young_dependency_refused": "check_refused",
}


def _note_plan_drop(deps: GraphDeps, state: RunState, slug: str, reason: str,
                    drops: dict[str, str]) -> None:
    """plan-drop-reason-events: record ONE typed plan_dropped per slug and the
    slug's reason in `drops`. Slug already noted -> no-op (exactly-once)."""
    if slug in drops:
        return
    drops[slug] = reason
    if deps.ledger is not None:
        deps.ledger.append(kind=event_plan_dropped, run_id=state["run_id"], plan_slug=slug,
                           detail={"reason": reason, "drop_kind": _PLAN_DROP_KINDS[reason]})


def _refuse_near_miss_deps(
        deps: GraphDeps, state: RunState, ws_path: str, base_sha: str, slug: str,
        project_id: str, issue_id: str, from_state: str,
) -> NearMissDependencyError | TooYoungDependencyError | None:
    """new-dependency-near-miss-refusal (always on, no setting): refuse a dependency name the
    build NEWLY declared (vs the run's base sha) that is a near miss of a well-known name. Hit ->
    ONE work_failure record naming declared + resembled names, issue from_state -> Blocked with a
    comment, and the typed error returned; clean -> None. Unjudgeable manifests are skipped by
    dep_guard with a typed dependency_guard_manifest_skipped event.

    new-dependency-minimum-age-gate (always on, no setting): with no near miss, each newly
    declared dependency's first registry release is looked up via deps.registry_lookup; younger
    than dep_guard.MIN_DEPENDENCY_AGE_DAYS -> refused the same way (work_failure reason
    too_young_dependency). Unknown/unreachable only report."""
    def _emit(kind: str, detail: dict[str, Any]) -> None:
        if deps.ledger is not None:
            deps.ledger.append(kind=kind, run_id=state["run_id"], plan_slug=slug, detail=detail)

    new = workspace_new_dependencies(ws_path, base_sha, emit=_emit)
    hits = near_misses_among(new)
    err: NearMissDependencyError | TooYoungDependencyError
    if hits:
        err = NearMissDependencyError(hits)
        detail: dict[str, Any] = {"reason": "near_miss_dependency", "error": str(err),
                                  "near_misses": err.as_detail()}
        title = "near-miss dependency refused"
    else:
        young = too_young_among(new, lookup=deps.registry_lookup, now=deps.now(), emit=_emit)
        if not young:
            return None
        err = TooYoungDependencyError(young)
        detail = {"reason": "too_young_dependency", "error": str(err),
                  "too_young": err.as_detail()}
        title = "too-young dependency refused"
    if deps.ledger is not None:
        deps.ledger.record_failure(
            failure_class="work", run_id=state["run_id"], plan_slug=slug, detail=detail)
    _pl_transition(deps, project_id, issue_id, from_state, "Blocked")
    deps.plane.create_comment(
        project_id, issue_id,
        f"<p><b>work failure: {title}</b></p><p>{escape(str(err))}</p>")
    return err


def _dep_drop_reason(err: NearMissDependencyError | TooYoungDependencyError) -> str:
    """Exact plan-drop reason token for a dependency-guard refusal (isinstance, never text)."""
    if isinstance(err, TooYoungDependencyError):
        return "too_young_dependency_refused"
    return "near_miss_dependency_refused"


def _active_wave(state: RunState) -> list[str]:
    excluded = set(state.get("failed_plans", [])) | set(state.get("already_delivered", []))
    return [s for s in state["waves"][state["wave_index"]] if s not in excluded]


def _discover_lint_cmd(ws_path: str) -> list[str] | None:
    """B9 / GRAPH-SPEC wave_execute: the target repo's OWN declared linter,
    discovered from manifest CONTENT (never an assumed text shape). ruff when
    pyproject.toml declares a [tool.ruff] table — the binary pinned to the
    workspace venv's EXACT path (never bare `ruff` from ambient PATH, cf. E14);
    else the package.json `lint` script (`npm run lint`). No declared linter →
    None, and the gate is fail-soft."""
    import json
    import tomllib

    root = Path(ws_path)
    pyproject = root / "pyproject.toml"
    if pyproject.is_file():
        with pyproject.open("rb") as fh:
            data = tomllib.load(fh)
        tool = data.get("tool")
        if isinstance(tool, dict) and "ruff" in tool:
            ruff = root / ".venv" / "bin" / "ruff"
            if not ruff.is_file():
                # Degenerate case: [tool.ruff] declared but the workspace venv
                # doesn't carry the binary (fresh scaffold, agent never synced
                # dev deps). Crashing here killed catalogd run 2f38f886 as a
                # WORK failure — a missing tool is the environment/tool-absent
                # class; the gate is fail-soft like the no-declared-linter path
                # (the repo's own CI still enforces lint at ship).
                return None
            return [str(ruff), "check", "."]
    package_json = root / "package.json"
    if package_json.is_file():
        with package_json.open() as fh:
            pkg = json.load(fh)
        scripts = pkg.get("scripts")
        if isinstance(scripts, dict) and "lint" in scripts:
            return ["npm", "run", "lint"]
    return None


_LINT_REPAIR_MAX = 3  # B52: bounded lint repair iterations before Blocked (DESIGN §15)


def _lint_autofix_cmd(cmd: list[str]) -> list[str] | None:
    """B52: the deterministic --fix variant of a discovered lint command. Only the
    ruff shape ([<ruff>, "check", "."]) supports a safe in-place autofix; node's
    `npm run lint` has no reliable --fix, so autofix is skipped there (the bounded
    repair loop still applies). Structural check on the command WE built in
    `_discover_lint_cmd` — deterministic, never a heuristic on free text."""
    if len(cmd) >= 3 and cmd[1] == "check" and cmd[-1] == ".":
        return cmd[:-1] + ["--fix", "."]
    return None


def _check_cmd_runner(deps: GraphDeps, state: RunState, slug: str,
                      gate: str, *,
                      sandbox_ws: str | None = None) -> Callable[..., tuple[int, str]]:
    """check-commands-withheld-env (DARK, CHECK_COMMANDS_WITHHELD_ENV): the run_lint seam a
    gate uses for the target repo's check commands. Off -> deps.run_lint itself (call shape
    byte-identical to today). On -> deps.run_lint bound to env=build_withheld_env() (the SAME
    allowlist agent processes get) and ONE typed check_command_env_withheld event naming the
    kept KEYS (never values). AGENT_SANDBOX on and sandbox_ws given (lint, selector_collect,
    prepush) -> runner bound to run=_sandbox_check_run(label=gate): one probe, then the
    token-free per-call check container. sandbox_ws None -> host, unchanged."""
    runner = deps.run_lint
    if config().check_commands_withheld_env:
        env = build_withheld_env()
        if deps.ledger is not None:
            deps.ledger.append(kind=event_check_command_env_withheld, run_id=state["run_id"],
                               plan_slug=slug, detail={"gate": gate, "kept": sorted(env)})
        runner = partial(deps.run_lint, env=env)
    if sandbox_ws is None or not config().agent_sandbox:
        return runner
    return partial(runner, run=_sandbox_check_run(deps, state, slug, sandbox_ws, gate))


def _import_smoke_runner(deps: GraphDeps, state: RunState, slug: str) -> Callable[..., None]:
    """check-commands-withheld-env (DARK, CHECK_COMMANDS_WITHHELD_ENV): the import_smoke seam a
    plan's B28 gate uses. Off -> deps.import_smoke itself (call shape byte-identical). On ->
    deps.import_smoke bound to env=build_withheld_env() (the SAME allowlist the lint/prepush
    check commands get) and ONE typed check_command_env_withheld event (gate="import_smoke")
    naming the kept KEYS (never values). AGENT_SANDBOX on (sandboxed-env-install-and-import-check)
    -> the per-module import subprocess runs through _sandbox_check_run (label import_smoke); the
    host git diff/status reads stay on the host."""
    smoke = deps.import_smoke
    if config().check_commands_withheld_env:
        env = build_withheld_env()
        if deps.ledger is not None:
            deps.ledger.append(kind=event_check_command_env_withheld, run_id=state["run_id"],
                               plan_slug=slug, detail={"gate": "import_smoke", "kept": sorted(env)})
        smoke = partial(deps.import_smoke, env=env)
    if not config().agent_sandbox:
        return smoke

    def _sandboxed(ws_path: str, base_sha: str) -> None:
        smoke(ws_path, base_sha, import_run=_sandbox_check_run(
            deps, state, slug, ws_path, _IMPORT_SMOKE_SANDBOX_LABEL))

    return _sandboxed


def _fit_repair_output(deps: GraphDeps, state: RunState, slug: str, gate: str,
                       output: str) -> str:
    """repair-output-fit (DARK, REPAIR_OUTPUT_FIT): the copy of a gate's output placed in a
    repair prompt. Off -> output itself (byte-identical prompt). On -> fit_gate_output(output,
    REPAIR_OUTPUT_FIT_LIMIT) and ONE typed repair_output_fitted event when a cut happened. The
    caller's own output (returned, raised, ledgered) is never touched."""
    cfg = config()
    if not cfg.repair_output_fit:
        return output
    fitted = fit_gate_output(output, cfg.repair_output_fit_limit)
    if fitted != output and deps.ledger is not None:
        deps.ledger.append(kind=event_repair_output_fitted, run_id=state["run_id"],
                           plan_slug=slug,
                           detail={"gate": gate, "original_chars": len(output),
                                   "kept_chars": len(fitted),
                                   "limit": cfg.repair_output_fit_limit})
    return fitted


def _fit_exhaustion_output(deps: GraphDeps, state: RunState, slug: str, sink: str,
                           output: str) -> str:
    """prepush-exhaustion-output-bound (DARK, PREPUSH_EXHAUSTION_OUTPUT_FIT): the copy of the
    exhausted pre-push gate output written to one exhaustion sink. Off -> output itself
    (byte-identical sink). On -> fit_gate_output(output, REPAIR_OUTPUT_FIT_LIMIT) and ONE typed
    prepush_exhaustion_output_fitted event when a cut happened. The gate's returned output is
    never touched."""
    cfg = config()
    if not cfg.prepush_exhaustion_output_fit:
        return output
    fitted = fit_gate_output(output, cfg.repair_output_fit_limit)
    if fitted != output and deps.ledger is not None:
        deps.ledger.append(kind=event_prepush_exhaustion_output_fitted,
                           run_id=state["run_id"], plan_slug=slug,
                           detail={"sink": sink, "original_chars": len(output),
                                   "kept_chars": len(fitted),
                                   "limit": cfg.repair_output_fit_limit})
    return fitted


def _lint_gate(deps: GraphDeps, state: RunState, workspace: Workspace,
               plan: PlanContract, slug: str) -> list[str]:
    """B9+B52 (DESIGN §15 REPAIR state): after the implementer call and before
    head_sha capture, run the target repo's OWN declared linter
    (`_discover_lint_cmd`). Undeclared → fail-soft skip. verify → REPAIR →
    re-verify: run the pinned `ruff check --fix` autofix pass first (deterministic,
    zero tokens; ledger `lint_autofix_applied`), then feed any residual linter
    output VERBATIM back to the SAME still-hot implementer (same workspace, same
    run_agent seam) for at most ``_LINT_REPAIR_MAX`` bounded iterations, re-running
    the pinned linter and ledgering one `lint_repair_iteration` per pass; the loop
    exits the moment the linter is clean. Only on exhaustion does it raise
    :class:`LintRepairExhausted` carrying the final output, which the caller turns
    into the EXISTING Blocked disposition (§15: blocked is the exhaustion outcome
    only). No new wait/poll is introduced — the agent re-invocation already routes
    through `_agent` -> `deps.run_agent(..., sleep=deps.sleep)`."""
    cmd = _discover_lint_cmd(str(workspace.path))
    if cmd is None:
        return []
    check_cmd = _check_cmd_runner(deps, state, slug, "lint", sandbox_ws=str(workspace.path))
    ws_path = str(workspace.path)
    logs: list[str] = []
    fix_cmd = _lint_autofix_cmd(cmd)
    if fix_cmd is not None:
        check_cmd(fix_cmd, ws_path)
        if deps.ledger is not None:
            deps.ledger.append(kind="lint_autofix_applied",
                               run_id=state["run_id"], plan_slug=slug)
        logs.append(f"lint autofix applied ({slug})")
    code, output = check_cmd(cmd, ws_path)
    if code == 0:
        return logs + [f"lint gate passed ({slug})"]
    for i in range(1, _LINT_REPAIR_MAX + 1):
        _agent(deps, state, workspace,
               "The repo's own lint gate is still red after the deterministic "
               "autofix. Fix EVERY remaining lint error introduced by this plan "
               "without changing behavior. Linter output:\n"
               f"{_fit_repair_output(deps, state, slug, 'lint', output)}\n\n"
               f"Plan contract:\n{plan.model_dump_json()}",
               model=config().implementer_model, role="implementer")
        if deps.ledger is not None:
            deps.ledger.append(kind="lint_repair_iteration", run_id=state["run_id"],
                               plan_slug=slug, detail={"iteration": i})
        code, output = check_cmd(cmd, ws_path)
        logs.append(f"lint repair iteration {i} ({slug})")
        if code == 0:
            return logs + [f"lint gate repaired at iteration {i} ({slug})"]
    raise LintRepairExhausted(slug, output)


#: pytest ExitCode.NO_TESTS_COLLECTED, pinned to the captured sample
#: tests/fixtures/pytest_collect_only_samples.json ("empty"); never decided from output text.
_COLLECT_EMPTY_EXIT = 5
_COLLECT_PROGRAM = "pytest"


def _collect_selectors(deps: GraphDeps, state: RunState, slug: str, ws_path: str,
                       battery: list[prepush_battery.ScopedCommand],
                       emit: Callable[[str, dict[str, Any]], None], *, round_: int,
                       tainted: set[str]) -> tuple[int, str]:
    """build-gate-pinned-selector-collect: one collect-only round over the scoped commands.
    Exit 0 -> passed; exit _COLLECT_EMPTY_EXIT -> empty + evidence; anything else is a typed
    skipped event, never a failure. Writes are restored; an unrestorable path fails the round."""
    from subprocess import TimeoutExpired  # exception type only (run goes through the seam)
    check_cmd = _check_cmd_runner(deps, state, slug, "selector_collect", sandbox_ws=ws_path)
    timeout_sec = config().ship_prepush_battery_command_timeout_sec
    before = prepush_battery.snapshot(ws_path)
    failures: list[str] = []
    try:
        for sc in battery:
            base = {"use_case_id": sc.use_case_id, "command": sc.command, "round": round_}
            tokens = declared_command_tokens(sc.command)
            if tokens[0] != _COLLECT_PROGRAM:
                emit(event_build_selector_collect_skipped, {**base, "reason": "not_pytest"})
                continue
            res = resolve_declared_program(Path(ws_path), *tokens, "--collect-only")
            if res.argv is None:
                emit(event_build_selector_collect_skipped,
                     {**base, "reason": "unresolved", "resolve_reason": res.reason,
                      "searched": list(res.searched)})
                continue
            argv = list(res.argv)
            try:
                code, output = check_cmd(argv, ws_path, timeout_sec=timeout_sec)
            except TimeoutExpired:
                emit(event_build_selector_collect_skipped,
                     {**base, "reason": "timeout", "argv": argv, "timeout_sec": timeout_sec})
                continue
            detail = {**base, "argv": argv, "exit_code": code, "output": output}
            if code == 0:
                emit(event_build_selector_collect_passed, detail)
            elif code == _COLLECT_EMPTY_EXIT:
                emit(event_build_selector_collect_empty, detail)
                failures.append(f"[{sc.use_case_id}] {sc.command} --collect-only: exit {code} "
                                f"(no test collected)\n{output}")
            else:
                emit(event_build_selector_collect_skipped,
                     {**detail, "reason": "collect_exit_nonzero"})
    finally:
        tainted.update(prepush_battery.restore(ws_path, before))
    if tainted:
        paths = sorted(tainted)
        emit(event_build_selector_collect_tree_dirty, {"paths": paths, "round": round_})
        failures.append("collect-only writes could not be restored: " + ", ".join(paths))
    if not failures:
        return 0, ""
    return 1, "Pinned battery selectors collected no test:\n" + "\n\n".join(failures)


def _selector_collect_gate(deps: GraphDeps, state: RunState, workspace: Workspace,
                           plan: PlanContract, slug: str) -> list[str]:
    """build-gate-pinned-selector-collect (DARK, BUILD_GATE_SELECTOR_COLLECT). Off -> []
    with no scope read, no seam call, no event. On -> scope = prepush_battery.scope_commands
    (its skip events re-emitted as build_selector_collect_skipped with source_kind), each
    pytest command run --collect-only; an empty collection feeds a bounded repair of
    _LINT_REPAIR_MAX rounds of the SAME implementer via _agent; exhaustion raises
    :class:`SelectorCollectExhausted`."""
    if not config().build_gate_selector_collect:
        return []

    def _emit(kind: str, detail: dict[str, Any]) -> None:
        if deps.ledger is not None:
            deps.ledger.append(kind=kind, run_id=state["run_id"], plan_slug=slug, detail=detail)

    battery = prepush_battery.scope_commands(
        deps.engine,
        lambda kind, detail: _emit(event_build_selector_collect_skipped,
                                   {**detail, "source_kind": kind}),
        run_id=state["run_id"], program_id=state.get("program_id"),
        program_slug=str((state.get("brief") or {}).get("program") or ""))
    if not battery:
        return []
    ws_path = str(workspace.path)
    tainted: set[str] = set()
    code, output = _collect_selectors(deps, state, slug, ws_path, battery, _emit,
                                      round_=0, tainted=tainted)
    if code == 0:
        return []
    logs: list[str] = []
    for i in range(1, _LINT_REPAIR_MAX + 1):
        _agent(deps, state, workspace,
               "The node's pinned battery test selectors collect NO test in this worktree "
               "(pytest --collect-only). Add or name the tests so EVERY pinned selector below "
               "collects at least one test, without changing behavior. Collect evidence:\n"
               f"{_fit_repair_output(deps, state, slug, 'selector_collect', output)}\n\n"
               f"Plan contract:\n{plan.model_dump_json()}",
               model=config().implementer_model, role="implementer")
        _emit(event_build_selector_collect_repair_iteration, {"iteration": i})
        code, output = _collect_selectors(deps, state, slug, ws_path, battery, _emit,
                                          round_=i, tainted=tainted)
        logs.append(f"selector collect repair iteration {i} ({slug})")
        if code == 0:
            return logs + [f"selector collect gate repaired at iteration {i} ({slug})"]
    _emit(event_build_selector_collect_exhausted,
          {"iterations": _LINT_REPAIR_MAX, "output": output})
    raise SelectorCollectExhausted(slug, output)


def _discover_full_gate_cmds(ws_path: str) -> list[list[str]]:
    """ship-prepush-full-gate: the target repo's OWN declared full gate — its
    linter (reused from ``_discover_lint_cmd``) followed by its full test suite —
    discovered from manifest CONTENT (never an assumed shape), each binary pinned
    to the workspace venv's EXACT path (never bare from ambient PATH, cf. E14).
    Python: ``[tool.pytest.ini_options]`` in pyproject + ``.venv/bin/pytest``
    present → that pytest. Node: a ``test`` script in package.json → ``npm test``.
    Fail-soft: a declared-but-absent binary/script is OMITTED (the repo's own CI
    still enforces it at merge) — mirrors ``_discover_lint_cmd``'s degenerate-venv
    path. Empty list → the caller treats the gate as a fail-soft skip."""
    import json
    import tomllib

    cmds: list[list[str]] = []
    lint = _discover_lint_cmd(ws_path)
    if lint is not None:
        cmds.append(lint)
    root = Path(ws_path)
    pyproject = root / "pyproject.toml"
    if pyproject.is_file():
        with pyproject.open("rb") as fh:
            data = tomllib.load(fh)
        tool = data.get("tool")
        if isinstance(tool, dict) and "pytest" in tool:
            pytest_bin = root / ".venv" / "bin" / "pytest"
            if pytest_bin.is_file():
                cmds.append([str(pytest_bin)])
    package_json = root / "package.json"
    if package_json.is_file():
        with package_json.open() as fh:
            pkg = json.load(fh)
        scripts = pkg.get("scripts")
        if isinstance(scripts, dict) and "test" in scripts:
            cmds.append(["npm", "test"])
    return cmds


def _prepush_gate(deps: GraphDeps, state: RunState, workspace: Workspace,
                  plan: PlanContract, slug: str,
                  ref: dict[str, str]) -> tuple[bool, str | None, str, list[str]]:
    """ship-prepush-full-gate (DESIGN §15 REPAIR): run before the approval wait
    (_wave_prepush) and again before push (_wave_ship), this runs the target repo's
    OWN declared full gate (``_discover_full_gate_cmds``: linter + full test suite)
    in the run's isolated worktree so CI CONFIRMS rather than DISCOVERS. Undeclared →
    fail-soft skip (returns passed=True). On failure, feed the VERBATIM gate output
    back to the SAME still-hot builder (same workspace, same run_agent seam) for at most ``_LINT_REPAIR_MAX`` bounded rounds, re-running
    the full gate each round and ledgering one ``prepush_gate_repair_iteration``
    per pass; the loop exits the moment every command is clean. Forbidden edits (the
    repair may re-touch a forbidden file, cf. _wave_execute's post-lint revert) are
    reverted before each re-run, so the tree that passes is the tree committed through
    the commit_workspace seam, and the FIXED head is what ships (returned as
    repaired_sha). On exhaustion
    returns passed=False with the final output so the caller applies the EXISTING
    Approved->Blocked work disposition (no push). No new wait/poll — agent
    re-invocation routes through ``_agent`` -> deps.run_agent(..., sleep=deps.sleep).
    AGENT_SANDBOX on (sandbox-full-test-and-prepush-gates): the full gate and the battery
    commands run through _check_cmd_runner(sandbox_ws=...), one _probe_sandbox then the
    token-free check container (label prepush); a missing runtime raises
    AgentSandboxUnavailableError (environment hold, never a work failure); a battery
    timeout kills the container in run_check and re-raises TimeoutExpired into
    prepush_battery.run_commands' existing timed_out outcome."""
    cmds = _discover_full_gate_cmds(str(workspace.path))
    battery: list[prepush_battery.ScopedCommand] = []
    if config().ship_prepush_battery_commands:
        def _bemit(kind: str, detail: dict[str, Any]) -> None:
            if deps.ledger is not None:
                deps.ledger.append(kind=kind, run_id=state["run_id"], plan_slug=slug,
                                   detail=detail)
        battery = prepush_battery.scope_commands(
            deps.engine, _bemit, run_id=state["run_id"], program_id=state.get("program_id"),
            program_slug=str((state.get("brief") or {}).get("program") or ""))
    if not cmds and not battery:
        return True, None, "", []
    check_cmd = _check_cmd_runner(deps, state, slug, "prepush", sandbox_ws=str(workspace.path))
    ws_path = str(workspace.path)
    logs: list[str] = []
    gate_round = [0]
    tainted: set[str] = set()

    def _record_battery(outcome: dict[str, Any] | None) -> None:
        if (gate2_evidence.append_battery_outcome(ws_path, outcome) is None
                and deps.ledger is not None):
            deps.ledger.append(kind="ship_battery_outcome_unrecorded",
                               run_id=state["run_id"], plan_slug=slug,
                               detail={"reason": "evidence_bundle_absent",
                                       "round": gate_round[0]})

    def _run_gate() -> tuple[int, str]:
        for cmd in cmds:
            code, output = check_cmd(cmd, ws_path)
            if code != 0:
                if battery:
                    _record_battery(None)
                return code, output
        if battery:
            b_code, b_output = prepush_battery.run_commands(
                check_cmd, ws_path, battery, emit=_bemit,
                timeout_sec=config().ship_prepush_battery_command_timeout_sec,
                round_=gate_round[0], tainted=tainted)
            _record_battery({"ran": True, "regressed": b_code != 0, "exit_code": b_code})
            return b_code, b_output
        return 0, ""

    code, output = _run_gate()
    if code == 0:
        return True, None, "", [f"prepush gate passed ({slug})"]
    prior_sha = deps.head_sha(ws_path)  # pre-repair baseline for commit adoption
    for i in range(1, _LINT_REPAIR_MAX + 1):
        _agent(deps, state, workspace,
               "The target repo's own full gate (linter + full test suite) is red "
               "before push. Fix EVERY failure introduced by this plan without "
               "changing behavior. Gate output:\n"
               f"{_fit_repair_output(deps, state, slug, 'prepush', output)}\n\n"
               f"Plan contract:\n{plan.model_dump_json()}",
               model=config().implementer_model, role="implementer")
        if deps.ledger is not None:
            deps.ledger.append(kind="prepush_gate_repair_iteration",
                               run_id=state["run_id"], plan_slug=slug,
                               detail={"iteration": i})
        logs += _revert_forbidden(deps, workspace, plan, slug, ref)
        gate_round[0] = i
        code, output = _run_gate()
        logs.append(f"prepush gate repair iteration {i} ({slug})")
        if code == 0:
            committed = deps.commit_workspace(
                ws_path, f"Prepush gate repair {slug} (run {state['run_id']})")
            adopted = _note_commit_adoption(deps, state, slug, ws_path, committed, prior_sha,
                                            stage="prepush_repair")
            repaired_sha = deps.head_sha(ws_path) if committed else adopted
            refusal = _repair_head_refusal(deps, state, ws_path, plan, slug,
                                           prior_sha=prior_sha, new_sha=repaired_sha,
                                           stage="prepush_repair")
            if refusal is not None:
                return False, None, refusal.detail, logs + [
                    f"prepush repair head refused ({refusal.reason}) ({slug})"]
            return True, repaired_sha, "", logs + [
                f"prepush gate repaired at iteration {i} ({slug})"]
    if deps.ledger is not None:
        deps.ledger.append(kind="prepush_gate_exhausted", run_id=state["run_id"],
                           plan_slug=slug,
                           detail={"output": _fit_exhaustion_output(
                               deps, state, slug, "ledger", output)})
    return False, None, output, logs + [f"prepush gate exhausted ({slug})"]


def _prepush_or_fail(deps: GraphDeps, state: RunState, ws: Workspace, plan: PlanContract,
                     slug: str, ref: dict[str, str], from_state: str,
                     drops: dict[str, str]) -> tuple[bool, str | None, list[str]]:
    """Run _prepush_gate; a refusal fails the PLAN as work (from_state -> Blocked with the
    gate output). Returns (passed, repaired sha or None, logs)."""
    gate_ok, repaired_sha, gate_output, logs = _prepush_gate(deps, state, ws, plan, slug, ref)
    if gate_ok:
        return True, repaired_sha, logs
    project_id, issue_id = ref["project_id"], ref["issue_id"]
    if deps.ledger is not None:
        deps.ledger.record_failure(
            failure_class="work", run_id=state["run_id"], plan_slug=slug,
            detail={"error": _fit_exhaustion_output(
                deps, state, slug, "work_failure", gate_output)})
    _pl_transition(deps, project_id, issue_id, from_state, "Blocked")
    board_output = _fit_exhaustion_output(deps, state, slug, "board_comment", gate_output)
    deps.plane.create_comment(
        project_id, issue_id,
        f"<p><b>work failure at prepush gate</b></p><p>{escape(board_output)}</p>")
    _note_plan_drop(deps, state, slug, "prepush_gate_exhausted", drops)
    return False, None, [*logs, f"plan {slug} failed (work): prepush gate exhausted"]


def _wave_prepush(deps: GraphDeps, state: RunState) -> dict[str, Any]:
    """Run the full pre-push check and its bounded repair before review and the approval
    wait, so both see the commit the check accepted. _wave_ship runs it again before push."""
    shas = dict(state.get("commit_shas", {}))
    failed = list(state.get("failed_plans", []))
    drops = dict(state.get("plan_drop_reasons", {}))
    logs: list[str] = []
    for slug in _active_wave(state):
        ref = state["plane_refs"][slug]
        wt = state["worktree_paths"][slug]
        ws = Workspace(path=Path(wt["path"]), branch=wt["branch"],
                       mode=wt["mode"], lease_id=wt["lease_id"])
        plan = PlanContract.model_validate(state["plan_contracts"][slug])
        recorded = shas.pop(slug)  # a failed plan keeps no commit: nothing was pushed
        ok, _repaired, gate_logs = _prepush_or_fail(
            deps, state, ws, plan, slug, ref, "Implementing", drops)
        logs += gate_logs
        if not ok:
            failed.append(slug)
            continue
        # HEAD, not the returned sha: a replay after a crash finds the repair committed.
        head = deps.head_sha(str(ws.path))
        if head != recorded:
            refused = _refuse_near_miss_deps(
                deps, state, str(ws.path), state["base_shas"][slug], slug,
                ref["project_id"], ref["issue_id"], "Implementing")
            if refused is not None:
                _note_plan_drop(deps, state, slug, _dep_drop_reason(refused), drops)
                failed.append(slug)
                logs.append(f"plan {slug} refused (work): {refused}")
                continue
        shas[slug] = head
    return {"commit_shas": shas, "failed_plans": failed, "plan_drop_reasons": drops,
            "log": _log(state, *logs, f"wave {state['wave_index']} prepush checked")}


def _revert_forbidden(deps: GraphDeps, workspace: Workspace, plan: PlanContract,
                      slug: str, ref: dict[str, str]) -> list[str]:
    """B31: before the lint gate and head_sha capture, discard the implementer's
    working-tree edits to files the plan FORBIDS, so forbidden drift never reaches
    review or ships. Matching is EXACT forbidden-path equality (determinism
    doctrine — never a pattern); files merely OUTSIDE allowed_files (but not
    forbidden) are left intact so the reviewer still sees them. Untracked matches
    are unlinked; tracked matches restored via ``git checkout HEAD -- <path>``
    through the run_git seam (never a bare subprocess). Operates on the isolated
    workspace clone only. One Plane comment lists every reverted path; zero
    reverts → no comment (the comment path mirrors the unguarded create_comment
    calls elsewhere in this module)."""
    from loom.workspace.git import run_git

    forbidden = set(plan.forbidden_files)
    if not forbidden:
        return []
    ws_path = str(workspace.path)
    status = run_git(
        ["-C", ws_path, "status", "--porcelain", "--untracked-files=all"]).stdout
    reverted: list[str] = []
    for line in status.splitlines():
        if len(line) < 4:
            continue
        rest = line[3:]
        # Captured shapes (red-review F-B31-2): ' M keep.py' · 'A  newfile.py'
        # (staged add — `checkout HEAD --` errors: not known to git) ·
        # 'R  cfg.py -> cfg_renamed.py' (staged rename — BOTH sides matter:
        # the old side is a forbidden-file deletion, the new an escape hatch)
        # · 'D  keep.py' · '?? loose.py'.
        paths = rest.split(" -> ") if " -> " in rest else [rest]
        for path in paths:
            if path not in forbidden:
                continue
            # Uniform, code-agnostic revert: unstage (no-op when unstaged),
            # then restore from HEAD when the path exists there, else remove
            # the file — covers M/A/R/D/?? without per-code branches.
            run_git(["-C", ws_path, "reset", "-q", "HEAD", "--", path])
            if deps.head_path_exists(ws_path, path):
                run_git(["-C", ws_path, "checkout", "HEAD", "--", path])
            else:
                f = Path(ws_path) / path
                if f.exists():
                    f.unlink()
            reverted.append(path)
    if reverted:
        deps.plane.create_comment(
            ref["project_id"], ref["issue_id"],
            "<p><b>loom reverted forbidden-file edits.</b></p>"
            f"<p>{escape(', '.join(reverted))}</p>")
    return [f"reverted forbidden edit {p} ({slug})" for p in reverted]


def _frozen_paths(state: RunState) -> frozenset[str]:
    """frozen-files (DARK, FROZEN_FILES_GUARD): the run brief's frozen_files through the ONE
    brief-boundary normalizer; empty when the switch is off or none are declared."""
    if not config().frozen_files_guard:
        return frozenset()
    return frozenset(normalize_frozen_files(
        list((state.get("brief") or {}).get("frozen_files") or [])))


def _frozen_scope_hits(plan: PlanContract, frozen: frozenset[str]) -> list[str]:
    """Sorted frozen paths named by the plan's file scope (allowed_files + write-mode census)."""
    if not frozen:
        return []
    scope = {normalize_frozen_path(p)
             for p in [*plan.allowed_files, *census_write_paths(plan.file_census)]}
    return sorted(scope & frozen)


def _guard_frozen(deps: GraphDeps, state: RunState, ws_path: str, base: str,
                  slug: str, *, stage: str) -> list[str]:
    """frozen-files push guard: restore every frozen path changed between `base` and the
    workspace HEAD to its base content (absent at base -> removed), commit, and emit ONE
    frozen_file_restored per path. Base-relative over COMMITTED history (--no-renames, so
    both rename sides count), so an agent's own commit cannot carry a frozen edit past it.
    Inert (no git call) when the switch is off or nothing is declared."""
    from loom.workspace.git import run_git

    frozen = _frozen_paths(state)
    if not frozen:
        return []
    if not base:
        raise GraphError(f"frozen-files guard: no base sha recorded for {slug}")
    out = run_git(["-C", ws_path, "diff", "--name-only", "--no-renames",
                   base, "HEAD"]).stdout
    hits = sorted({ln for ln in out.splitlines() if ln} & frozen)
    for path in hits:
        at_base = run_git(["-C", ws_path, "ls-tree", "--name-only", base,
                           "--", path]).stdout.strip()
        if at_base == path:
            run_git(["-C", ws_path, "checkout", base, "--", path])
        else:
            run_git(["-C", ws_path, "rm", "-q", "--cached", "--ignore-unmatch", "--", path])
            f = Path(ws_path) / path
            if f.exists():
                f.unlink()
    if hits:
        deps.commit_workspace(ws_path, f"Restore frozen files {slug} (run {state['run_id']})")
        if deps.ledger is not None:
            for path in hits:
                deps.ledger.append(kind=event_frozen_file_restored, run_id=state["run_id"],
                                   plan_slug=slug,
                                   detail={"path": path, "stage": stage, "base_sha": base})
    return hits


#: Hard cap on the injected traps block — doctrine stays a bounded prompt
#: block, never an unbounded context sink (TRAPS.md curation keeps it short;
#: the cap is the backstop).
_TRAPS_MAX_CHARS = 4000


def _traps_block(ws_path: str) -> str:
    """The builder-side half of the review flywheel: if the WORKSPACE being
    built carries ``docs/TRAPS.md`` (one confirmed failure class per line),
    return it as a bounded prompt block for the implementer. Reading from the
    workspace — not from loom — makes the doctrine transferable by
    construction: any target repo teaches its own agents. Absent or unreadable
    file → empty string (fail-soft, like the undeclared-linter skip)."""
    try:
        text = (Path(ws_path) / "docs" / "TRAPS.md").read_text()
    except OSError:
        return ""
    if not text.strip():
        return ""
    return ("\n\nKNOWN TRAPS (docs/TRAPS.md — confirmed failure classes; do "
            "not repeat these):\n" + text[:_TRAPS_MAX_CHARS])


def _plan_deliverables(state: RunState, plan: PlanContract) -> list[str]:
    """Named deliverables: WRITE-mode paths of plan.file_census then of the RunBrief
    declared_file_census, in order, deduplicated (census_write_paths, never regex)."""
    brief_census = [FileCensusEntry.model_validate(e)
                    for e in (state.get("brief") or {}).get("declared_file_census", [])]
    return list(dict.fromkeys([*census_write_paths(plan.file_census),
                               *census_write_paths(brief_census)]))


def _unchanged_workspace_decision(deps: GraphDeps, state: RunState, workspace: Workspace,
                                  plan: PlanContract, slug: str, ref: dict[str, str],
                                  base: str) -> tuple[str, list[str], list[str]]:
    """unchanged-workspace-decided-before-gates (DARK, UNCHANGED_WORKSPACE_DECISION): returns
    (decision, absent, logs). "changed" -> today's path, no event. Unchanged: every named
    deliverable present at HEAD -> "already_delivered" (no repair). Otherwise (absent, or NO
    deliverable named) ONE implementer repair round via _agent + _revert_forbidden; changed and
    nothing absent -> "repair" (continue to gates), else "repair_exhausted". Exactly one typed
    unchanged_workspace_decided per unchanged decision."""
    ws_path = str(workspace.path)
    if deps.workspace_changed(ws_path, base):
        return "changed", [], []
    deliverables = _plan_deliverables(state, plan)
    absent = [p for p in deliverables if not deps.head_path_exists(ws_path, p)]
    logs: list[str] = []
    rounds, changed = 0, False
    if deliverables and not absent:
        decision = "already_delivered"
    else:
        listing = "\n".join(absent) if deliverables else "(the plan names no deliverable)"
        _agent(deps, state, workspace,
               "The build left this workspace UNCHANGED but the plan's named deliverables are "
               "not all present. Deliver EVERY absent deliverable below without changing "
               f"unrelated behavior. Absent deliverables:\n{listing}\n\n"
               f"Plan contract:\n{plan.model_dump_json()}",
               model=config().implementer_model, role="implementer")
        rounds = 1
        logs += _revert_forbidden(deps, workspace, plan, slug, ref)
        changed = deps.workspace_changed(ws_path, base)
        absent = [p for p in deliverables if not deps.head_path_exists(ws_path, p)
                  and not (workspace.path / p).is_file()]
        decision = "repair" if changed and not absent else "repair_exhausted"
    if deps.ledger is not None:
        deps.ledger.append(kind=event_unchanged_workspace_decided, run_id=state["run_id"],
                           plan_slug=slug,
                           detail={"decision": decision, "deliverables_checked": deliverables,
                                   "absent": absent, "repair_rounds": rounds,
                                   "still_unchanged": rounds == 1 and not changed})
    logs.append(f"unchanged workspace decided {decision} ({slug})")
    return decision, absent, logs


def _stop_on_permission_refusal(deps: GraphDeps, state: RunState, slug: str,
                                denials: list[dict[str, Any]]) -> None:
    """Hold the run: Claude Code refused the building agent's tools and nothing was built.
    A setup problem (environment class), so no failure record and no dropped plan."""
    ref = state["plane_refs"][slug]
    mode = config().agent_permission_mode
    tools = sorted({d["tool_name"] for d in denials})
    message = (
        f"Claude Code refused the building agent permission to use {', '.join(tools)}, and "
        f"nothing was built. AGENT_PERMISSION_MODE is {mode or 'not set'}. Set it in .env to a "
        "permission mode that allows these tools, or allow them in your own Claude Code "
        "settings. Restart the loom server if it is running, then continue this run with: "
        f"uv run python -m loom.core.graph_main --resume {state['run_id']}")
    if deps.ledger is not None:
        deps.ledger.append(kind=event_agent_permission_refused, run_id=state["run_id"],
                           plan_slug=slug,
                           detail={"failure_class": "environment", "refused_tools": tools,
                                   "permission_mode": mode, "message": message})
    _pl_transition(deps, ref["project_id"], ref["issue_id"], "Implementing", "Blocked")
    deps.plane.create_comment(ref["project_id"], ref["issue_id"], f"<p>{escape(message)}</p>")
    raise ResourceUnavailableError("agent-permission", message, pending_gate={
        "kind": event_agent_permission_refused, "failure_class": "environment",
        "message": message})


def _wave_execute(deps: GraphDeps, state: RunState) -> dict[str, Any]:
    """Per plan: workspace lease + implementer via run_agent; Planned →
    Implementing before the agent starts."""
    results = dict(state.get("task_results", {}))
    paths = dict(state.get("worktree_paths", {}))
    shas = dict(state.get("commit_shas", {}))
    base_shas = dict(state.get("base_shas", {}))
    failed_plans = list(state.get("failed_plans", []))
    drops = dict(state.get("plan_drop_reasons", {}))
    delivered = list(state.get("already_delivered", []))
    logs: list[str] = []
    frozen = _frozen_paths(state)
    _sandbox_gate_preflight(deps, state)
    for slug in _active_wave(state):
        ref = state["plane_refs"][slug]
        _pl_transition(deps, ref["project_id"], ref["issue_id"], "Planned", "Implementing")
        plan = PlanContract.model_validate(state["plan_contracts"][slug])
        frozen_hits = _frozen_scope_hits(plan, frozen)
        if frozen_hits:
            # frozen-files-guard: refuse BEFORE provisioning and before any implementer
            # session -- a WORK failure of the PLAN (mirror of the lint-exhaustion disposition).
            if deps.ledger is not None:
                for path in frozen_hits:
                    deps.ledger.append(kind=event_frozen_file_plan_refused,
                                       run_id=state["run_id"], plan_slug=slug,
                                       detail={"path": path,
                                               "reason": "frozen_file_in_plan_scope"})
                deps.ledger.record_failure(
                    failure_class="work", run_id=state["run_id"], plan_slug=slug,
                    detail={"reason": "frozen_file_in_plan_scope", "paths": frozen_hits})
            _pl_transition(deps, ref["project_id"], ref["issue_id"],
                           "Implementing", "Blocked")
            deps.plane.create_comment(
                ref["project_id"], ref["issue_id"],
                "<p><b>plan refused: frozen file(s) in scope</b></p>"
                f"<p>{escape(', '.join(frozen_hits))}</p>")
            results[slug] = {"text": f"refused: frozen file(s) in plan scope: {frozen_hits}",
                             "is_error": True}
            _note_plan_drop(deps, state, slug, "frozen_file_in_plan_scope", drops)
            failed_plans.append(slug)
            logs.append(f"plan {slug} refused (work): frozen file(s) in scope {frozen_hits}")
            continue
        ws = _provision_ws(deps, state, slug)
        base_shas[slug] = deps.head_sha(str(ws.path))  # pre-agent baseline (s16)
        ictx = build_implementer_context(
            plan.model_dump_json(), [], "", traps=_traps_block(str(ws.path)),
            budget=config().ctx_budget_implementer)
        result = _agent(
            deps, state, ws,
            f"Implement this plan contract:\n{ictx.text}\n\n{SIMPLE_CODE_RULES}",
            model=config().implementer_model, role="implementer")
        results[slug] = {"text": result.text, "is_error": result.is_error}
        logs += _revert_forbidden(deps, ws, plan, slug, ref)
        denials = result.raw.get("permission_denials")
        if denials and not deps.workspace_changed(str(ws.path), base_shas[slug]):
            _stop_on_permission_refusal(deps, state, slug, denials)
        if config().unchanged_workspace_decision:
            decision, absent, ulogs = _unchanged_workspace_decision(
                deps, state, ws, plan, slug, ref, base_shas[slug])
            logs += ulogs
            if decision == "already_delivered":
                _pl_transition(deps, ref["project_id"], ref["issue_id"], "Implementing", "Done")
                deps.plane.create_comment(
                    ref["project_id"], ref["issue_id"],
                    "<p><b>loom: build left the workspace unchanged; every named deliverable "
                    "is already present.</b></p>")
                results[slug] = {"text": "already delivered: workspace unchanged, every named "
                                         "deliverable present", "is_error": False}
                delivered.append(slug)
                paths[slug] = {"path": str(ws.path), "branch": ws.branch,
                               "mode": ws.mode, "lease_id": ws.lease_id}  # record tears it down
                logs.append(f"plan {slug} already delivered (unchanged workspace)")
                continue
            if decision == "repair_exhausted":
                if deps.ledger is not None:
                    deps.ledger.record_failure(
                        failure_class="work", run_id=state["run_id"], plan_slug=slug,
                        detail={"reason": "unchanged_workspace_repair_exhausted",
                                "absent": absent})
                _pl_transition(deps, ref["project_id"], ref["issue_id"],
                               "Implementing", "Blocked")
                deps.plane.create_comment(
                    ref["project_id"], ref["issue_id"],
                    "<p><b>work failure: unchanged workspace after one repair round</b></p>"
                    f"<p>{escape(', '.join(absent) or 'workspace still unchanged')}</p>")
                results[slug] = {"text": f"unchanged workspace repair exhausted; absent: {absent}",
                                 "is_error": True}
                _note_plan_drop(deps, state, slug, "unchanged_workspace_repair_exhausted", drops)
                failed_plans.append(slug)
                logs.append(f"plan {slug} failed (work): unchanged workspace repair exhausted")
                continue
        refused = _refuse_near_miss_deps(deps, state, str(ws.path), base_shas[slug], slug,
                                         ref["project_id"], ref["issue_id"], "Implementing")
        if refused is not None:
            results[slug] = {"text": f"refused: {refused}", "is_error": True}
            _note_plan_drop(deps, state, slug, _dep_drop_reason(refused), drops)
            failed_plans.append(slug)
            logs.append(f"plan {slug} refused (work): {refused}")
            continue
        try:
            logs += _selector_collect_gate(deps, state, ws, plan, slug)
        except SelectorCollectExhausted as exc:
            # build-gate-pinned-selector-collect: bounded builder repair exhausted and a pinned
            # selector still collects nothing -- WORK failure of the PLAN (mirror of the lint
            # exhaustion below). Runs before lint so repair edits are linted and reverted.
            if deps.ledger is not None:
                deps.ledger.record_failure(
                    failure_class="work", run_id=state["run_id"], plan_slug=slug,
                    detail={"selector_collect_output": exc.output})
            _pl_transition(deps, ref["project_id"], ref["issue_id"],
                           "Implementing", "Blocked")
            deps.plane.create_comment(
                ref["project_id"], ref["issue_id"],
                "<p><b>work failure at selector collect repair</b></p>"
                f"<p>{escape(exc.output)}</p>")
            results[slug] = {"text": str(exc), "is_error": True}
            _note_plan_drop(deps, state, slug, "selector_collect_repair_exhausted", drops)
            failed_plans.append(slug)
            logs.append(f"plan {slug} failed (work): selector collect repair exhausted")
            continue
        try:
            logs += _lint_gate(deps, state, ws, plan, slug)
        except LintRepairExhausted as exc:
            # B52 / DESIGN §15: verify -> REPAIR -> re-verify exhausted its bounded
            # budget and the linter is still red — a WORK failure of the PLAN
            # (mirror of the import-smoke disposition below), Blocked with the final
            # linter output as evidence. wave_gate/wave_ship skip failed_plans.
            if deps.ledger is not None:
                deps.ledger.record_failure(
                    failure_class="work", run_id=state["run_id"], plan_slug=slug,
                    detail={"linter_output": exc.output})
            _pl_transition(deps, ref["project_id"], ref["issue_id"],
                           "Implementing", "Blocked")
            deps.plane.create_comment(
                ref["project_id"], ref["issue_id"],
                f"<p><b>work failure at lint repair</b></p><p>{escape(exc.output)}</p>")
            results[slug] = {"text": str(exc), "is_error": True}
            _note_plan_drop(deps, state, slug, "lint_repair_exhausted", drops)
            failed_plans.append(slug)
            logs.append(f"plan {slug} failed (work): lint repair exhausted")
            continue
        # Second revert pass AFTER the lint gate (red-review F-B31-1): the
        # gate's repair rounds re-invoke the implementer, which can re-introduce
        # the very forbidden edit the first pass discarded — the revert that
        # matters is the LAST agent-touching step before commit.
        logs += _revert_forbidden(deps, ws, plan, slug, ref)
        refused = _refuse_near_miss_deps(deps, state, str(ws.path), base_shas[slug], slug,
                                         ref["project_id"], ref["issue_id"], "Implementing")
        if refused is not None:
            results[slug] = {"text": f"refused: {refused}", "is_error": True}
            _note_plan_drop(deps, state, slug, _dep_drop_reason(refused), drops)
            failed_plans.append(slug)
            logs.append(f"plan {slug} refused (work): {refused}")
            continue
        try:
            _import_smoke_runner(deps, state, slug)(str(ws.path), base_shas[slug])  # B28 (before head_sha)
        except ImportSmokeError as exc:
            # F-B28-3: a broken import fails the PLAN, not the run — mirror of
            # _wave_ship's work-failure disposition. The issue lands in Blocked
            # with the traceback; wave_gate/wave_ship skip failed_plans.
            if deps.ledger is not None:
                deps.ledger.record_failure(failure_class="work", run_id=state["run_id"],
                                           plan_slug=slug, detail={"error": str(exc)})
            _pl_transition(deps, ref["project_id"], ref["issue_id"],
                           "Implementing", "Blocked")
            deps.plane.create_comment(
                ref["project_id"], ref["issue_id"],
                f"<p><b>work failure at import smoke</b></p><p>{escape(str(exc))}</p>")
            results[slug] = {"text": str(exc), "is_error": True}
            _note_plan_drop(deps, state, slug, "import_smoke_refused", drops)
            failed_plans.append(slug)
            logs.append(f"plan {slug} failed (work): {exc}")
            continue
        committed = deps.commit_workspace(
            str(ws.path), f"Implement {slug} (run {state['run_id']})")
        _note_commit_adoption(deps, state, slug, str(ws.path), committed, base_shas[slug],
                              stage="wave_execute")
        logs.append(f"committed {slug}" if committed
                    else f"WARNING: no changes to commit for {slug}")
        logs += [f"restored frozen file {p} ({slug})" for p in _guard_frozen(
            deps, state, str(ws.path), base_shas[slug], slug, stage="wave_execute")]
        paths[slug] = {"path": str(ws.path), "branch": ws.branch,
                       "mode": ws.mode, "lease_id": ws.lease_id}
        shas[slug] = deps.head_sha(str(ws.path))
    out: dict[str, Any] = {"task_results": results, "worktree_paths": paths, "commit_shas": shas,
                           "base_shas": base_shas, "failed_plans": failed_plans,
                           "log": _log(state, *logs, f"wave {state['wave_index']} executed")}
    if config().unchanged_workspace_decision:
        out["already_delivered"] = delivered
    out["plan_drop_reasons"] = drops
    return out


# ── B27: tiered drift review (verdict-severity ladder) ────────────────

#: Review verdict severity ladder. Escalation fires at 'minor' or above, or on
#: any reviewer-declared suspicion — a deterministic dict lookup, never a
#: substring scan of the free-text drift report.
_REVIEW_SEVERITY = {"clean": 0, "warn": 1, "minor": 2, "major": 3}
_ESCALATE_RANK = _REVIEW_SEVERITY["minor"]

_REVIEW_LENSES = (
    "CLAIMS — every stated property needs an enforcing code path or test; try "
    "to construct the input that violates it.\n"
    "STATE READERS — grep every reader of any state this change writes or "
    "reinterprets; a new writer with an unmigrated reader is drift.\n"
    "EDGE/ERROR PATHS — empty, absent, permission-denied, mid-failure."
)

_VERDICT_FORMAT = (
    "OUTPUT FORMAT — respond with ONLY this JSON object, no prose, no fences:\n"
    '{"severity": "clean|warn|minor|major", '
    '"violations": ["<concrete violation>", ...], "suspicion": true|false}\n'
    'Only when an input you needed for this review was not provided to you, add the key '
    '"missing_input" to that object, with a string naming the input; otherwise leave the key out.'
)


def _review_prompt(slug: str, branch: str, traps: str) -> str:
    """First-pass reviewer prompt: REFUTE stance + the three lenses + the
    workspace's TRAPS.md (via _traps_block; absent/empty -> ''), with SIZE IS
    NOT DRIFT stated so a bare size complaint is not a 'major'."""
    return (
        f"Review the diff on branch {branch} for plan {slug}. Take a REFUTE "
        f"stance: assume the change is WRONG and try to prove it, through these "
        f"three lenses:\n{_REVIEW_LENSES}\n"
        f"SIZE IS NOT DRIFT: a large-but-faithful diff is not a finding; a "
        f"'major' verdict MUST cite at least one concrete violation."
        f"{traps}\n\n{_VERDICT_FORMAT}"
    )


class DriftVerdict(TypedDict):
    """One drift reviewer's parsed verdict. `missing_input` names an input the reviewer
    declared it needed and was not given; None (the default) means none was declared."""

    severity: str
    violations: list[str]
    suspicion: bool
    missing_input: str | None


def _parse_verdict(text: str) -> tuple[DriftVerdict, bool]:
    """Parse a reviewer verdict into ({severity, violations, suspicion, missing_input}, ok).

    Prose-wrapped JSON is recovered by slicing first '{' → last '}' before
    parsing (red-review F1: cheap models wrap the object in a sentence despite
    'no prose' — silently treating that as clean suppressed escalation with
    zero observability). Truly unparseable output or an unknown severity is
    fail-soft to a non-escalating 'clean' verdict (the drift report is
    ADVISORY; the raw text still lands as the comment) but returns ok=False so
    the caller LOGS AND LEDGERS the degradation — a meaning, never silence.
    A non-list ``violations`` is coerced to a one-item list, not dropped
    (red-review F3: coercing to [] mis-triggered the size-only downgrade and
    suppressed a legitimate escalation). An absent or null ``missing_input`` is
    None; any other value that is not a non-blank string is a malformed verdict
    and takes the same ok=False path."""
    candidate = _strip_fences(text)
    start, end = candidate.find("{"), candidate.rfind("}")
    if start != -1 and end > start:
        candidate = candidate[start:end + 1]
    try:
        data = json.loads(candidate)
    except (json.JSONDecodeError, ValueError):
        data = None
    missing = data.get("missing_input") if isinstance(data, dict) else None
    missing_ok = missing is None or (isinstance(missing, str) and bool(missing.strip()))
    if (not isinstance(data, dict) or data.get("severity") not in _REVIEW_SEVERITY
            or not missing_ok):
        return {"severity": "clean", "violations": [], "suspicion": False,
                "missing_input": None}, False
    raw = data.get("violations")
    if isinstance(raw, list):
        violations = [str(v) for v in raw]
    elif raw:
        violations = [str(raw)]
    else:
        violations = []
    return {"severity": data["severity"], "violations": violations,
            "suspicion": bool(data.get("suspicion", False)),
            "missing_input": None if missing is None else missing.strip()}, True


def _downgrade_unsupported_major(v: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """SIZE IS NOT DRIFT, structural: a 'major' citing ZERO concrete violations
    is an unsupported size complaint, not drift — downgrade to 'warn'
    (non-blocking) and tell the caller to log it. Returns (verdict, downgraded)."""
    if v["severity"] == "major" and not v["violations"]:
        return {**v, "severity": "warn"}, True
    return v, False


def _should_escalate(v: dict[str, Any]) -> bool:
    """Escalate at 'minor'+ OR on any reviewer-declared suspicion (B27 intent:
    not just confirmed findings)."""
    return _REVIEW_SEVERITY[v["severity"]] >= _ESCALATE_RANK or v["suspicion"]


def _record_drift_lesson(deps: GraphDeps, state: RunState, slug: str,
                         verdict: dict[str, Any] | None, skip_reason: str = "") -> None:
    """drift-lesson-writer (always on, no setting): on a plan's
    FINAL drift verdict append ONE DriftLesson (run_id from RunState, slug from the caller,
    text from the cited violations, capped) to the ledger run_planning reads. Unavailable,
    unreadable, input-missing, clean or violation-less verdicts write nothing and emit
    drift_lesson_skipped with the reason; a verdict whose typed missing_input is set takes
    precedence over its severity and violations. An OSError on write emits
    drift_lesson_write_failed and never raises into the run."""
    run_id = state["run_id"]
    severity = None if verdict is None else verdict["severity"]
    violations = ([] if verdict is None
                  else [v for v in verdict["violations"] if v.strip()])
    reason = skip_reason or (SKIP_REVIEW_UNREADABLE if verdict is None else "")
    if not reason and verdict["missing_input"] is not None:
        reason = SKIP_REVIEW_INPUT_MISSING
    if not reason and _REVIEW_SEVERITY[severity] <= _REVIEW_SEVERITY["clean"]:
        reason = SKIP_VERDICT_CLEAN
    if not reason and not violations:
        reason = SKIP_NO_VIOLATIONS
    detail: dict[str, Any] = {"severity": severity}
    if reason:
        if deps.ledger is not None:
            deps.ledger.append(kind=event_drift_lesson_skipped, run_id=run_id,
                               plan_slug=slug, detail={**detail, "reason": reason})
        return
    try:
        row = record_drift_lesson(deps.drift_lessons_path, run_id=run_id, slug=slug,
                                  violations=violations, now=deps.now)
    except OSError as exc:
        if deps.ledger is not None:
            deps.ledger.append(kind=event_drift_lesson_write_failed, run_id=run_id,
                               plan_slug=slug,
                               detail={**detail,
                                       "error": f"{type(exc).__name__}: {exc}"[:500]})
        return
    if deps.ledger is not None:
        deps.ledger.append(kind=event_drift_lesson_recorded, run_id=run_id, plan_slug=slug,
                           detail={**detail, "chars": len(row.lesson)})


def _mechcheck(state: RunState, slug: str, ws: Workspace) -> mechcheck.MechReport | None:
    """Layer 1 (SECOND-GATE-SPEC §1) mechanical scope check for one plan, fail-soft.
    Returns None (skip — no forced severity) when the plan contract or its
    pre-agent base sha is absent from state, or a workspace git read fails: Layer 1
    is the cheap in-review advisory pass; Layer 2 (loom.gate2, sibling plan) is the
    fail-closed ship-boundary guarantee. Reads the real git seam directly, like
    _revert_forbidden."""
    from loom.workspace.git import run_git

    plan_dict = state.get("plan_contracts", {}).get(slug)
    base_sha = state.get("base_shas", {}).get(slug)
    if plan_dict is None or base_sha is None:
        return None
    plan = PlanContract.model_validate(plan_dict)
    promised = [t for task in plan.tasks for t in task.tests_to_pass]
    try:
        return mechcheck.check(str(ws.path), base_sha, plan.allowed_files,
                               plan.forbidden_files, promised, run_git)
    except GitError:
        return None


def _note_drift_review_contract(deps: GraphDeps, state: RunState, slug: str,
                                rctx: ContextBundle, contract: str, tier: str) -> list[str]:
    """drift-review-contract-event: record ONE review_drift_contract_input for the `tier`
    ("first_pass" | "escalation") drift review call of `slug`, measured on the contract text in
    `rctx`. Observation only: an OSError on the write returns one run-log line and never raises
    into the review."""
    if deps.ledger is None:
        return []
    chars = reviewer_contract_chars(rctx, contract)
    try:
        deps.ledger.append(kind=event_review_drift_contract_input, run_id=state["run_id"],
                           plan_slug=slug,
                           detail={"tier": tier, "contract_supplied": chars > 0,
                                   "contract_chars": chars})
    except OSError as exc:
        return [f"drift review contract event not recorded ({slug}): "
                f"{type(exc).__name__}: {exc}"[:500]]
    return []


def _note_missing_review_input(deps: GraphDeps, state: RunState, slug: str,
                               declared: dict[str, str]) -> list[str]:
    """drift-verdict-missing-input: record ONE review_input_declared_missing for the drift
    review of `slug` when a reviewer tier declared a missing input (`declared`: tier -> input
    name); empty writes nothing. Observation only: an OSError on the write returns one run-log
    line and never raises into the review."""
    if not declared or deps.ledger is None:
        return []
    try:
        deps.ledger.append(
            kind=event_review_input_declared_missing, run_id=state["run_id"], plan_slug=slug,
            detail={"missing_inputs": {tier: name[:500] for tier, name in declared.items()}})
    except OSError as exc:
        return [f"missing review input event not recorded ({slug}): "
                f"{type(exc).__name__}: {exc}"[:500]]
    return []


def _wave_review(deps: GraphDeps, state: RunState) -> dict[str, Any]:
    """B27 tiered drift review. A first-pass reviewer (config().reviewer_model)
    judges the diff with a refute-stance, three-lens, TRAPS-armed prompt and
    returns a severity verdict. A verdict >= minor — or any declared suspicion —
    is re-judged EXACTLY ONCE by the stronger config().reviewer_escalation_model,
    and this call gets the same contract+diff context plus the first pass's
    violations; its verdict wins; if that call fails (result.is_error) the first
    verdict stands and a ledger event records the failure (the run keeps moving). A
    'major' citing zero concrete violations downgrades to 'warn' (logged,
    non-blocking) at each tier. The winning reviewer's raw text is the drift
    report — it lands as a PL COMMENT; Implementing -> In Review."""
    drift = dict(state.get("drift_reports", {}))
    logs: list[str] = []
    for slug in _active_wave(state):
        ref = state["plane_refs"][slug]
        wt = state["worktree_paths"][slug]
        ws = Workspace(path=Path(wt["path"]), branch=wt["branch"],
                       mode=wt["mode"], lease_id=wt["lease_id"])
        traps = _traps_block(str(ws.path))
        rplan_dict = state.get("plan_contracts", {}).get(slug)
        rcontract = ("" if rplan_dict is None
                     else PlanContract.model_validate(rplan_dict).model_dump_json())
        base = state.get("base_shas", {}).get(slug, "")
        head = state.get("commit_shas", {}).get(slug, "")
        try:
            from loom.workspace.git import run_git
            diff = (run_git(["-C", str(ws.path), "diff", base, head]).stdout
                    if base and head else "")
        except GitError:
            diff = ""
        rctx = build_reviewer_context(diff, rcontract, [],
                                      budget=config().ctx_budget_reviewer)
        first = _agent(deps, state, ws,
                       _review_prompt(slug, wt["branch"], traps) + "\n\n" + rctx.text,
                       model=config().reviewer_model, role="reviewer")
        logs.extend(_note_drift_review_contract(deps, state, slug, rctx, rcontract, "first_pass"))
        if first.is_error:
            # Red-review F2: an errored reviewer call must not masquerade as a
            # clean verdict with the CLI error text as the official drift
            # report — record the meaning and move on (advisory tier).
            if deps.ledger is not None:
                deps.ledger.append(kind="review_unavailable",
                                   run_id=state["run_id"], plan_slug=slug,
                                   detail={"error": first.text[:500]})
            logs.append(f"review unavailable ({slug}): first-pass call errored")
            drift[slug] = f"review unavailable: {first.text[:200]}"
            _record_drift_lesson(deps, state, slug, None, SKIP_REVIEW_UNAVAILABLE)
            _pl_transition(deps, ref["project_id"], ref["issue_id"],
                           "Implementing", "In Review")
            continue
        parsed, parse_ok = _parse_verdict(first.text)
        final_ok = parse_ok
        declared_missing: dict[str, str] = {}
        if parsed["missing_input"] is not None:
            declared_missing["first_pass"] = parsed["missing_input"]
        if not parse_ok:
            # Red-review F1: unparseable-to-clean was SILENT — now it carries
            # a meaning (log + ledger) while staying advisory-fail-soft.
            if deps.ledger is not None:
                deps.ledger.append(kind="review_unparseable",
                                   run_id=state["run_id"], plan_slug=slug,
                                   detail={"text": first.text[:500]})
            logs.append(f"review verdict unparseable ({slug}); treated clean, ledgered")
        verdict, downgraded = _downgrade_unsupported_major(parsed)
        if downgraded:
            logs.append(f"review downgraded unsupported major -> warn ({slug})")
        mech = _mechcheck(state, slug, ws)
        if mech is not None:
            verdict = {**verdict, "severity": mechcheck.forced_severity(mech, verdict["severity"])}
            if mech.has_violation:
                logs.append(f"mechcheck VIOLATION forces major ({slug})")
        winning_text = first.text
        if _should_escalate(verdict):
            logs.append(f"review escalating {slug} "
                        f"(severity={verdict['severity']}, suspicion={verdict['suspicion']})")
            cited = "\n".join(f"- {v}" for v in verdict["violations"]) or "(none cited)"
            esc = _agent(
                deps, state, ws,
                f"A first-pass reviewer flagged plan {slug} on branch {wt['branch']} "
                f"(severity={verdict['severity']}). Independently re-review the diff "
                f"with the same REFUTE stance and three lenses; your verdict is FINAL "
                f"and overrides theirs.\n{_REVIEW_LENSES}{traps}\n\n"
                f"FIRST-PASS VIOLATIONS (claims to check, not established facts):\n{cited}\n\n"
                f"{_VERDICT_FORMAT}\n\n{rctx.text}",
                model=config().reviewer_escalation_model, role="reviewer")
            logs.extend(_note_drift_review_contract(deps, state, slug, rctx, rcontract,
                                                    "escalation"))
            if esc.is_error:
                if deps.ledger is not None:
                    deps.ledger.append(kind="review_escalation_failed",
                                       run_id=state["run_id"], plan_slug=slug,
                                       detail={"first_severity": verdict["severity"]})
                logs.append(f"review escalation call failed ({slug}); first verdict stands")
            else:
                esc_parsed, esc_ok = _parse_verdict(esc.text)
                if esc_parsed["missing_input"] is not None:
                    declared_missing["escalation"] = esc_parsed["missing_input"]
                if not esc_ok:
                    if deps.ledger is not None:
                        deps.ledger.append(kind="review_unparseable",
                                           run_id=state["run_id"], plan_slug=slug,
                                           detail={"text": esc.text[:500],
                                                   "tier": "escalation"})
                    logs.append(f"escalated verdict unparseable ({slug}); ledgered")
                verdict, esc_down = _downgrade_unsupported_major(esc_parsed)
                final_ok = esc_ok
                if esc_down:
                    logs.append(f"review downgraded unsupported major -> warn ({slug}, escalated)")
                winning_text = esc.text
                logs.append(f"review escalated verdict wins ({slug}, severity={verdict['severity']})")
        if mech is not None:
            verdict = {**verdict, "severity": mechcheck.forced_severity(mech, verdict["severity"])}
            winning_text = winning_text + mechcheck.render(mech)
        logs.extend(_note_missing_review_input(deps, state, slug, declared_missing))
        _record_drift_lesson(deps, state, slug, verdict,
                             "" if final_ok else SKIP_REVIEW_UNREADABLE)
        drift[slug] = winning_text
        deps.plane.create_comment(
            ref["project_id"], ref["issue_id"],
            f"<p><b>drift report ({escape(slug)})</b></p><p>{escape(winning_text)}</p>")
        _pl_transition(deps, ref["project_id"], ref["issue_id"], "Implementing", "In Review")
    return {"drift_reports": drift, "log": _log(state, *logs, f"wave {state['wave_index']} reviewed")}


def _resolve_ship_approval(state: RunState,
                           emit: Callable[[str, dict[str, Any]], None] | None) -> str:
    """per-project-approval-policy: the effective ship-approval mode for this wave. A
    per-project policy on the typed RunBrief (state['brief'].approval_policy) WINS and
    fires ONE typed event naming source='project'; absent it, config().ship_approval is
    returned unchanged with NO event -- byte-identical to the global-only default."""
    policy = (state.get("brief") or {}).get("approval_policy")
    if policy:
        if emit is not None:
            emit(event_ship_approval_policy_resolved,
                 {"source": "project", "policy": str(policy)})
        return str(policy)
    return config().ship_approval


def _wave_gate(deps: GraphDeps, state: RunState) -> dict[str, Any]:
    """§3.2: re-reads the CURRENT PL state of every wave issue on EVERY entry.
    ship_approval == 'auto' (exact string, E11) self-approves through the choke
    point; otherwise interrupt for plans not yet Approved."""
    approvals = dict(state.get("approvals", {}))
    approved_commits = dict(state.get("approved_commits", {}))
    logs: list[str] = []

    def _emit(kind: str, detail: dict[str, Any]) -> None:
        if deps.ledger is not None:
            deps.ledger.append(kind=kind, run_id=state["run_id"], detail=detail)

    approval_mode = _resolve_ship_approval(state, _emit)
    while True:
        pending: list[str] = []
        for slug in _active_wave(state):
            if slug in state.get("failed_plans", []):
                continue  # smoke/work-failed at execute: Blocked, never approved
            ref = state["plane_refs"][slug]
            name = _issue_state_name(deps, ref["project_id"], ref["issue_id"])
            if name == "Approved":
                approvals[slug] = True
                with Session(deps.engine) as session:
                    gate = session.get(Run, state["run_id"]).pending_gate or {}
                approved_commits[slug] = gate.get("owner_approved_commits", {}).get(
                    ref["issue_id"], "")
                continue
            if approval_mode == "auto":
                _pl_transition(deps, ref["project_id"], ref["issue_id"], name, "Approved")
                approvals[slug] = True
                logs.append(f"auto-approved {slug} (SHIP_APPROVAL=auto)")
            else:
                pending.append(ref["issue_id"])
        if not pending:
            return {"approvals": approvals, "approved_commits": approved_commits,
                    "log": _log(state, *logs)}
        interrupt({"kind": "ship_gate", "issue_id": pending[0], "issue_ids": pending})


def _wave_red_review(deps: GraphDeps, state: RunState) -> dict[str, Any]:
    """B45 red-review, wired STRICTLY between wave_gate (Approved) and wave_ship.
    Per approved, not-yet-failed plan: reconstruct the diff and invoke the fresh-
    context reviewer node (review_wave) through the deps.run_agent seam (quota-
    recorded, §6.2). Route by each finding's OWN typed disposition (review._DISPOSITION
    -- a dict lookup, never a substring scan): block_ship (HIGH) runs ONE bounded
    implementer repair round then re-reviews -- still-HIGH fails the PLAN as work
    (Approved->Blocked, into failed_plans, which wave_ship skips), so a HIGH finding
    cannot reach ship by construction; pr_body_note (MEDIUM) rides a typed
    review_notes[slug] field into the PR body; log (LOW) emits a typed ledger event
    only. A malformed/unavailable reviewer (ReviewError) is fail-soft advisory (ledger
    review_unavailable, ship proceeds), mirroring _wave_review's F2 disposition."""
    from loom.workspace.git import GitError, run_git

    notes = dict(state.get("review_notes", {}))
    shas = dict(state.get("commit_shas", {}))
    failed = list(state.get("failed_plans", []))
    drops = dict(state.get("plan_drop_reasons", {}))
    logs: list[str] = []

    def _transport(ws_, prompt, *, model, **kw):  # one quota row per call (§6.2)
        result = deps.run_agent(ws_, prompt, model=model, sleep=deps.sleep)
        with Session(deps.engine) as session:
            record_quota(session, user_id=state["user_id"], run_id=state["run_id"],
                         input_tokens=result.usage.input_tokens, input_chars=len(prompt),
                         output_tokens=result.usage.output_tokens,
                         cache_read_input_tokens=result.usage.cache_read_input_tokens,
                         cache_creation_input_tokens=result.usage.cache_creation_input_tokens,
                         role="reviewer", model=model, now=deps.now)
        return result

    def _diff(ws_, base, head):
        try:
            return (run_git(["-C", str(ws_.path), "diff", base, head]).stdout
                    if base and head else "")
        except GitError:
            return ""

    def _review(ws_, plan, base, head, slug):
        return review_wave(_diff(ws_, base, head), plan, ws_, transport=_transport,
                           model=config().reviewer_escalation_model)

    for slug in _active_wave(state):
        if slug in failed:
            continue
        ref = state["plane_refs"][slug]
        wt = state["worktree_paths"][slug]
        ws = Workspace(path=Path(wt["path"]), branch=wt["branch"],
                       mode=wt["mode"], lease_id=wt["lease_id"])
        plan = PlanContract.model_validate(state["plan_contracts"][slug])
        base = state.get("base_shas", {}).get(slug, "")
        try:
            findings = _review(ws, plan, base, shas.get(slug, ""), slug)
        except ReviewError as exc:
            if deps.ledger is not None:
                deps.ledger.append(kind="review_unavailable", run_id=state["run_id"],
                                   plan_slug=slug, detail={"error": str(exc)[:500]})
            logs.append(f"red-review unavailable ({slug}); advisory, ship proceeds")
            continue
        for f in findings:
            if f.disposition == "pr_body_note":
                notes.setdefault(slug, []).append(f"{f.file}: {f.claim}")
            elif f.disposition == "log" and deps.ledger is not None:
                deps.ledger.append(kind="review_low_finding", run_id=state["run_id"],
                                   plan_slug=slug, detail={"file": f.file, "claim": f.claim})
        if not any(f.disposition == "block_ship" for f in findings):
            logs.append(f"red-review clean-to-ship ({slug})")
            continue
        highs = [f for f in findings if f.disposition == "block_ship"]
        if deps.ledger is not None:
            deps.ledger.append(kind="review_high_repair", run_id=state["run_id"],
                               plan_slug=slug, detail={"count": len(highs)})
        _agent(deps, state, ws,
               "An independent red-review found HIGH-severity findings that block "
               "ship. Fix EVERY one without changing unrelated behavior. Findings:\n"
               + "\n".join(f"- {f.file}: {f.claim} -> {f.scenario}" for f in highs)
               + f"\n\nPlan contract:\n{plan.model_dump_json()}",
               model=config().implementer_model, role="implementer")
        committed = deps.commit_workspace(
            str(ws.path), f"Repair {slug} after red-review (run {state['run_id']})")
        _note_commit_adoption(deps, state, slug, str(ws.path), committed,
                              shas.get(slug, ""), stage="red_review_repair")
        shas[slug] = deps.head_sha(str(ws.path))
        try:
            re_findings = _review(ws, plan, base, shas[slug], slug)
        except ReviewError as exc:
            if deps.ledger is not None:
                deps.ledger.append(kind="review_unavailable", run_id=state["run_id"],
                                   plan_slug=slug, detail={"error": str(exc)[:500]})
            logs.append(f"red-review re-review unavailable ({slug}); advisory")
            continue
        still = [f for f in re_findings if f.disposition == "block_ship"]
        if still:
            if deps.ledger is not None:
                deps.ledger.record_failure(failure_class="work", run_id=state["run_id"],
                                           plan_slug=slug,
                                           detail={"error": "red-review HIGH persists after repair"})
            _pl_transition(deps, ref["project_id"], ref["issue_id"], "Approved", "Blocked")
            deps.plane.create_comment(
                ref["project_id"], ref["issue_id"],
                "<p><b>work failure at red-review</b></p>"
                f"<p>{escape('; '.join(f.claim for f in still))}</p>")
            _note_plan_drop(deps, state, slug, "red_review_high_persists", drops)
            failed.append(slug)
            logs.append(f"plan {slug} failed (work): red-review HIGH persists after repair")
        else:
            logs.append(f"red-review HIGH repaired ({slug}); ship proceeds")
    out: dict[str, Any] = {"review_notes": notes, "commit_shas": shas, "failed_plans": failed,
                           "log": _log(state, *logs, f"wave {state['wave_index']} red-reviewed")}
    out["plan_drop_reasons"] = drops
    return out


def _classify_ship_failure(exc: BaseException) -> str | None:
    """§6.1 disposition. Ship-domain types (the ShipError hierarchy,
    EnvironmentFailureError) are classified here; the shared taxonomy —
    GitError's text-split, transport/resource — defers to the ONE classifier
    (loom.core.failures.classify_failure, B40) so no second mapping can drift.
    Unknown types return None and the caller re-raises them loud."""
    if isinstance(exc, ship.CIPollDeadline):
        return "resource"
    if isinstance(exc, ship.CIBlocked):
        return "work"
    if isinstance(exc, (EnvironmentFailureError, ship.UnrecognizedCIConclusion,
                        ship.GitHubAPIError)):
        return "environment"
    if isinstance(exc, ship.ShipError):  # e.g. empty token → re-auth remedy
        return "resource"
    if isinstance(exc, (ResourceUnavailableError, httpx.TransportError, GitError)):
        return classify_failure(exc)
    return None


def _lease_dict(state: RunState, slug: str, wt: dict[str, Any]) -> dict[str, Any]:
    mirror = ""
    if wt.get("mode") == "worktree":
        mirror = str(mirror_path(state["repo_url"], state["user_id"], config().loom_home))
    return {"repo_url": state["repo_url"], "mirror": mirror,
            "user_id": state["user_id"], "run_id": state["run_id"], "slug": slug,
            "path": wt["path"], "branch": wt["branch"], "mode": wt.get("mode", "worktree"),
            "id": wt.get("lease_id") or "lease"}


def _consult_merge_policy(workspace: str, tier_config=None, *, approval_mode: str,
                          emit: Callable[[str, dict[str, Any]], None] | None = None):
    """B1: read the evidence.json the gate2 subprocess wrote into ``workspace``,
    derive the merge tier (loom.ship.merge_policy.decide, the ONE call site), and
    append the typed decision to that bundle via the gate2 evidence writer. Fail-safe:
    a missing/unreadable bundle -> None (no decision, no append), ship proceeds
    exactly as before. ``tier_config`` None -> the pre-existing hardcoded default
    (byte-identical). When ``approval_mode`` (the run's resolved ship-approval policy, from
    _resolve_ship_approval) is 'auto', an ineligible operator_gate-tier decision is
    self-approved at consult time: the true decision stays in the audit bundle, one typed
    merge_policy_auto_approved event fires, and the RETURNED decision is marked eligible so
    the ship node proceeds."""
    bundle = gate2_evidence.read_bundle(workspace)
    if bundle is None:
        return None
    decision = _merge_decide(bundle, tier_config or _load_tier_config())
    gate2_evidence.append_merge_decision(workspace, decision.model_dump())
    # deterministic-merge-policy-hold-resume (a): when the run's resolved approval policy is
    # auto, a standing operator_gate-tier plan is self-approved at consult time. The TRUE
    # (ineligible) decision stays in the audit bundle above; one typed event names
    # the auto-approval; the RETURNED decision is marked eligible so the ship node
    # proceeds with NO external mirror write. Inert (byte-identical) otherwise.
    if (not decision.eligible and decision.tier == TIER_OPERATOR_GATE
            and approval_mode == "auto"):
        if emit is not None:
            emit(event_merge_policy_auto_approved,
                 {"tier": decision.tier,
                  "reason": "auto ship-approval policy: standing approval"})
        return decision.model_copy(update={"eligible": True})
    return decision


def _merge_policy_hold(deps: GraphDeps, state: RunState, slug: str, reason: str) -> str:
    """Return the owner-approved commit when it is exactly what would be pushed (the
    worktree HEAD and the lease branch tip); otherwise hold the run for the operator."""
    ref = state["plane_refs"][slug]
    wt = state["worktree_paths"][slug]
    approved = state.get("approved_commits", {}).get(slug, "")
    if approved:
        from loom.workspace.git import run_git

        try:
            heads = run_git(["-C", wt["path"], "rev-parse", "HEAD",
                             f"refs/heads/{wt['branch']}"]).stdout.split()
            if heads == [approved, approved]:
                return approved
            reason = (f"{reason}; the commit changed after approval: "
                      f"approved {approved}, now {heads[1]}")
        except GitError as exc:
            reason = f"{reason}; approved commit could not be checked: {exc}"
    _pause(deps, state["run_id"], ref["project_id"], ref["issue_id"],
           return_state="Approved", reason=reason)
    raise ResourceUnavailableError(
        "ship", reason, pending_gate={"kind": MERGE_POLICY_HOLD_KIND})


def _resolve_merge_tier(state: RunState,
                        emit: Callable[[str, dict[str, Any]], None] | None) -> Any:
    """merge-policy-tier-per-project: the per-project TierConfig -- the brief's
    risk_tier (config_answers, carried on state['brief']) else loom's
    plan-config.yaml risk_tier else the conservative default -- with ONE typed
    merge_policy_tier_resolved naming the source. Inert (the pre-existing default,
    NO event) unless BOTH MERGE_GATE_DETERMINISTIC and MERGE_POLICY=enforce are set."""
    if not config().merge_gate_deterministic or config().merge_policy != "enforce":
        return _load_tier_config()
    from loom.plan.config import PlanConfigError, load_plan_config

    brief_tier = (state.get("brief") or {}).get("risk_tier")
    try:
        loom_tier = load_plan_config().risk_tier
    except PlanConfigError as exc:
        loom_tier = None
        if emit is not None:
            emit(event_merge_policy_tier_resolved,
                 {"source": "loom_config_error", "error": str(exc)[:300]})
    tier_config, source, risk_tier = _resolve_tier_config(brief_tier, loom_tier)
    if emit is not None:
        emit(event_merge_policy_tier_resolved,
             {"source": source, "risk_tier": risk_tier,
              "tier_config": tier_config.model_dump()})
    return tier_config


def _diff_changed_files(path: str, base: str, head: str) -> list[str]:
    """Repo-relative paths changed between base and head, through the same git
    seam as the neighboring ship helpers. Deletions are INCLUDED (no
    --diff-filter) so a deleted .py file reaches the wiring census and fails it
    loud; empty when either sha is missing or the path is not a valid git repo."""
    from loom.workspace.git import GitError, run_git

    if not (base and head):
        return []
    try:
        out = run_git(["-C", path, "diff", "--name-only", base, head]).stdout
    except GitError:
        return []
    return [ln for ln in out.splitlines() if ln]


def _diff_base_sources(path: str, base: str,
                       changed_files: list[str]) -> dict[str, str | None] | None:
    """Source text of every changed ``*.py`` file at ``base`` (``git show
    base:path``), None per file the diff CREATED (no blob at base), through the
    same git seam as the neighboring ship helpers. None overall when ``base`` is
    missing — the census then falls back to its whole-file (legacy) mode."""
    from loom.workspace.git import GitError, run_git

    if not base:
        return None
    out: dict[str, str | None] = {}
    for rel in changed_files:
        if not rel.endswith(".py"):
            continue
        try:
            out[rel] = run_git(["-C", path, "show", f"{base}:{rel}"]).stdout
        except GitError:
            out[rel] = None
    return out


def _diff_text(path: str, base: str, head: str) -> str | None:
    """The unified diff between base and head (the census reads its ADDED lines
    for by-name references); None when either sha is missing or git fails."""
    from loom.workspace.git import GitError, run_git

    if not (base and head):
        return None
    try:
        return run_git(["-C", path, "diff", base, head]).stdout
    except GitError:
        return None


def _tracked_test_files(path: str) -> list[str] | None:
    """library-test-credit-tracked-tests: repo-relative ``*.py`` paths tracked in the RUN'S
    OWN worktree index (``git ls-files -- '*.py'``), through the same git seam as the
    neighboring ship helpers (never a human checkout). None when git fails; the caller
    emits the typed skip."""
    from loom.workspace.git import GitError, run_git

    try:
        out = run_git(["-C", path, "ls-files", "--", "*.py"]).stdout
    except GitError:
        return None
    return [ln for ln in out.splitlines() if ln]


def _library_deliverable_declared(state: RunState) -> bool:
    """brief-library-deliverable-declaration: the run brief's typed library_deliverable
    (exact `is True` on the typed field); absent/None brief or a legacy brief == False."""
    return (state.get("brief") or {}).get("library_deliverable") is True


def _wiring_refusal(changed_files: list[str], repo_root: str,
                    plan: PlanContract, slug: str, *,
                    program_downstream: frozenset[str] = frozenset(),
                    program_nodes: frozenset[str] = frozenset(),
                    emit: Callable[[str, tuple[str, ...]], None] | None = None,
                    base_sources: dict[str, str | None] | None = None,
                    diff_text: str | None = None,
                    library_deliverable: bool = False,
                    credit_emit: Callable[[str, str, str], None] | None = None,
                    tracked_files: list[str] | None = None,
                    tracked_skip_emit: Callable[[str, str], None] | None = None,
                    ) -> WiringGateRefusal | None:
    """Run the AST wiring census (loom.wiring_census, PURE) over the plan's diff
    *.py files. A WiringCensusError (unparseable/deleted file) is a fail-loud
    refusal (reason 'census_unanalyzable'), never a silent pass. Otherwise every
    ORPHAN non-test public symbol must be excused by a wiring_consumers entry
    whose inventory_tag is set and whose symbol equals the orphan's symbol OR its
    module path (exact set membership over typed fields — never regex); any
    unexcused orphan is a refusal naming every such 'module::symbol' (sorted). No
    orphans (all wired, all tagged, or no new symbols) -> None. ``base_sources``
    / ``diff_text`` (the ship path supplies both) narrow the census to the
    symbols the diff ADDED and count by-name references on added production
    lines as wiring (run 75cd5e59: pre-existing ``cli``/``daily_summary_cmd``
    and a ``cli.add_command(contract)``-registered command were refused).
    library-deliverable-test-use-credit: when ``library_deliverable`` is True AND
    config().wiring_library_test_credit, each still-unexcused orphan that a changed test
    file uses beyond importing it (loom.wiring_census.symbols_used_by_tests) is credited
    — ``credit_emit(module, symbol, test_file)`` once per credit, sorted — and dropped
    from the refusal. Off, or no declaration: byte-identical.
    library-test-credit-tracked-tests: ``tracked_files`` (the worktree's tracked *.py)
    widens the credit to unchanged tracked tests; an unparseable one is reported via
    ``tracked_skip_emit(test_file, error)`` and neither credits nor refuses."""
    try:
        census = wiring_census(changed_files, repo_root,
                               base_sources=base_sources, diff_text=diff_text)
    except WiringCensusError as exc:
        return WiringGateRefusal(slug, "census_unanalyzable", (),
                                 f"wiring census could not analyze the diff: {exc}")
    excuse = program_downstream | program_nodes
    if excuse:
        # program-dag-aware-wiring-spare: in a program run an orphan is spared ONLY
        # when its declared future consumer (inventory_tag) is a REAL downstream in
        # this program — a later WAVE of this run (program_downstream) OR a typed
        # downstream PROGRAM node on the RunBrief (program_nodes). A tag naming
        # nothing does NOT excuse — the #421 dead-code guard is preserved.
        tagged = {wc.symbol for wc in plan.wiring_consumers
                  if wc.inventory_tag in excuse}
    else:
        # single-issue / non-program run: unchanged — any inventory_tag excuses.
        tagged = {wc.symbol for wc in plan.wiring_consumers if wc.inventory_tag is not None}
    remaining = [v for v in census.orphans
                 if v.symbol not in tagged and v.module not in tagged]
    if remaining and library_deliverable and config().wiring_library_test_credit:
        try:
            credited = symbols_used_by_tests(
                changed_files, repo_root, [(v.module, v.symbol) for v in remaining],
                tracked_files=tracked_files or (), skip_emit=tracked_skip_emit)
        except WiringCensusError as exc:
            return WiringGateRefusal(slug, "census_unanalyzable", (),
                                     f"wiring census could not analyze the diff: {exc}")
        if credit_emit is not None:
            for (module, symbol), test_file in sorted(credited.items()):
                credit_emit(module, symbol, test_file)
        remaining = [v for v in remaining if (v.module, v.symbol) not in credited]
    unexcused = tuple(sorted(f"{v.module}::{v.symbol}" for v in remaining))
    if unexcused:
        return WiringGateRefusal(
            slug, "orphan_unexcused", unexcused,
            "orphan symbols lack a wiring inventory_tag: " + ", ".join(unexcused))
    # wiring-excuse-downstream-program-nodes: one typed event per orphan spared
    # SPECIFICALLY by a downstream PROGRAM node (never silent) — names the symbol and
    # the excusing node id(s). Fires only when program_nodes is non-empty, so the
    # later-wave and ad-hoc paths are byte-identical (no emit).
    if emit is not None and program_nodes:
        for v in census.orphans:
            nodes = tuple(sorted(
                wc.inventory_tag for wc in plan.wiring_consumers
                if wc.inventory_tag in program_nodes
                and wc.symbol in (v.symbol, v.module)))
            if nodes:
                emit(v.symbol, nodes)
    return None


def _ship_red_repair_round(deps: GraphDeps, state: RunState, workspace: Workspace,
                           plan: PlanContract, slug: str, ref: dict[str, str],
                           blocked: ship.CIBlocked, *, prior_sha: str) -> tuple[str | None, str, str]:
    """ship-red-same-branch-repair: ONE repair round on the SAME worktree/branch. It
    feeds the red-check evidence (message plus the existing job-log tail capture, when
    carried) to the implementer role through _agent, reverts forbidden drift, commits,
    then re-runs the EXISTING _prepush_gate on the repaired head. Returns (sha, "", "")
    to push, or (None, typed reason, gate output); a refused head is never pushed.
    prior_sha is the red-checked head; an agent-made commit off it is adopted
    (commit_adopted, stage ship_red_repair), and only a repair that leaves both the tree
    and HEAD unchanged is refused. A dependency newly declared vs prior_sha that is a near
    miss of a well-known name is refused (ship_repair.REFUSED_NEAR_MISS_DEP, via
    _refuse_near_miss_deps) and never pushed. A newly declared dependency first released
    < dep_guard.MIN_DEPENDENCY_AGE_DAYS ago is refused the same way with
    ship_repair.REFUSED_TOO_YOUNG_DEP."""
    evidence = str(blocked)
    if blocked.log_tail is not None:
        evidence += f"\n\nFailing job log tail:\n{blocked.log_tail}"
    elif blocked.log_tail_reason is not None:
        evidence += f"\n\n(job log tail unavailable: {blocked.log_tail_reason})"
    ws_path = str(workspace.path)
    _agent(deps, state, workspace,
           "The pull request's CI checks went red after push. Fix the failure on "
           "this SAME branch without changing unrelated behavior. Red-check "
           f"evidence:\n{evidence}\n\nPlan contract:\n{plan.model_dump_json()}",
           model=config().implementer_model, role="implementer")
    _revert_forbidden(deps, workspace, plan, slug, ref)
    committed = deps.commit_workspace(
        ws_path, f"Ship red-check repair {slug} (run {state['run_id']})")
    adopted = _note_commit_adoption(deps, state, slug, ws_path, committed, prior_sha,
                                    stage="ship_red_repair")
    if not committed and adopted is None:
        return None, ship_repair.REFUSED_NO_CHANGE, ""
    head = deps.head_sha(ws_path)
    gate_ok, repaired_sha, gate_output, _gate_logs = _prepush_gate(
        deps, state, workspace, plan, slug, ref)
    if not gate_ok:
        return None, ship_repair.REFUSED_PREPUSH, gate_output
    if _guard_frozen(deps, state, ws_path, state.get("base_shas", {}).get(slug, ""), slug,
                     stage="ship_red_repair"):
        handed_on = deps.head_sha(ws_path)
    else:
        handed_on = repaired_sha or head
    refusal = _repair_head_refusal(deps, state, ws_path, plan, slug, prior_sha=prior_sha,
                                   new_sha=handed_on, stage="ship_red_repair")
    if refusal is not None:
        return None, refusal.reason, refusal.detail
    near_miss = _refuse_near_miss_deps(deps, state, ws_path, prior_sha, slug,
                                       ref["project_id"], ref["issue_id"], "Approved")
    if near_miss is not None:
        token = (ship_repair.REFUSED_TOO_YOUNG_DEP
                 if isinstance(near_miss, TooYoungDependencyError)
                 else ship_repair.REFUSED_NEAR_MISS_DEP)
        return None, token, str(near_miss)
    return handed_on, "", ""


def _pushed_head_for_ci(deps: GraphDeps, run_id: str, slug: str, ws_path: str,
                        recorded: str) -> str:
    """ship-ci-wait-binds-pushed-head (SHIP_CI_WAIT_PUSHED_HEAD, dark): the sha the CI wait
    polls is the run workspace's HEAD as pushed (push_branch pushes the lease branch tip),
    read through the head_sha seam in the ISOLATED run workspace. A head differing from the
    recorded commit emits ONE typed divergence event; an unreadable/empty head emits a typed
    fallback and returns the recorded commit (No-silent-seams). Never writes commit_shas."""
    try:
        pushed = deps.head_sha(ws_path)
    except GitError as exc:
        reason, error = "head_sha_read_failed", error_tail(str(exc))[0]
    else:
        if pushed:
            if pushed != recorded and deps.ledger is not None:
                deps.ledger.append(
                    kind=event_ship_ci_wait_pushed_head_diverged, run_id=run_id,
                    plan_slug=slug, detail={"recorded_sha": recorded, "pushed_sha": pushed})
            return pushed
        reason, error = "head_sha_empty", ""
    if deps.ledger is not None:
        deps.ledger.append(
            kind=event_ship_ci_wait_pushed_head_unresolved, run_id=run_id, plan_slug=slug,
            detail={"recorded_sha": recorded, "reason": reason, "error": error})
    return recorded


def _wave_ship(deps: GraphDeps, state: RunState) -> dict[str, Any]:
    """The §4 ship seam per plan: push → open_pr → wait_ci_green → merge_pr,
    then Approved → Shipped. Failure mapping per §6.1; idempotent on re-run
    (already-Shipped issues are skipped by live PL state)."""
    run_id = state["run_id"]
    shipped = list(state.get("shipped", []))
    failed = list(state.get("failed_plans", []))
    drops = dict(state.get("plan_drop_reasons", {}))
    commit_shas = dict(state.get("commit_shas", {}))
    logs: list[str] = []
    # program-dag-aware-wiring-spare: declared downstream issues of THIS program
    # run's DAG = plans in LATER waves (they run after the current wave, so a
    # foundation symbol tagged for one of them is legitimately unwired-yet).
    # Empty for ad-hoc runs (no program_id) -> the wiring gate stays byte-identical.
    program_downstream: frozenset[str] = frozenset()
    if state.get("program_id"):
        program_downstream = frozenset(
            s for w in state["waves"][state["wave_index"] + 1:] for s in w)
    # wiring-excuse-downstream-program-nodes: ALSO carry THIS run's typed downstream
    # PROGRAM nodes (separate program-DAG issues on the RunBrief, not later waves) so a
    # foundation symbol consumed only by a downstream node is excused. Absent/None brief
    # or empty program_downstream -> empty set -> byte-identical to today (ad-hoc runs).
    program_nodes: frozenset[str] = frozenset(
        x for n in (state.get("brief") or {}).get("program_downstream", [])
        for x in (n.get("node_id"), n.get("issue_id")) if x)
    for slug in _active_wave(state):
        if slug in failed:
            logs.append(f"skipping {slug}: failed at execute (work)")
            continue
        ref = state["plane_refs"][slug]
        project_id, issue_id = ref["project_id"], ref["issue_id"]
        name = _issue_state_name(deps, project_id, issue_id)
        if name == "Shipped":  # replayed after a mid-wave pause — already done
            if slug not in shipped:
                shipped.append(slug)
            continue
        with Session(deps.engine) as session:
            run = session.get(Run, run_id)
            paused = issue_id in (run.pause_state or {})
        if paused and name == "Blocked":
            _resume_issue(deps, run_id, project_id, issue_id)
            logs.append(f"resumed {slug} from pause")
        wt = state["worktree_paths"][slug]

        # Layer-2 second gate (SECOND-GATE-SPEC §2) — strictly after approval,
        # strictly before push. An out-of-process re-check of the diff boundary
        # (shares zero code with loom.core). A non-zero exit is a WORK failure of
        # the PLAN: Approved→Blocked with the gate2 report as the block comment,
        # slug into failed_plans, NO push — mirroring the import-smoke work-failure
        # disposition (wave_execute), never a dull terminal 'failed'.
        plan = PlanContract.model_validate(state["plan_contracts"][slug])

        # census-create-entries-in-allowed-files: the boundary allowed_files is the
        # plan's allowed_files UNIONED with every WRITE-mode (create/modify)
        # file_census entry — regardless of on-disk existence — so a node whose sole
        # census entry is a file it was asked to CREATE no longer trips its own
        # BOUNDARY (node 7a6b42f4). Typed census rides end-to-end; this union is
        # orchestrator CODE (the allowed_files_extra pattern), never model-restated.
        _boundary_allowed = list(dict.fromkeys(
            [*plan.allowed_files, *census_write_paths(plan.file_census)]))
        gate2_code, gate2_report = deps.run_gate2(wt["path"], {
            "slug": slug,
            "base_sha": state.get("base_shas", {}).get(slug),
            "allowed_files": _boundary_allowed,
            "forbidden_files": plan.forbidden_files,
        })
        if gate2_code != 0:
            if gate2_code == EXIT_BOUNDARY and deps.ledger is not None:
                _dropped = census_dropped_entries(plan.file_census, _boundary_allowed)
                if _dropped:
                    deps.ledger.append(
                        kind=event_gate2_boundary_census_dropped, run_id=run_id,
                        plan_slug=slug,
                        detail={"dropped_census": _dropped,
                                "boundary_allowed_files": _boundary_allowed})
            if deps.ledger is not None:
                deps.ledger.record_failure(failure_class="work", run_id=run_id,
                                           plan_slug=slug, detail={"error": gate2_report})
            _pl_transition(deps, project_id, issue_id, "Approved", "Blocked")
            deps.plane.create_comment(
                project_id, issue_id,
                f"<p><b>work failure at gate2</b></p><p>{escape(gate2_report)}</p>")
            _note_plan_drop(deps, state, slug, "gate2_refused", drops)
            failed.append(slug)
            logs.append(f"plan {slug} failed (work): gate2 exit {gate2_code}")
            continue

        # wave-gate-orphan-refuse-ship: AST wiring census over this plan's diff
        # *.py files — strictly AFTER a passing gate2, strictly before push.
        # ORDERING IS DELIBERATE (2026-08-17): gate2 is the boundary/security
        # layer and must speak first — a forbidden-file breach is reported as a
        # BREACH, never re-labeled as an orphan-symbol wiring failure by a
        # quality gate that happens to see the same diff. An unexcused orphan
        # symbol — or a diff file the census cannot analyze — REFUSES ship,
        # failing the PLAN as work (Approved->Blocked, into failed_plans, NO
        # push), mirroring the gate2 disposition above.
        def _excused(symbol: str, nodes: tuple[str, ...], _slug: str = slug) -> None:
            if deps.ledger is not None:
                deps.ledger.append(
                    kind=event_wiring_excused_by_downstream_program_node,
                    run_id=run_id, plan_slug=_slug,
                    detail={"symbol": symbol, "downstream_nodes": list(nodes),
                            "program_id": state.get("program_id")})

        def _credited(module: str, symbol: str, test_file: str, _slug: str = slug) -> None:
            if deps.ledger is not None:
                deps.ledger.append(
                    kind=event_wiring_library_test_use_credited,
                    run_id=run_id, plan_slug=_slug,
                    detail={"module": module, "symbol": symbol, "test_file": test_file,
                            "program_id": state.get("program_id")})

        _base_sha = state.get("base_shas", {}).get(slug, "")
        _head_sha = state["commit_shas"].get(slug, "")
        _changed = _diff_changed_files(wt["path"], _base_sha, _head_sha)
        _dtext = _diff_text(wt["path"], _base_sha, _head_sha)

        def _tracked_skipped(test_file: str, error: str, _slug: str = slug,
                             reason: str = "tracked_test_unparseable") -> None:
            if deps.ledger is not None:
                deps.ledger.append(
                    kind=event_wiring_library_test_tracked_skipped,
                    run_id=run_id, plan_slug=_slug,
                    detail={"test_file": test_file, "reason": reason, "error": error,
                            "program_id": state.get("program_id")})

        _tracked: list[str] = []
        if config().wiring_library_test_credit and _library_deliverable_declared(state):
            _listed = _tracked_test_files(wt["path"])
            if _listed is None:
                _tracked_skipped("", "git ls-files failed in the run worktree",
                                 reason="tracked_list_unavailable")
            else:
                _tracked = _listed
        _wref = _wiring_refusal(
            _changed, wt["path"], plan, slug, program_downstream=program_downstream,
            program_nodes=program_nodes, emit=_excused,
            base_sources=_diff_base_sources(wt["path"], _base_sha, _changed),
            diff_text=_dtext, library_deliverable=_library_deliverable_declared(state),
            credit_emit=_credited, tracked_files=_tracked,
            tracked_skip_emit=_tracked_skipped)
        if _wref is not None:
            if deps.ledger is not None:
                deps.ledger.record_failure(
                    failure_class="work", run_id=run_id, plan_slug=slug,
                    detail={"reason": _wref.reason, "orphans": list(_wref.orphans),
                            "error": _wref.detail})
            _pl_transition(deps, project_id, issue_id, "Approved", "Blocked")
            deps.plane.create_comment(
                project_id, issue_id,
                f"<p><b>work failure at wiring gate ({escape(_wref.reason)})</b></p>"
                f"<p>{escape(_wref.detail)}</p>")
            _note_plan_drop(deps, state, slug, "wiring_gate_refused", drops)
            failed.append(slug)
            logs.append(f"plan {slug} refused (wiring): {_wref.detail}")
            continue

        # named-deliverable-diff-guard: strictly AFTER the wiring gate, strictly
        # before the merge-policy consult. Every WRITE-mode file_census deliverable
        # the plan declared must appear in _changed (the same authoritative base->head
        # changeset gate2/wiring use). An absent deliverable is a partial delivery ->
        # refuse ship as WORK (Approved->Blocked, into failed_plans, NO push),
        # mirroring the gate2/wiring dispositions above; one typed event per absent
        # deliverable. DARK behind NAMED_DELIVERABLE_GUARD -> inert when off.
        if config().named_deliverable_guard:
            _absent = census_absent_deliverables(plan.file_census, _changed)
            if _absent:
                if deps.ledger is not None:
                    for _path in _absent:
                        deps.ledger.append(
                            kind=event_ship_deliverable_absent, run_id=run_id,
                            plan_slug=slug,
                            detail={"deliverable": _path, "changed_files": _changed})
                    deps.ledger.record_failure(
                        failure_class="work", run_id=run_id, plan_slug=slug,
                        detail={"reason": "named_deliverable_absent", "absent": _absent})
                _pl_transition(deps, project_id, issue_id, "Approved", "Blocked")
                deps.plane.create_comment(
                    project_id, issue_id,
                    "<p><b>work failure: declared deliverables absent from diff</b></p>"
                    f"<p>{escape(', '.join(_absent))}</p>")
                _note_plan_drop(deps, state, slug, "named_deliverable_absent", drops)
                failed.append(slug)
                logs.append(
                    f"plan {slug} refused (deliverable absent): {', '.join(_absent)}")
                continue

        # B1 (b1p2): consult the merge-policy tier over the SAME evidence.json the
        # gate2 subprocess just wrote, append the decision (audit of record), and
        # — only under MERGE_POLICY=enforce — pause an ineligible plan to the
        # existing operator gate. Consult+append run UNCONDITIONALLY; decide() is
        # called exactly once (in _consult_merge_policy).
        def _tier_emit(kind: str, detail: dict[str, Any], _slug: str = slug) -> None:
            if deps.ledger is not None:
                deps.ledger.append(kind=kind, run_id=run_id,
                                   plan_slug=_slug, detail=detail)

        # populate-evidence-bundle-at-ship (SHIP_EVIDENCE_POPULATE, default-off):
        # merge honestly-available ship-time facts into evidence.json BEFORE the
        # merge-tier consult reads it -- review notes (MEDIUM; a HIGH cannot reach
        # ship), diff size/docs-test-only from the already-computed _changed/_dtext
        # (no new git call), and the battery/targeted-test/lint typed carriers
        # (absent in prod today -> null -> honest operator_gate). Inert when off.
        if config().ship_evidence_populate:
            gate2_evidence.append_ship_facts(
                wt["path"],
                review_notes=state.get("review_notes", {}).get(slug, []),
                changed_files=_changed, diff_text=_dtext,
                battery=state.get("ship_battery"),
                targeted_tests=state.get("ship_targeted_tests"),
                lint=state.get("ship_lint"))
        decision = _consult_merge_policy(
            wt["path"], _resolve_merge_tier(state, _tier_emit),
            approval_mode=_resolve_ship_approval(state, None), emit=_tier_emit)
        hold = ""
        if (config().merge_policy == "enforce" and decision is not None
                and not decision.eligible and not paused):
            hold = f"merge-policy hold: tier {decision.tier} not eligible for auto-merge"
            _merge_policy_hold(deps, state, slug, hold)

        # ship-prepush-full-gate: strictly after gate2 + wiring + the merge-policy
        # consult, strictly before push — run the target repo's OWN declared full
        # gate (linter + full test suite) in the run's isolated worktree and route
        # any failure into the SAME still-hot builder repair loop (bounded), so CI
        # CONFIRMS rather than DISCOVERS. Exhaustion fails the PLAN as work
        # (Approved->Blocked, into failed_plans, NO push), mirroring the gate2/
        # wiring dispositions above; a passing repair is committed and its new head
        # sha is what we push + CI-wait on (kept in the same uninterrupted segment
        # as _do_ship so no pause can strand a stale sha).
        # This is the final confirmation of the check _wave_prepush ran before approval.
        ws = Workspace(path=Path(wt["path"]), branch=wt["branch"],
                       mode=wt["mode"], lease_id=wt["lease_id"])
        gate_ok, repaired_sha, gate_logs = _prepush_or_fail(
            deps, state, ws, plan, slug, ref, "Approved", drops)
        logs += gate_logs
        if not gate_ok:
            failed.append(slug)
            continue
        if repaired_sha is not None:
            commit_shas[slug] = repaired_sha
        # frozen-files push guard: the final pre-push choke point (covers every agent
        # touch since wave_execute: red-review repair, prepush repair).
        _frozen_restored = _guard_frozen(
            deps, state, wt["path"], state.get("base_shas", {}).get(slug, ""), slug,
            stage="wave_ship")
        if _frozen_restored:
            commit_shas[slug] = deps.head_sha(wt["path"])
            logs += [f"restored frozen file {p} ({slug})" for p in _frozen_restored]
        refused = _refuse_near_miss_deps(deps, state, wt["path"],
                                         state.get("base_shas", {}).get(slug, ""), slug,
                                         project_id, issue_id, "Approved")
        if refused is not None:
            _note_plan_drop(deps, state, slug, _dep_drop_reason(refused), drops)
            failed.append(slug)
            logs.append(f"plan {slug} refused (work): {refused}")
            continue

        # Checked at the push under every merge policy and tier: the red-review repair, the
        # prepush repair or the frozen-files guard may have committed since the approval. An
        # approval that recorded no commit is held only by the merge policy.
        if hold or state.get("approved_commits", {}).get(slug):
            approved = _merge_policy_hold(
                deps, state, slug, hold or "the approved commit is not the one to push")
            commit_shas[slug] = approved
        if hold:
            _tier_emit(event_merge_policy_ship_approval_accepted,
                       {"commit": approved, "tier": decision.tier})
        _opened_pr: dict[str, int] = {}  # this step's first-attempt PR number (reuse knob)

        def _do_ship(slug: str = slug, wt: dict[str, Any] = wt,
                     commit_sha: str = commit_shas[slug], ws: Workspace = ws,
                     plan: PlanContract = plan, ref: dict[str, str] = ref,
                     opened: dict[str, int] = _opened_pr, retry: bool = False) -> str:
            # V2 turbo-kite guard, sha-equality form (s16 — soak run 881d3028:
            # ref names like 'main' do not resolve inside mirror worktrees, so
            # the guard compares the recorded pre-agent baseline against the
            # post-commit sha; both already flow through the head_sha seam).
            if state.get("base_shas", {}).get(slug) == commit_sha:
                raise ContractError(
                    f"nothing to ship for {slug}: implementer produced no "
                    f"commits beyond the provision baseline")
            token = deps.ship_token(state["user_id"])

            def _push() -> None:
                # Every push of this step, the CI repair's and the environment retry's
                # included, sends only the commit the owner approved, when one was recorded.
                if state.get("approved_commits", {}).get(slug):
                    _merge_policy_hold(
                        deps, state, slug, "the approved commit is not the one to push")
                deps.push(_lease_dict(state, slug, wt), state["repo_url"], token,
                          sleep=deps.sleep, monotonic=deps.monotonic)

            _push()
            if state["repo_url"].startswith("/"):
                # Local-path sandbox (validate_repo_url [V3-3]): no GitHub to
                # PR/CI/merge against — the ship = branch push + FF-INTEGRATE
                # into the default branch (s17, soak run 881d3028: push-only
                # left three real-code branches forked at the seed with main
                # untouched, and wave 2 provisioned blind to wave 1). Non-FF
                # means the sandbox moved under us — a WORK failure, loudly.
                deps.integrate_local(wt["path"], state["repo_url"], slug)
                return ""
            repo = ship.repo_full_name(state["repo_url"])
            body = f"Automated ship for plan {slug} (run {run_id})."
            _notes = state.get("review_notes", {}).get(slug, [])
            if _notes:
                body += "\n\nRed-review notes (MEDIUM):\n" + "\n".join(
                    f"- {n}" for n in _notes)
            _reuse = retry and config().ship_retry_reuse_pr
            if _reuse and "number" in opened:
                pr = opened["number"]
                if deps.ledger is not None:
                    deps.ledger.append(
                        kind=event_ship_retry_reused_pr, run_id=run_id, plan_slug=slug,
                        detail={"repo": repo, "pr_number": pr,
                                "reason": "same_step_retry_after_environment_failure"})
            else:
                if _reuse and deps.ledger is not None:
                    deps.ledger.append(
                        kind=event_ship_retry_reuse_unavailable, run_id=run_id,
                        plan_slug=slug,
                        detail={"repo": repo, "reason": "no_pr_recorded_by_first_attempt"})
                _adopted = (deps.find_open_pr(repo, wt["branch"], "main", token,
                                              transport=deps.github_transport)
                            if config().ship_adopt_open_pr else None)
                if _adopted is not None:
                    pr, _pr_url = _adopted
                    if deps.ledger is not None:
                        deps.ledger.append(
                            kind=event_ship_open_pr_adopted, run_id=run_id, plan_slug=slug,
                            detail={"repo": repo, "pr_number": pr, "pr_url": _pr_url,
                                    "branch": wt["branch"], "base": "main"})
                else:
                    pr = deps.open_pr(repo, wt["branch"], "main", f"loom: {slug}",
                                      body, token, transport=deps.github_transport)
                opened["number"] = pr

            def _grace_emit(kind: str, detail: dict[str, Any]) -> None:
                if deps.ledger is not None:
                    deps.ledger.append(kind=kind, run_id=run_id, plan_slug=slug,
                                       detail=detail)

            _ci_sha = commit_sha
            if config().ship_ci_wait_pushed_head:
                _ci_sha = _pushed_head_for_ci(deps, run_id, slug, wt["path"], commit_sha)
            _red_head = [_ci_sha]

            def _red_repair(blocked: ship.CIBlocked, _red: list[str] = _red_head):
                new_sha, reason, out = _ship_red_repair_round(
                    deps, state, ws, plan, slug, ref, blocked, prior_sha=_red[0])
                if new_sha is not None:
                    _red[0] = new_sha
                return new_sha, reason, out

            commit_shas[slug] = ship_repair.wait_green_with_repair(
                _ci_sha,
                wait=lambda sha: deps.wait_ci_green(
                    repo, sha, token, sleep=deps.sleep, monotonic=deps.monotonic,
                    transport=deps.github_transport, emit=_grace_emit),
                repair=_red_repair,
                push=_push,
                emit=_grace_emit,
                max_rounds=config().ship_red_repair_max_rounds)
            deps.merge_pr(repo, pr, token, transport=deps.github_transport)
            return f"{repo}#{pr}"

        _delivery_ref = ""
        try:
            try:
                _delivery_ref = _do_ship()
            except Exception as first:
                if _classify_ship_failure(first) != "environment":
                    raise
                if deps.ledger is not None:
                    _first_err, _first_trunc = error_tail(str(first))
                    deps.ledger.append(
                        kind=event_ship_first_attempt_failed, run_id=run_id,
                        plan_slug=slug,
                        detail={"stage": "ship", "error": _first_err,
                                "error_truncated": _first_trunc,
                                "failure_class": "environment"})
                logs.append(f"environment failure shipping {slug}; retrying once: {first}")
                _delivery_ref = _do_ship(retry=True)  # §6.1: repair → retry once
        except Exception as exc:
            if isinstance(exc, ResourceUnavailableError) and exc.pending_gate:
                raise  # _merge_policy_hold already paused the run for the owner
            cls = _classify_ship_failure(exc)
            if cls is None:
                raise
            if cls == "work":
                _detail: dict[str, Any] = {"error": str(exc)}
                _comment = f"<p><b>work failure at ship</b></p><p>{escape(str(exc))}</p>"
                if isinstance(exc, ship.CIBlocked) and config().ship_red_check_log_tail:
                    if exc.log_tail is not None:
                        _detail["log_tail"] = exc.log_tail
                        _comment += f"<pre>{escape(exc.log_tail)}</pre>"
                    else:
                        _reason = exc.log_tail_reason or ship.LOG_TAIL_NOT_READ
                        _detail["log_tail_reason"] = _reason
                        if deps.ledger is not None:
                            deps.ledger.append(
                                kind=event_ship_log_tail_unavailable, run_id=run_id,
                                plan_slug=slug,
                                detail={"reason": _reason, "job_id": exc.job_id})
                if deps.ledger is not None:
                    deps.ledger.record_failure(failure_class="work", run_id=run_id,
                                               plan_slug=slug, detail=_detail)
                _pl_transition(deps, project_id, issue_id, "Approved", "Blocked")
                deps.plane.create_comment(project_id, issue_id, _comment)
                _note_plan_drop(deps, state, slug, "ship_work_failure", drops)
                failed.append(slug)
                logs.append(f"plan {slug} failed (work): {exc}")
                continue  # fail the PLAN, not the run
            # resource, or environment after its one retry: pause + typed exit
            _pause(deps, run_id, project_id, issue_id,
                   return_state="Approved", reason=f"{cls} failure at ship: {exc}")
            raise ResourceUnavailableError("ship", str(exc)) from exc
        if _delivery_ref:
            with Session(deps.engine) as session:
                run = session.get(Run, run_id)
                if run is not None:
                    run.delivery_ref = _delivery_ref
                    session.add(run)
                    session.commit()
        _pl_transition(deps, project_id, issue_id, "Approved", "Shipped")
        shipped.append(slug)
        logs.append(f"shipped {slug}")
    out: dict[str, Any] = {"shipped": shipped, "failed_plans": failed,
                           "commit_shas": commit_shas, "log": _log(state, *logs)}
    out["plan_drop_reasons"] = drops
    return out


def _record(deps: GraphDeps, state: RunState) -> dict[str, Any]:
    """Run bookkeeping + worktree teardown through the seam (skipped, logged,
    when no teardown seam is wired — real wiring rides with the runner)."""
    logs: list[str] = []
    for slug in state["waves"][state["wave_index"]]:
        wt = state.get("worktree_paths", {}).get(slug)
        if wt is None:
            continue
        if deps.teardown is not None:
            deps.teardown(wt)
            logs.append(f"tore down workspace for {slug}")
        else:
            logs.append(f"teardown skipped for {slug} (no teardown seam)")
    return {"log": _log(state, f"wave {state['wave_index']} recorded", *logs)}


def _pm_refine(deps: GraphDeps, state: RunState) -> dict[str, Any]:
    """Advance to the next wave or finish (contract refresh is a later slice;
    contracts are re-read from state each wave)."""
    next_index = state["wave_index"] + 1
    done = next_index >= len(state["waves"])
    return {"wave_index": next_index,
            "log": _log(state, "run complete" if done else f"advancing to wave {next_index}")}


# ── graph assembly (§3 edges) ─────────────────────────────────────────


def _run_spend_tokens(deps: GraphDeps, run_id: str) -> int:
    """Recorded spend for this run through the ledger seam."""
    with Session(deps.engine) as session:
        return run_spend(session, run_id)


def _budget_guarded(node_name: str, fn: Callable[[RunState], dict[str, Any]],
                    deps: GraphDeps) -> Callable[[RunState], dict[str, Any]]:
    """B2 between-node budget guard (§6.1 QUOTA): BEFORE each node body — after the
    previous node committed and before this one launches, never mid tool-call —
    consult the effective per-run cap against recorded spend. On exceed, raise
    RunBudgetExceeded carrying spend/cap/boundary; the LangGraph superstep is NOT
    committed, so a resume (operator raised the cap) re-runs this node from the
    durable checkpoint and the guard passes. cap None (RUN_BUDGET_TOKENS unset) ->
    no-op, so every existing run/test is byte-identical."""
    def guarded(state: RunState) -> dict[str, Any]:
        cap = resolve_cap(config().run_budget_tokens, None)
        verdict = check_budget(_run_spend_tokens(deps, state["run_id"]), cap)
        if verdict.exceeded:
            exc = RunBudgetExceeded(verdict.spend_tokens, cap)
            exc.boundary = node_name
            raise exc
        return fn(state)
    return guarded


def build_graph(deps: GraphDeps):
    """StateGraph with the §3 topology, compiled onto a SqliteSaver (WAL) at
    config().graph_checkpoint_path. Nodes close over deps."""
    g = StateGraph(RunState)
    nodes = {
        "vp": _vp, "user_gate": _user_gate, "vp_retry": _vp_retry,
        "preflight": _preflight, "pm_contracts": _pm_contracts,
        "schedule": _schedule, "wave_execute": _wave_execute,
        "wave_prepush": _wave_prepush,
        "wave_review": _wave_review, "wave_gate": _wave_gate,
        "wave_red_review": _wave_red_review,
        "wave_ship": _wave_ship, "record": _record, "pm_refine": _pm_refine,
    }
    for node_name, fn in nodes.items():
        g.add_node(node_name, _budget_guarded(node_name, partial(fn, deps), deps))
    g.add_edge(START, "vp")
    g.add_conditional_edges(
        "vp", lambda s: "user_gate" if s.get("escalation_ref") else "preflight",
        {"user_gate": "user_gate", "preflight": "preflight"})
    g.add_edge("user_gate", "vp_retry")
    g.add_conditional_edges(
        "vp_retry", lambda s: "preflight" if s.get("roadmap") is not None else "user_gate",
        {"user_gate": "user_gate", "preflight": "preflight"})
    g.add_edge("preflight", "pm_contracts")
    g.add_edge("pm_contracts", "schedule")
    g.add_conditional_edges(
        "schedule", lambda s: "wave_execute" if s.get("waves") else "end",
        {"wave_execute": "wave_execute", "end": END})
    g.add_edge("wave_execute", "wave_prepush")
    g.add_edge("wave_prepush", "wave_review")
    g.add_edge("wave_review", "wave_gate")
    g.add_edge("wave_gate", "wave_red_review")
    g.add_edge("wave_red_review", "wave_ship")
    g.add_edge("wave_ship", "record")
    g.add_edge("record", "pm_refine")
    g.add_conditional_edges(
        "pm_refine",
        lambda s: "wave_execute" if s["wave_index"] < len(s["waves"]) else "end",
        {"wave_execute": "wave_execute", "end": END})
    path = Path(config().graph_checkpoint_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    return g.compile(checkpointer=SqliteSaver(conn))
