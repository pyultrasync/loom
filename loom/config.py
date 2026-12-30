"""Central configuration — every default is .env-overridable (V2 doctrine, ported).

Access via ``config()``; tests that monkeypatch the environment call
``reset_config()`` to drop the cached instance. No other module reads
``os.environ`` directly.

config.py does not write into run/build workspaces — config propagation is read-only at workspace boundaries.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv


def _env(name: str, default: str) -> str:
    return os.environ.get(name, default)


def _env_int(name: str, default: int) -> int:
    return int(os.environ.get(name, str(default)))


def _env_int_or_none(name: str, default: int | None) -> int | None:
    raw = os.environ.get(name)
    return default if raw is None else int(raw)


def _env_float(name: str, default: float) -> float:
    return float(os.environ.get(name, str(default)))


@dataclass(frozen=True)
class Config:
    # repair-head-boundary-guard (default-on; unset or blank = on, explicit false/0/no/off = off): when true, the prepush repair step and the
    # ship red-check repair step re-check a handed-on head that differs from the prior head:
    # it must descend from the prior head and its base..head diff may touch no forbidden or
    # out-of-scope file; a refusal emits one typed repair_head_guard_refused, never pushes and
    # takes the step's existing work disposition. Off == byte-identical (no guard call, no git call, no event).
    repair_head_guard: bool = field(
        default_factory=lambda: _env("REPAIR_HEAD_GUARD", "true").strip().lower()
        not in ("0", "false", "no", "off"))

    # paused-env-run-with-refs-report (default-on; unset or blank = on, explicit false/0/no/off = off):
    # the reconciler's once-only resume_shape_uninterpretable report also covers a resource_paused
    # run with NO resume_after, NO typed pending_gate kind, and >=1 board issue ref (the ship-stage
    # environment pause), adding issue_refs + resume_options. Off == ref-less only, as before.
    reconciler_paused_refs_report: bool = field(
        default_factory=lambda: _env("RECONCILER_PAUSED_REFS_REPORT", "true").strip().lower()
        not in ("0", "false", "no", "off"))

    # boot-switch-report (default-on; unset or blank = on, an explicit false/0/no/off = off):
    # each server start reduces every true-or-false setting to on/off, compares it with
    # <state dir>/bool_switch_states.json (left by the previous start with this switch ON),
    # appends at most one typed event naming the changed switches, then overwrites the record.
    # Off == no read, write, delete or event (byte-identical). Overridable via .env BOOT_SWITCH_REPORT.
    boot_switch_report: bool = field(
        default_factory=lambda: _env("BOOT_SWITCH_REPORT", "true").strip().lower()
        not in ("0", "false", "no", "off"))

    # dormant-switch-decision-surfacing (DARK, default-off): when true, each server start reads
    # the dark-switch fire report and surfaces every dormant switch, plus every switch that is on
    # but never fired, ONCE as a typed switch_decision_surfaced event (keep/fold_into_mode/remove).
    # Surfaced set persists at <state dir>/surfaced_switch_decisions.json. Off == no report read,
    # no state read/write, no event. Overridable via .env DORMANT_SWITCH_DECISIONS.
    dormant_switch_decisions: bool = field(
        default_factory=lambda: _env("DORMANT_SWITCH_DECISIONS", "false").lower() == "true")

    # red-battery-hold-recheck-on-main-move (default-on; unset or blank = on, an explicit
    # false/0/no/off = off; only acts when PROGRAM_BATTERY_RED_HOLD is also on): an idle pass
    # over a battery-red-held program whose refs/heads/main (same read as
    # RED_HOLD_MAIN_MOVED_NOTICE) differs from the red attempt's sha runs the completion battery
    # ONCE for that commit (durable completion_attempts/<program>.red-recheck.json written before
    # dispatch); green clears the hold, red re-holds with the new evidence. Off == byte-identical.
    # .env RED_HOLD_RECHECK_ON_MAIN_MOVE.
    red_hold_recheck_on_main_move: bool = field(
        default_factory=lambda: _env("RED_HOLD_RECHECK_ON_MAIN_MOVE", "true").strip().lower()
        not in ("0", "false", "no", "off"))

    # ── paths ──────────────────────────────────────────────────────────
    loom_home: Path = field(default_factory=lambda: Path(_env("LOOM_HOME", str(Path.home() / "loom"))))
    database_url: str = field(default_factory=lambda: _env("DATABASE_URL", "sqlite:///loom.db"))
    # GRAPH-SPEC §1: LangGraph SqliteSaver path (WAL). Default is a repo-relative path.
    graph_checkpoint_path: Path = field(
        default_factory=lambda: Path(_env("GRAPH_CHECKPOINT_PATH", "work/state/checkpoints.sqlite"))
    )

    # ── execution substrate ────────────────────────────────────────────
    claude_bin: str = field(default_factory=lambda: _env("CLAUDE_BIN", str(Path.home() / ".local/bin/claude")))
    # Passed to every agent as --permission-mode; blank passes nothing.
    agent_permission_mode: str = field(default_factory=lambda: _env("AGENT_PERMISSION_MODE", "").strip())
    isolation: str = field(default_factory=lambda: _env("ISOLATION", "worktree"))  # worktree | clone
    cli_call_timeout_sec: int = field(default_factory=lambda: _env_int("CLI_CALL_TIMEOUT_SEC", 1800))

    # agent-sandbox-command-builder (DARK, default-off): when true, run_agent hands its
    # subprocess seam the locked-down container command from
    # loom.core.agent_sandbox.build_sandbox_command, and on timeout kills the container by
    # name. Off == byte-identical. Overridable via .env AGENT_SANDBOX and the AGENT_SANDBOX_* knobs.
    agent_sandbox: bool = field(default_factory=lambda: _env("AGENT_SANDBOX", "false").lower() == "true")
    agent_sandbox_runtime: str = field(default_factory=lambda: _env("AGENT_SANDBOX_RUNTIME", "docker"))
    agent_sandbox_image: str = field(
        default_factory=lambda: _env("AGENT_SANDBOX_IMAGE", "loom-agent-sandbox:latest"))
    agent_sandbox_agent_bin: str = field(default_factory=lambda: _env("AGENT_SANDBOX_AGENT_BIN", "claude"))
    agent_sandbox_user: str = field(default_factory=lambda: _env("AGENT_SANDBOX_USER", "1000:1000"))
    agent_sandbox_proxy: str = field(
        default_factory=lambda: _env("AGENT_SANDBOX_PROXY", "http://host.docker.internal:3128"))
    agent_sandbox_memory: str = field(default_factory=lambda: _env("AGENT_SANDBOX_MEMORY", "4g"))
    agent_sandbox_cpus: str = field(default_factory=lambda: _env("AGENT_SANDBOX_CPUS", "2"))
    agent_sandbox_pids: int = field(default_factory=lambda: _env_int("AGENT_SANDBOX_PIDS", 512))
    claude_code_oauth_token: str = field(default_factory=lambda: _env("CLAUDE_CODE_OAUTH_TOKEN", ""))

    # ── models (Claude Code CLI --model values; V2 tiering ported) ─────
    vp_model: str = field(default_factory=lambda: _env("VP_MODEL", "claude-fable-5-2"))
    pm_model: str = field(default_factory=lambda: _env("PM_MODEL", "claude-opus-5-5"))
    planner_model: str = field(default_factory=lambda: _env("PLANNER_MODEL", "claude-sonnet-5-5"))
    implementer_model: str = field(default_factory=lambda: _env("IMPLEMENTER_MODEL", "claude-sonnet-5-5"))
    reviewer_model: str = field(default_factory=lambda: _env("REVIEWER_MODEL", "claude-haiku-5-5"))
    reviewer_escalation_model: str = field(default_factory=lambda: _env("REVIEWER_ESCALATION_MODEL", "claude-opus-5-5"))

    # planner⇄reviewer bounded amend loop cap (planner-reviewer-bounded-rounds):
    # max amend rounds before human escalation; .env PLANNING_MAX_ROUNDS, default 3.
    planning_max_rounds: int = field(default_factory=lambda: _env_int("PLANNING_MAX_ROUNDS", 3))

    # planning-stage-checkpoint-resume (default-on per the owner's on-by-default rule of
    # 2026-11-16; unset or blank = on, explicit false/0/no/off = off): `python -m loom.plan run`
    # persists each approved stage (battery_author, planning) with a fingerprint of the
    # normalized brief, and a retry skips a stage only when its saved fingerprint equals the
    # current brief's. Off == every run re-executes all stages. .env PLANNING_CHECKPOINT_RESUME.
    planning_checkpoint_resume: bool = field(
        default_factory=lambda: _env("PLANNING_CHECKPOINT_RESUME", "true").strip().lower()
        not in ("0", "false", "no", "off"))

    # deterministic-final-finding-repair-pass (default-on per the owner's on-by-default rule
    # of 2026-11-16; unset or blank = on, explicit false/0/no/off = off): when on, run_planning
    # grants ONE bounded extra planner amend if the round cap is exhausted with findings
    # that are deterministic (validate_plan) only -- never model-authored. Off == the round
    # cap escalates exactly as before (inert). .env PLANNING_DETERMINISTIC_FINAL_REPAIR.
    planning_deterministic_final_repair: bool = field(
        default_factory=lambda: _env("PLANNING_DETERMINISTIC_FINAL_REPAIR", "true").strip().lower()
        not in ("0", "false", "no", "off"))

    # planner-target-checkout-view (default-on; unset or blank = on, explicit false/0/no/off =
    # off): when on, run_planning reads a
    # zero-token filesystem view of the target-repo checkout (files the brief names) and
    # embeds it in the planner prompt; a missing checkout path emits a typed skip event.
    # Off == byte-identical prior behavior (no view read, no event). .env PLANNING_CHECKOUT_VIEW.
    planning_checkout_view: bool = field(
        default_factory=lambda: _env("PLANNING_CHECKOUT_VIEW", "true").strip().lower()
        not in ("0", "false", "no", "off"))

    # planner-standing-repo-constraints (default-on per the owner's on-by-default rule of
    # 2026-11-16; unset or blank = on, explicit false/0/no/off = off): when on, run_planning reads the
    # owner's hand-edited <state dir>/repo_constraints.json (JSON object: brief
    # config_answers['repo'] -> list of constraint strings) and appends that repo's list to the
    # planner prompt as a BINDING guidance block. No list on record -> no event; unreadable or
    # malformed -> one planner_repo_constraints_skipped. Off == byte-identical planner prompt.
    # .env PLANNER_REPO_CONSTRAINTS.
    planner_repo_constraints: bool = field(
        default_factory=lambda: _env("PLANNER_REPO_CONSTRAINTS", "true").strip().lower()
        not in ("0", "false", "no", "off"))

    # run-contract-standing-constraints (default-on per the owner's on-by-default rule of
    # 2026-11-16; unset or blank = on, explicit false/0/no/off = off): when on, the run graph's
    # _vp contract-writing stage reads the planner's <state dir>/repo_constraints.json through
    # loom.plan.repo_constraints.read_repo_constraints keyed by the run's repo_url and appends
    # that repo's list to the VP prompt. None on record -> prompt unchanged, no event; unusable
    # -> one run_contract_repo_constraints_skipped. Off == byte-identical VP prompt.
    # .env RUN_CONTRACT_REPO_CONSTRAINTS.
    run_contract_repo_constraints: bool = field(
        default_factory=lambda: _env("RUN_CONTRACT_REPO_CONSTRAINTS", "true").strip().lower()
        not in ("0", "false", "no", "off"))

    # wire-ff-guard-into-planning (default-on; unset or blank = on, explicit false/0/no/off = off):
    # when on, `python -m loom.plan run` runs the fast-forward-or-refuse checkout guard as the
    # FIRST repo-touching step — refusing to plan against a non-fast-forward or non-repo checkout
    # and recording the resolved HEAD as the planned-against commit. Off == byte-identical prior
    # behavior (no guard, no fetch, no event). .env PLANNING_CHECKOUT_FF_GUARD.
    planning_checkout_ff_guard: bool = field(
        default_factory=lambda: _env("PLANNING_CHECKOUT_FF_GUARD", "true").strip().lower()
        not in ("0", "false", "no", "off"))

    # planning-ff-lock-resync (default-on per the owner's on-by-default rule of 2026-11-16;
    # unset or blank = on, explicit false/0/no/off = off): when on, the planning fast-forward guard
    # diffs uv.lock between the pre- and post-ff HEAD and, when it changed, re-syncs the checkout's
    # locked env (uv sync --frozen --project <checkout>); a failed re-sync is an ENVIRONMENT event
    # and refuses planning. Off == byte-identical prior behavior (no diff, no sync, no event).
    # .env PLANNING_CHECKOUT_LOCK_RESYNC.
    planning_checkout_lock_resync: bool = field(
        default_factory=lambda: _env("PLANNING_CHECKOUT_LOCK_RESYNC", "true").strip().lower()
        not in ("0", "false", "no", "off"))

    # ── context altitude (B56; CONTEXT-ALTITUDE-SPEC §1 per-role budgets) ─
    ctx_budget_vp: int = field(default_factory=lambda: _env_int("CTX_BUDGET_VP", 6000))
    ctx_budget_implementer: int = field(default_factory=lambda: _env_int("CTX_BUDGET_IMPLEMENTER", 20000))
    ctx_budget_reviewer: int = field(default_factory=lambda: _env_int("CTX_BUDGET_REVIEWER", 16000))

    # ── concurrency & quota ────────────────────────────────────────────
    max_parallel_agents: int = field(default_factory=lambda: _env_int("MAX_PARALLEL_AGENTS", 2))
    per_user_max_parallel: int = field(default_factory=lambda: _env_int("PER_USER_MAX_PARALLEL", 1))
    quota_soft_limit_pct: int = field(default_factory=lambda: _env_int("QUOTA_SOFT_LIMIT_PCT", 70))

    # B2: effective per-run token cap the between-node budget guard reads and
    # passes to budget.resolve_cap. None (RUN_BUDGET_TOKENS unset) == unlimited.
    run_budget_tokens: int | None = field(
        default_factory=lambda: _env_int_or_none("RUN_BUDGET_TOKENS", None))

    # ── reconciler / resume (GRAPH-SPEC §5.3, §7 [e2d]) ────────────────
    reconciler_poll_sec: int = field(default_factory=lambda: _env_int("RECONCILER_POLL_SEC", 300))
    claim_lease_sec: int = field(default_factory=lambda: _env_int("CLAIM_LEASE_SEC", 120))
    # B42: a QUEUED run whose creator died at the cap is claimed by the tick once
    # older than this (wall-clock seconds vs the persisted created_ts), so starved
    # runs recover without a server restart; the guard leaves create_run's own
    # in-flight submit alone.
    queued_claim_age_sec: int = field(default_factory=lambda: _env_int("QUEUED_CLAIM_AGE_SEC", 120))

    # B35: bounded auto-requeue of transient/environment-failed runs on the tick.
    requeue_max_attempts: int = field(default_factory=lambda: _env_int("REQUEUE_MAX_ATTEMPTS", 2))
    requeue_cooldown_sec: int = field(default_factory=lambda: _env_int("REQUEUE_COOLDOWN_SEC", 600))

    # signature-aware-requeue-decline (default-on; unset or blank = on, explicit
    # false/0/no/off = off): reconciler pass (g) declines ONCE a bounded auto-requeue whose
    # latest recorded failure signature (failure_class, stage, classifying_rule) EQUALS the
    # same run's previous failure signature — one typed requeue_declined_repeat_signature,
    # one operator escalation via the attention ledger, never requeued again. Off ==
    # byte-identical prior behavior: the signature is never read and every eligible run
    # requeues as today. .env REQUEUE_SIGNATURE_DECLINE.
    requeue_signature_decline: bool = field(
        default_factory=lambda: _env("REQUEUE_SIGNATURE_DECLINE", "true").strip().lower()
        not in ("0", "false", "no", "off"))

    # reconciler-quiet-running-run-event (default-on; unset or blank = on, explicit false/0/no/off = off): when on, each reconciler
    # tick emits ONE typed run_quiet_running per quiet episode for a `running` run whose
    # latest own activity (events.jsonl + quota_ledger rows; baseline max(created_ts,
    # updated_ts, proc_start_ts)) is older than RECONCILER_QUIET_RUN_SEC (wall-clock
    # seconds). Report-only: status never changes; written only to loom's local events.jsonl. Off == the pass is never entered.
    reconciler_quiet_run_event: bool = field(
        default_factory=lambda: _env("RECONCILER_QUIET_RUN_EVENT", "true").strip().lower()
        not in ("0", "false", "no", "off"))
    reconciler_quiet_run_sec: int = field(
        default_factory=lambda: _env_int("RECONCILER_QUIET_RUN_SEC", 7200))

    # B48: auto-resume of resource-held (substrate-limit) runs on the tick —
    # minimum spacing between resume attempts, and the total-hold clamp past
    # which auto-resume stops and the run is escalated to the OPERATOR (never a
    # model agent). Total hold is bounded by attempts * cooldown (the reconciler
    # owns `attempts`); the create/pause path is untouched, so no hold-start ts.
    resource_retry_cooldown_sec: int = field(default_factory=lambda: _env_int("RESOURCE_RETRY_COOLDOWN_SEC", 600))
    resource_max_hold_sec: int = field(default_factory=lambda: _env_int("RESOURCE_MAX_HOLD_SEC", 43200))

    # park-verify-transport-env-wiring: §6.1 ENVIRONMENT disposition for the
    # park-claim verifier's OWN clone (loom/park_checkout.py). A transport-down
    # check is retried a bounded number of times (injectable deps.sleep cooldown)
    # then paused+escalated to the operator — never blamed on the parked plan.
    park_verify_max_attempts: int = field(default_factory=lambda: _env_int("PARK_VERIFY_MAX_ATTEMPTS", 2))
    park_verify_retry_cooldown_sec: int = field(default_factory=lambda: _env_int("PARK_VERIFY_RETRY_COOLDOWN_SEC", 5))

    # ── B59 rerun watchdog (autonomous probe-program refire loop) ──────
    probe_program_id: str = field(default_factory=lambda: _env("PROBE_PROGRAM_ID", ""))
    probe_brief_path: str = field(default_factory=lambda: _env("PROBE_BRIEF_PATH", ""))
    probe_daily_attempt_bound: int = field(
        default_factory=lambda: _env_int("PROBE_DAILY_ATTEMPT_BOUND", 4)
    )

    # ── battery gate on program completion ─────────────────────────────
    battery_program_id: str = field(default_factory=lambda: _env("BATTERY_PROGRAM_ID", ""))
    battery_repo_path: str = field(default_factory=lambda: _env("BATTERY_REPO_PATH", ""))

    # gate-completion-on-marked-scenario-check (DARK, default-off): when true,
    # write_proof runs the built marked-scenario completion gate
    # (evaluate_completion_gate) before writing the completion record and HOLDS the
    # write (emits event_program_completion_write_held, returns None) while a marked
    # expected-to-fail scenario is still red. Off == byte-identical prior behavior
    # (no gate, no event, always writes). .env GATE_COMPLETION_ON_MARKED_SCENARIOS.
    gate_completion_on_marked_scenarios: bool = field(
        default_factory=lambda: _env("GATE_COMPLETION_ON_MARKED_SCENARIOS", "false").lower() == "true")

    # program-completion-battery-on-idle (default-on; unset or blank = on, explicit false/0/no/off = off): when on the idle tick runs a
    # finished program's acceptance battery ONCE (off-loop worker) against a fresh checkout of
    # its target repo's origin/main and writes the completion proof on green; the attempt is
    # recorded durably under <state>/completion_attempts/. Off == byte-identical prior behavior.
    # .env COMPLETION_BATTERY_ON_IDLE.
    completion_battery_on_idle: bool = field(
        default_factory=lambda: _env("COMPLETION_BATTERY_ON_IDLE", "true").strip().lower()
        not in ("0", "false", "no", "off"))

    # completion-attempt-blocks-self-deploy (default-on; unset or blank = on, an explicit false/0/no/off = off): a completion attempt
    # whose durable marker (<state>/completion_attempts/<program>.json) still reads outcome
    # "dispatched" and was stamped within COMPLETION_ATTEMPT_ACTIVE_WINDOW_SEC counts as active
    # work for BOTH the self-deploy idle check and the guarded `make deploy-restart` (one rule:
    # loom.liveness.completion_attempt_blocks). Off == byte-identical prior behavior.
    # .env COMPLETION_ATTEMPT_BLOCKS_RESTART.
    completion_attempt_blocks_restart: bool = field(
        default_factory=lambda: _env("COMPLETION_ATTEMPT_BLOCKS_RESTART", "true").strip().lower()
        not in ("0", "false", "no", "off"))
    # Recency window (seconds) for the rule above. Default 1800s (30 min): longer than a typical
    # completion proof (fresh checkout + env install + battery, minutes) yet a killed worker's
    # stale "dispatched" marker stops blocking within a bounded 6 watchdog ticks (StartInterval
    # 300s), so it can never block restarts indefinitely. .env COMPLETION_ATTEMPT_ACTIVE_WINDOW_SEC.
    completion_attempt_active_window_sec: int = field(
        default_factory=lambda: _env_int("COMPLETION_ATTEMPT_ACTIVE_WINDOW_SEC", 1800))

    # stale-dispatch-marker-redispatch (default-on; unset or blank = on, an explicit false/0/no/off = off): ONCE per server process
    # start, a completion attempt whose marker still reads outcome "dispatched", was stamped at
    # least COMPLETION_ATTEMPT_ACTIVE_WINDOW_SEC ago (the restart guard's window, same field) and
    # is not yet marked redispatched is re-dispatched exactly once (marker rewritten first with
    # redispatched=true). Off == byte-identical prior behavior. .env COMPLETION_ATTEMPT_REDISPATCH_STALE.
    completion_attempt_redispatch_stale: bool = field(
        default_factory=lambda: _env("COMPLETION_ATTEMPT_REDISPATCH_STALE", "true").strip().lower()
        not in ("0", "false", "no", "off"))

    # program-advance-nonblocking-launch (default-on; unset or blank = on, explicit
    # false/0/no/off = off): when on the idle-advance pass
    # hands each program's drive (lease + program_tick_drive + post-tick bookkeeping) to an
    # off-loop worker thread so a launched run that sits queued/paused never blocks the
    # reconciler loop's heartbeat or resume pass. Off == byte-identical prior behavior.
    # .env PROGRAM_ADVANCE_NONBLOCKING.
    program_advance_nonblocking: bool = field(
        default_factory=lambda: _env("PROGRAM_ADVANCE_NONBLOCKING", "true").strip().lower()
        not in ("0", "false", "no", "off"))

    # grounding-gate-bounded-reauthor-round: max bounded behavior-not-text re-author
    # rounds a grounding-gate refusal gets (the exact finding fed back each round)
    # before the battery stage escalates loud to the operator; default 2.
    battery_grounding_reauthor_max: int = field(
        default_factory=lambda: _env_int("BATTERY_GROUNDING_REAUTHOR_MAX", 2))

    # green-before-build-reauthor-loop: max bounded re-author rounds a
    # green-before-build (P42 red-green identity) red-verify gets — the exact
    # finding fed back each round — before the battery stage escalates loud to the
    # operator. Default 0 (DARK): a GREEN pre-build halts immediately, byte-identical
    # to prior behavior, until an operator raises BATTERY_RED_REAUTHOR_MAX.
    battery_red_reauthor_max: int = field(
        default_factory=lambda: _env_int("BATTERY_RED_REAUTHOR_MAX", 0))

    # battery-verify-timeout-typed-knob: hard limit (seconds) the battery-authoring
    # red-verify is bounded by, so a legitimately slow full-suite scenario never
    # crashes the planning run. Float for fractional test overrides; default 900s
    # (full-suite headroom). Overridable via .env BATTERY_VERIFY_TIMEOUT_SEC.
    battery_verify_timeout_sec: float = field(
        default_factory=lambda: _env_float("BATTERY_VERIFY_TIMEOUT_SEC", 900.0))

    # scenario-to-executable-tests (DARK, default-off): when true, run_battery_authoring
    # emits one pytest-collectible test case per authored scenario into the target
    # checkout's test tree + one typed event. Off == byte-identical prior behavior (no
    # files written, no event). Overridable via .env BATTERY_EMIT_SCENARIO_TESTS.
    battery_emit_scenario_tests: bool = field(
        default_factory=lambda: _env("BATTERY_EMIT_SCENARIO_TESTS", "false").lower() == "true")

    # battery-binding-drops-phantom-project-name (default-on; unset or blank = on, explicit false/0/no/off = off): when on, the
    # battery author's binding list keeps the normalized [project].name only when a
    # module/package of that name exists in the checkout; a drop emits one typed
    # battery_binding_name_dropped event. Off == byte-identical prior behavior.
    battery_binding_drop_phantom_name: bool = field(
        default_factory=lambda: _env("BATTERY_BINDING_DROP_PHANTOM_NAME", "true").strip().lower()
        not in ("0", "false", "no", "off"))

    # battery-scenario-red-command-evidence (default-on; unset or blank = on, explicit
    # false/0/no/off = off): the battery scenario-author prompt asks each check to return
    # ScenarioOutcome (exit code + captured output); resolution emits one typed
    # battery_author_command_evidence_requested event. Off == byte-identical prompt.
    battery_author_report_command_evidence: bool = field(
        default_factory=lambda: _env(
            "BATTERY_AUTHOR_REPORT_COMMAND_EVIDENCE", "true").strip().lower()
        not in ("0", "false", "no", "off"))

    # battery-author-declared-commands (default-on; unset or blank = on, explicit
    # false/0/no/off = off): when on the battery author
    # prompt asks for AuthoredScenario.declared_commands, the authoring gate refuses a
    # scenario whose code never invokes a declared program (typed
    # battery_declared_command_missing + DeclaredCommandGateError), and each passing use
    # case emits battery_declared_commands_recorded. Off == byte-identical prior authoring
    # output and gate verdicts. Overridable via .env BATTERY_DECLARED_COMMANDS_GATE.
    battery_declared_commands_gate: bool = field(
        default_factory=lambda: _env(
            "BATTERY_DECLARED_COMMANDS_GATE", "true").strip().lower()
        not in ("0", "false", "no", "off"))

    # battery-declared-command-runner (default-on; unset or blank = on, explicit
    # false/0/no/off = off): loom.battery.command_runner.run_declared_command resolves a declared
    # program checkout-first (.venv/bin -> bin/,scripts/ -> main-guarded <prog>.py ->
    # <prog>/__main__.py via .venv/bin/python; never host PATH) and the battery author prompt
    # names it. Off == runner refuses (typed event), prompt byte-identical.
    # .env BATTERY_DECLARED_COMMAND_RUNNER.
    battery_declared_command_runner: bool = field(
        default_factory=lambda: _env("BATTERY_DECLARED_COMMAND_RUNNER", "true").strip().lower()
        not in ("0", "false", "no", "off"))

    # plan-check-recorded-battery-commands (default-on; unset or blank = on, explicit
    # false/0/no/off = off): run_planning binds the recorded
    # battery commands (battery_declared_commands_recorded rows) verbatim into the planner input
    # as a typed BINDING block, and validate_plan refuses (HIGH) a plan whose issues[].acceptance
    # lacks a recorded command verbatim. Off == byte-identical planner input and verdicts.
    # .env PLAN_CHECK_RECORDED_COMMANDS.
    plan_check_recorded_commands: bool = field(
        default_factory=lambda: _env(
            "PLAN_CHECK_RECORDED_COMMANDS", "true").strip().lower()
        not in ("0", "false", "no", "off"))

    # ship-prepush-battery-command-check (default-on; unset or blank = on, explicit
    # false/0/no/off = off): _prepush_gate also runs,
    # before push, every recorded battery command (battery_declared_commands_recorded rows) of
    # each use case this program node is the LAST pending node advancing, resolved by the
    # battery's own rule, through the run_lint seam with no stdin and a time limit; failures
    # feed the existing bounded repair loop, command writes are restored before ship.
    # Off == byte-identical prepush gate. .env SHIP_PREPUSH_BATTERY_COMMANDS.
    ship_prepush_battery_commands: bool = field(
        default_factory=lambda: _env(
            "SHIP_PREPUSH_BATTERY_COMMANDS", "true").strip().lower()
        not in ("0", "false", "no", "off"))
    ship_prepush_battery_command_timeout_sec: float = field(
        default_factory=lambda: _env_float("SHIP_PREPUSH_BATTERY_COMMAND_TIMEOUT_SEC", 60.0))

    # build-gate-pinned-selector-collect (default-on per the owner's on-by-default rule of 2026-11-16;
    # unset or blank = on, explicit false/0/no/off = off): when on _wave_execute's build gate
    # runs each recorded pytest battery command scoped to this node (prepush_battery.scope_commands)
    # collect-only in the worktree before review; an empty collection feeds the bounded builder
    # repair loop, exhaustion blocks the plan. Time limit reuses
    # SHIP_PREPUSH_BATTERY_COMMAND_TIMEOUT_SEC. Off == byte-identical build gate.
    # .env BUILD_GATE_SELECTOR_COLLECT.
    build_gate_selector_collect: bool = field(
        default_factory=lambda: _env(
            "BUILD_GATE_SELECTOR_COLLECT", "true").strip().lower()
        not in ("0", "false", "no", "off"))

    # check-commands-withheld-env (default-on; blank = on, false/0/no/off = off):
    # every target-repo check command
    # loom runs in a run's workspace through the run_lint seam (lint gate, prepush full gate,
    # prepush battery commands) and the B28 import-smoke subprocess gets the withheld agent env
    # (transports.build_withheld_env, OS basics only) instead of inheriting the server's env;
    # typed check_command_env_withheld per gate call. Off == byte-identical run_lint calls.
    # .env CHECK_COMMANDS_WITHHELD_ENV.
    check_commands_withheld_env: bool = field(
        default_factory=lambda: _env(
            "CHECK_COMMANDS_WITHHELD_ENV", "true").strip().lower()
        not in ("0", "false", "no", "off"))

    # battery-declared-command-withheld-env (default-on; unset or blank = on, explicit false/0/no/off =
    # off): when on
    # loom.battery.command_runner.run_declared_command runs a resolved declared program with
    # the withheld agent env (transports.build_withheld_env, OS basics only: no loom settings or
    # credentials) instead of inheriting the server env; typed
    # battery_declared_command_env_withheld per run. Also (battery-installer-withheld-env) the
    # completion-battery checkout's default `uv sync --frozen` installer gets that env, typed
    # battery_env_install_env_withheld per install. Off == byte-identical run() calls.
    # .env BATTERY_DECLARED_COMMAND_WITHHELD_ENV.
    battery_declared_command_withheld_env: bool = field(
        default_factory=lambda: _env("BATTERY_DECLARED_COMMAND_WITHHELD_ENV", "true").strip().lower()
        not in ("0", "false", "no", "off"))

    # repair-output-fit (default-on; unset or blank = on, explicit false/0/no/off = off): the lint gate and prepush full-gate
    # repair prompts carry loom.core.output_fit.fit_gate_output(output, REPAIR_OUTPUT_FIT_LIMIT)
    # instead of the raw gate output (marker + pytest FAILED/ERROR lines + final lines); the
    # gate's returned/recorded output is unchanged; typed repair_output_fitted per cut.
    # Off == byte-identical prompts. .env REPAIR_OUTPUT_FIT / REPAIR_OUTPUT_FIT_LIMIT.
    repair_output_fit: bool = field(
        default_factory=lambda: _env("REPAIR_OUTPUT_FIT", "true").strip().lower()
        not in ("0", "false", "no", "off"))
    repair_output_fit_limit: int = field(
        default_factory=lambda: _env_int("REPAIR_OUTPUT_FIT_LIMIT", 60000))

    # prepush-exhaustion-output-bound (default-on; unset or blank = on, explicit false/0/no/off
    # = off): the three pre-push
    # repair-exhaustion sinks (prepush_gate_exhausted ledger detail, work-failure record, Blocked
    # board comment) carry fit_gate_output(output, REPAIR_OUTPUT_FIT_LIMIT) instead of the raw
    # gate output; the gate's returned output is unchanged; typed
    # prepush_exhaustion_output_fitted per cut sink. Off == byte-identical sinks.
    # .env PREPUSH_EXHAUSTION_OUTPUT_FIT.
    prepush_exhaustion_output_fit: bool = field(
        default_factory=lambda: _env("PREPUSH_EXHAUSTION_OUTPUT_FIT", "true").strip().lower()
        not in ("0", "false", "no", "off"))

    # cli-error-reply-text-classification (default-on; unset or blank = on, explicit
    # false/0/no/off = off): run_agent classifies a non-zero-exit CLI reply from its parsed JSON
    # error text (`result` when is_error is true): the captured 'Prompt is too long' refusal fails
    # as WORK (rule cli-error-reply:prompt_too_long) with no pause. Typed cli_error_reply_classified /
    # cli_error_reply_fallback. Off == byte-identical. .env CLI_ERROR_REPLY_CLASSIFICATION.
    cli_error_reply_classification: bool = field(
        default_factory=lambda: _env(
            "CLI_ERROR_REPLY_CLASSIFICATION", "true").strip().lower()
        not in ("0", "false", "no", "off"))

    # red-battery-program-hold (default-on; unset or blank = on, an explicit false/0/no/off = off):
    # when on the idle tick that finds a
    # finished program's completion-battery attempt recorded RED holds the program once
    # (ProgramHold via set_hold, typed program_battery_red_held naming the red scenarios +
    # captured output); the first later skip of that hold emits program_battery_red_hold_skipped.
    # A resumed program still red is held again next tick. Off == byte-identical prior behavior.
    # .env PROGRAM_BATTERY_RED_HOLD.
    program_battery_red_hold: bool = field(
        default_factory=lambda: _env("PROGRAM_BATTERY_RED_HOLD", "true").strip().lower()
        not in ("0", "false", "no", "off"))

    # program-skip-finished-green (default-on; unset or blank = on, explicit false/0/no/off
    # = off): the idle-advance pass skips a program
    # that is all-done AND whose completion attempt recorded proof_written with the proof file
    # present, before any Plane read, dispatch or per-pass event; ONE typed
    # program_finished_green per program. Off == byte-identical. .env PROGRAM_SKIP_FINISHED_GREEN.
    program_skip_finished_green: bool = field(
        default_factory=lambda: _env("PROGRAM_SKIP_FINISHED_GREEN", "true").strip().lower()
        not in ("0", "false", "no", "off"))

    # green-recheck-clears-hold-under-finished-skip (default-on; unset or blank = on, explicit
    # false/0/no/off = off; acts only with
    # PROGRAM_SKIP_FINISHED_GREEN and RED_HOLD_RECHECK_ON_MAIN_MOVE on): the finished-green skip
    # runs before the held branch, so a green recheck of a battery-red hold was never resolved.
    # On: the skip first resolves the recheck's own hold (clear + typed
    # program_red_hold_recheck_cleared); any other hold is one typed program_red_hold_recheck_skipped.
    # Off == byte-identical. .env GREEN_RECHECK_CLEARS_UNDER_FINISHED_SKIP.
    green_recheck_clears_under_finished_skip: bool = field(
        default_factory=lambda: _env("GREEN_RECHECK_CLEARS_UNDER_FINISHED_SKIP", "true").strip().lower()
        not in ("0", "false", "no", "off"))

    # program-hold-dead-failed (default-on; unset or blank = on, an explicit false/0/no/off = off):
    # the idle-advance pass HOLDS (durable
    # ProgramHold, typed program_dead_failed_held, one notice) a program whose every node is
    # terminal with >=1 failed node that the reconciler's requeue rule
    # (executor._reconciler_owns) will never retry, instead of a stalled re-drive forever.
    # Off == byte-identical. .env PROGRAM_HOLD_DEAD_FAILED.
    program_hold_dead_failed: bool = field(
        default_factory=lambda: _env("PROGRAM_HOLD_DEAD_FAILED", "true").strip().lower()
        not in ("0", "false", "no", "off"))

    # red-battery-hold-main-moved-notice (default-on; unset or blank = on, an explicit
    # false/0/no/off = off; only acts when PROGRAM_BATTERY_RED_HOLD is also on): each idle
    # pass over a battery-red-held program reads the target's refs/heads/main through the one
    # git seam; a commit != the red attempt's sha and not yet announced emits ONE typed
    # program_red_hold_main_moved.
    # Off == byte-identical (no read, no event). .env RED_HOLD_MAIN_MOVED_NOTICE.
    red_hold_main_moved_notice: bool = field(
        default_factory=lambda: _env("RED_HOLD_MAIN_MOVED_NOTICE", "true").strip().lower()
        not in ("0", "false", "no", "off"))

    # B34: terminal resource GC — reclaim worktrees/leases, archive checkpoint
    # rows and prune events for runs terminal past this age (wall-clock seconds).
    gc_age_sec: int = field(default_factory=lambda: _env_int("GC_AGE_SEC", 86400))
    events_keep_days: int = field(default_factory=lambda: _env_int("EVENTS_KEEP_DAYS", 30))

    # bound-workspace-cleanup-attempts: max failed worktree-cleanup attempts per
    # subject (lease.run_id) before GC gives up — one typed give-up event, then no
    # further retries/stack traces for that subject. .env GC_CLEANUP_MAX_ATTEMPTS.
    gc_cleanup_max_attempts: int = field(
        default_factory=lambda: _env_int("GC_CLEANUP_MAX_ATTEMPTS", 5))

    # ── gates ──────────────────────────────────────────────────────────
    ship_approval: str = field(default_factory=lambda: _env("SHIP_APPROVAL", "plane"))  # plane | auto
    # merge-policy-default-enforce (B1): unset or blank = enforce; explicit off = off (the
    # pre-flip merge-without-tier-hold path). Value is strip().lower()-normalised; any other
    # value is kept as-is and, exactly as before, does not equal "enforce" (acts as off).
    merge_policy: str = field(
        default_factory=lambda: _env("MERGE_POLICY", "enforce").strip().lower() or "enforce")

    # merge-policy-tier-per-project (dark, default-off): when true AND
    # MERGE_POLICY=enforce, the ship-time merge TierConfig is resolved per project
    # (brief config_answers.risk_tier, else plan-config.yaml risk_tier) with a typed
    # merge_policy_tier_resolved; off -> the pre-existing hardcoded conservative
    # default, byte-identical.
    merge_gate_deterministic: bool = field(
        default_factory=lambda: _env("MERGE_GATE_DETERMINISTIC", "false").lower() == "true")

    # populate-evidence-bundle-at-ship (default-on; unset or blank = on, explicit
    # false/0/no/off = off): _wave_ship merges honestly-available ship-time facts (review
    # notes, diff size/docs-test-only, battery/targeted-test/lint carriers) into
    # evidence.json before the merge-tier consult. off -> the bundle + tier decision are
    # byte-identical to the pre-flip bundle (the populate call is skipped entirely).
    ship_evidence_populate: bool = field(
        default_factory=lambda: _env("SHIP_EVIDENCE_POPULATE", "true").strip().lower()
        not in ("0", "false", "no", "off"))

    # ship-red-check-job-log-tail (default-on; unset or blank = on, explicit
    # false/0/no/off = off): ship.wait_ci_green reads
    # the blocking check's job log on CIBlocked and _wave_ship carries a bounded, sanitised
    # tail into the work-failure record + board comment. off -> no job-log read; record and
    # comment byte-identical to today.
    ship_red_check_log_tail: bool = field(
        default_factory=lambda: _env("SHIP_RED_CHECK_LOG_TAIL", "true").strip().lower()
        not in ("0", "false", "no", "off"))

    # ship-red-same-branch-repair: a red check at ship feeds the CIBlocked evidence to the
    # implementer for at most this many same-branch repair rounds (loom/core/ship_repair.py).
    ship_red_repair_max_rounds: int = field(
        default_factory=lambda: _env_int("SHIP_RED_REPAIR_MAX_ROUNDS", 1))

    # ship-retry-reuses-opened-pr (default-on; unset or blank = on, an explicit
    # false/0/no/off = off): the ship step's ONE environment-class same-step retry reuses
    # the PR number the first attempt's open_pr returned instead of POSTing a second PR
    # (GitHub 422s it -> pause, run cb68e61c / PR 21). off -> the retry re-opens as before.
    ship_retry_reuse_pr: bool = field(
        default_factory=lambda: _env("SHIP_RETRY_REUSE_PR", "true").strip().lower()
        not in ("0", "false", "no", "off"))

    # ship-adopt-open-pr-on-resume (default-on; unset or blank = on, explicit
    # false/0/no/off = off): the ship step looks up the
    # branch's OPEN pull request (GET /pulls?head=owner:branch&base=main&state=open) before
    # creating one and adopts it (typed ship_open_pr_adopted), so a resumed ship whose PR was
    # already opened reaches merge instead of 422-looping. off -> no lookup, byte-identical.
    ship_adopt_open_pr: bool = field(
        default_factory=lambda: _env("SHIP_ADOPT_OPEN_PR", "true").strip().lower()
        not in ("0", "false", "no", "off"))

    # ship-wait-for-checks-to-register (default-on; unset or blank = on, explicit
    # false/0/no/off = off): ship.wait_ci_green treats
    # ZERO check runs on the head sha as 'not registered yet' and keeps polling up to
    # SHIP_ZERO_CHECKS_GRACE_SEC; a check appearing falls into today's pending/green/red
    # handling, an expired window ships as no-CI. Both outcomes emit a typed event.
    # off -> zero checks is an immediate vacuous pass, call sequence byte-identical.
    ship_zero_checks_grace: bool = field(
        default_factory=lambda: _env("SHIP_ZERO_CHECKS_GRACE", "true").strip().lower()
        not in ("0", "false", "no", "off"))
    ship_zero_checks_grace_sec: int = field(
        default_factory=lambda: _env_int("SHIP_ZERO_CHECKS_GRACE_SEC", 120))

    # ship-ci-wait-binds-pushed-head (default-on; unset or blank = on, explicit
    # false/0/no/off = off): the ship step's CI wait
    # polls the run workspace's HEAD as pushed (head_sha seam, read after push) rather than the
    # commit recorded before the prepush gate; a divergence emits ONE typed
    # ship_ci_wait_pushed_head_diverged, an unreadable head emits a typed
    # ship_ci_wait_pushed_head_unresolved and waits on the recorded commit. off -> byte-identical.
    ship_ci_wait_pushed_head: bool = field(
        default_factory=lambda: _env("SHIP_CI_WAIT_PUSHED_HEAD", "true").strip().lower()
        not in ("0", "false", "no", "off"))

    # probe-completion-announce-once (default-on; unset or blank = on, explicit
    # false/0/no/off = off): the B59 rerun watchdog proves and announces a finished program's
    # completion on the first COMPLETION pass only; a later pass whose newest status row for
    # the program is still a completion emits ONE typed probe_hold_already_proven and writes no
    # proof, runs no battery, records no probe_completion. off -> byte-identical.
    probe_completion_announce_once: bool = field(
        default_factory=lambda: _env("PROBE_COMPLETION_ANNOUNCE_ONCE", "true").strip().lower()
        not in ("0", "false", "no", "off"))

    # named-deliverable-diff-guard (default-on; unset or blank = on, explicit
    # false/0/no/off = off): the ship seam refuses a plan whose declared WRITE-mode
    # file_census deliverables are not all present in its diff (partial-delivery guard).
    # Off == the whole guard block is inert, byte-identical.
    named_deliverable_guard: bool = field(
        default_factory=lambda: _env("NAMED_DELIVERABLE_GUARD", "true").strip().lower()
        not in ("0", "false", "no", "off"))

    # run-terminal-status-from-typed-outcome: when true, graph_main derives a
    # run's terminal status from its typed outcome (shipped channel + satisfied/
    # failure event stream) instead of the result-channel evidence gate. Default
    # on (unset or blank = on); an explicit false/0/no/off keeps the earlier evidence-gate status.
    terminal_status_from_outcome: bool = field(
        default_factory=lambda: _env("TERMINAL_STATUS_FROM_OUTCOME", "true").strip().lower()
        not in ("0", "false", "no", "off"))

    # reconciler-substrate-repause: when true (DEFAULT ON — operator 2026-09-09),
    # every reconciler tick also runs
    # reconciler.repause_misclassified_substrate_runs, reclassifying runs stored
    # failed/work whose failure text carries a pinned substrate-limit marker to
    # resource_paused. False -> the pass is skipped with ONE typed
    # reconciler_substrate_repause_skipped event per reconciler loop.
    reconciler_substrate_repause: bool = field(
        default_factory=lambda: _env("RECONCILER_SUBSTRATE_REPAUSE", "true").lower() == "true")

    # program-durable-halt (2026-09-09 06:24-06:41: five superseded programs were
    # re-admitted by the idle-advance driver after a scheduler change, #384). When
    # true, a program halt — an executor HIGH-severity halt, or ANY node the durable
    # state says failed and nothing will re-admit (reason failed_node /
    # failed_node_with_dependents), while the program still has unfinished work —
    # is RECORDED in program_halts and CONSULTED by execute_program,
    # program_tick_drive and the idle-advance driver before any issue is admitted
    # (typed program_halted_skip). `python -m loom.plan resume` clears it. Default ON (unset or blank = on;
    # an explicit false/0/no/off = off): with it off no halt is recorded, consulted or reported, and every admission
    # path behaves exactly as before. The ONE change the knob does not gate is the
    # idle driver's stored-brief read: an UNPARSEABLE ProgramSource.brief_json is now
    # a typed program_source_brief_unparseable note plus a loud per-program skip
    # (idle tick reason "unreadable-brief") instead of a ValidationError that skipped
    # every other program in the pass — locked knob-off by
    # test_idle_advance_skips_an_unparseable_brief_with_the_knob_off.
    program_durable_halt: bool = field(
        default_factory=lambda: _env("PROGRAM_DURABLE_HALT", "true").strip().lower()
        not in ("0", "false", "no", "off"))

    # program-scenario-regression-halt (DARK, default-off): when true AND a checkout_path
    # is threaded into program_tick_drive, each successful issue re-runs the program's
    # authored acceptance scenarios; a scenario green at the prior red_status.jsonl
    # checkpoint that now reports red HALTS the program via the durable-halt substrate
    # (requires PROGRAM_DURABLE_HALT on for the halt row to be recorded/consulted).
    # Off == byte-identical prior behavior (the re-run block is never entered).
    # Overridable via .env PROGRAM_SCENARIO_REGRESSION_HALT.
    program_scenario_regression_halt: bool = field(
        default_factory=lambda: _env("PROGRAM_SCENARIO_REGRESSION_HALT", "false").lower() == "true")

    # relaunch-prior-failure-into-planning (DARK, default-off): when true, a PROGRAM node's
    # launch (execute_bindings.runner_launch) attaches the immediately previous run's WORK
    # failure (Run.failure_class + the run_failure event's error_tail) to the new run's need
    # as a typed rendered record; a miss emits relaunch_prior_failure_unavailable with its
    # reason. Off == need, brief and ledger byte-identical to today (block never entered).
    relaunch_prior_failure: bool = field(
        default_factory=lambda: _env("RELAUNCH_PRIOR_FAILURE", "false").lower() == "true")

    # refuse-unchanged-relaunch-after-two-fails (default-on; unset or blank = on, explicit false/0/no/off = off): when on, a PROGRAM
    # node's launch (execute_bindings.runner_launch) REFUSES before create_run when the
    # node's last two runs both ended failed/work with an EQUAL FailureSignature and an
    # unchanged operator-authored need (typed relaunch_refused_unchanged; no run row).
    # Missing/unreadable evidence never refuses. Off == launch byte-identical to today. .env REFUSE_UNCHANGED_RELAUNCH.
    refuse_unchanged_relaunch: bool = field(
        default_factory=lambda: _env("REFUSE_UNCHANGED_RELAUNCH", "true").strip().lower()
        not in ("0", "false", "no", "off"))

    # node-plan-head-staleness-report (DARK, default off): "report" makes a PROGRAM node's launch (execute_bindings.runner_launch) emit one typed node_plan_head_staleness verdict, or a node_plan_head_staleness_miss carrying its reason, before create_run. Report is the only mode. Any other non-off value emits a miss with reason unrecognized_mode. Off == launch byte-identical to today. .env NODE_PLAN_HEAD_STALENESS.
    node_plan_head_staleness: str = field(
        default_factory=lambda: _env("NODE_PLAN_HEAD_STALENESS", "off").strip().lower() or "off")

    # program-work-failure-evidence-relaunch (DARK, default-off): when true, a program
    # issue's FIRST work-class run failure (executor drivers) relaunches that issue exactly
    # once through the same launch seam, so RELAUNCH_PRIOR_FAILURE attaches the failure
    # evidence; evidence switch off -> no relaunch, typed skip. Off == byte-identical.
    program_work_failure_relaunch: bool = field(
        default_factory=lambda: _env("PROGRAM_WORK_FAILURE_RELAUNCH", "false").lower() == "true")

    # frozen-files-guard (default-on; unset or blank = on, explicit false/0/no/off = off):
    # when true, graph._wave_execute REFUSES, before
    # workspace provisioning and before any implementer session, a plan whose allowed_files or
    # write-mode file_census names a path in the run brief's frozen_files (one typed
    # frozen_file_plan_refused per path), and the push guard restores every frozen path changed
    # since the plan's base sha before any push (one typed frozen_file_restored per path).
    # Off == byte-identical to today.
    frozen_files_guard: bool = field(
        default_factory=lambda: _env("FROZEN_FILES_GUARD", "true").strip().lower()
        not in ("0", "false", "no", "off"))

    # run-contract-seeded-from-node-census (default-on per the owner's on-by-default rule of
    # 2026-11-16; unset or blank = on, explicit false/0/no/off = off): when on, graph._schedule
    # merges the run brief's declared_file_census WRITE-mode paths into every plan's
    # allowed_files (union, never removing a model-scoped file) and its declared_boundaries
    # verbatim into each plan's declared_boundaries; one typed
    # run_contract_seeded_from_census per seeded plan. No census and no boundaries -> no
    # change, no event. Off == byte-identical to before. .env RUN_CONTRACT_SEED_FROM_CENSUS.
    run_contract_seed_from_census: bool = field(
        default_factory=lambda: _env("RUN_CONTRACT_SEED_FROM_CENSUS", "true").strip().lower()
        not in ("0", "false", "no", "off"))

    # unchanged-workspace-decided-before-gates (default-on; unset or blank = on, explicit
    # false/0/no/off = off): when true, graph._wave_execute
    # decides a build that left the workspace unchanged BEFORE any build gate or reviewer: every
    # named deliverable present -> plan Done (already_delivered); else ONE implementer repair
    # round, still unchanged/absent -> work failure. One typed unchanged_workspace_decided per
    # decision. Off == byte-identical to today.
    unchanged_workspace_decision: bool = field(
        default_factory=lambda: _env("UNCHANGED_WORKSPACE_DECISION", "true").strip().lower()
        not in ("0", "false", "no", "off"))

    # library-deliverable-test-use-credit (default-on; unset or blank = on, explicit
    # false/0/no/off = off): when true AND the run brief
    # declares library_deliverable, the ship-path wiring gate credits each ORPHAN new public
    # symbol a changed test file uses beyond importing it (one typed
    # wiring_library_test_use_credited per credit). Off == byte-identical.
    wiring_library_test_credit: bool = field(
        default_factory=lambda: _env("WIRING_LIBRARY_TEST_CREDIT", "true").strip().lower()
        not in ("0", "false", "no", "off"))

    # library-battery-test-program-binding (default-on; unset or blank = on, explicit
    # false/0/no/off = off): when true AND the brief declares
    # library_deliverable, the battery author binds every scenario to the target's test program
    # (pytest) plus a non-empty selector; a foreign program or a target naming no test program is
    # refused typed (battery_library_binding_refused). Off == byte-identical prompts.
    battery_library_test_binding: bool = field(
        default_factory=lambda: _env("BATTERY_LIBRARY_TEST_BINDING", "true").strip().lower()
        not in ("0", "false", "no", "off"))

    # library-switch-pair-mismatch-refusal (default-on; unset or blank = on, explicit
    # false/0/no/off = off): when true, `loom.plan run` REFUSES a
    # brief declaring library_deliverable while exactly one of WIRING_LIBRARY_TEST_CREDIT /
    # BATTERY_LIBRARY_TEST_BINDING is on (typed library_switch_pair_refused, before any model call).
    # Off == the half-on state is only observed (library_switch_pair_half_on_observed).
    library_switch_pair_refusal: bool = field(
        default_factory=lambda: _env("LIBRARY_SWITCH_PAIR_REFUSAL", "true").strip().lower()
        not in ("0", "false", "no", "off"))

    # library-red-row-outcome-class (default-on; unset or blank = on, explicit
    # false/0/no/off = off): when true AND BATTERY_LIBRARY_TEST_BINDING
    # is on AND the brief declares library_deliverable, each RED completion-battery row carries
    # outcome_class (selected_test_missing | no_tests_collected | test_failed | unclassified), the
    # red event evidence carries it and the battery-red hold reason names it. Off == byte-identical.
    library_red_outcome_class: bool = field(
        default_factory=lambda: _env("LIBRARY_RED_OUTCOME_CLASS", "true").strip().lower()
        not in ("0", "false", "no", "off"))

    # program-single-owner (default-on; unset or blank = on, explicit false/0/no/off = off):
    # when true, persist_plan REFUSES a second approved program whose deliverables (brief
    # use-case ids / issue advances) or program slug collide with an ACTIVE program on the
    # same target repo (typed program_single_owner_refused, raised before any Plane write).
    # Off == byte-identical to prior behavior.
    program_single_owner: bool = field(
        default_factory=lambda: _env("PROGRAM_SINGLE_OWNER", "true").strip().lower()
        not in ("0", "false", "no", "off"))

    # halted-program-name-preplan-refusal (default-on; unset or blank = on, explicit
    # false/0/no/off = off): `python -m loom.plan run` and
    # `persist --plan` refuse a brief whose program slug + repo match a DURABLY HALTED program
    # (persist.halted_name_matches: the save-time adoption match + edges.get_halt) before any
    # planner call or board write; ONE typed halted_program_name_refused naming the program,
    # halt reason and the two ways forward (resume / new name), exit 1. Off == byte-identical.
    # .env HALTED_PROGRAM_NAME_PREPLAN_REFUSAL.
    halted_program_name_preplan_refusal: bool = field(
        default_factory=lambda: _env("HALTED_PROGRAM_NAME_PREPLAN_REFUSAL", "true").strip().lower()
        not in ("0", "false", "no", "off"))

    # plane-program-identifier-unique (default-on; unset or blank = on, explicit
    # false/0/no/off = off): persist_plan creates a NEW program's Plane project with
    # name = _project_name (unchanged) and identifier = _unique_identifier(goal base, slug,
    # attempt) — goal-prefix + slug digest — retried on the captured 409 within
    # _IDENTITY_MAX_ATTEMPTS, one typed event per choice/conflict/exhaustion.
    # Off == the earlier suffixed-identity retry path. .env PROGRAM_IDENTIFIER_UNIQUE.
    program_identifier_unique: bool = field(
        default_factory=lambda: _env("PROGRAM_IDENTIFIER_UNIQUE", "true").strip().lower()
        not in ("0", "false", "no", "off"))

    # program-save-retry-adopts-local (default-on; unset or blank = on, explicit
    # false/0/no/off = off): persist_plan reads the durable creation record
    # (persist-record-<slug>.json) left by a save that failed part way and adopts the recorded
    # board project + issues by id, creating only the missing ones (typed
    # program_save_retry_adopted / _skipped / _refused). Implies writing the record.
    # Off == the earlier save-retry path. .env PROGRAM_SAVE_RETRY_ADOPT.
    program_save_retry_adopt: bool = field(
        default_factory=lambda: _env("PROGRAM_SAVE_RETRY_ADOPT", "true").strip().lower()
        not in ("0", "false", "no", "off"))

    # wire-grounding-preflight-refusal (dark, default-off): when true, `python -m
    # loom.plan run` runs the deterministic zero-token grounding pre-check
    # (loom.plan.grounding_preflight.check_grounding) after brief-shape validation and
    # before the planner; a non-empty findings list REFUSES planning (exit 1, typed
    # grounding_preflight_refused quoting each claim + repo evidence). Default false
    # (DARK): findings never refuse but still surface a typed
    # grounding_preflight_findings_shadowed observation (no silent seam) so the
    # false-positive rate is gathered before the later live flip.
    grounding_preflight_refuse: bool = field(
        default_factory=lambda: _env("GROUNDING_PREFLIGHT_REFUSE", "false").lower() == "true")

    # require-brief-target-checkout (default-on per the owner's on-by-default rule of
    # 2026-11-16; unset or blank = on, explicit false/0/no/off = off): when on, `python -m
    # loom.plan run` REFUSES a brief whose config_answers['checkout'] is absent or not a
    # present directory, before any model-token stage, with a typed
    # brief_missing_target_checkout event naming the missing target checkout. Off ==
    # byte-identical prior behavior (an absent checkout silently skips grounding).
    require_brief_checkout: bool = field(
        default_factory=lambda: _env("REQUIRE_BRIEF_CHECKOUT", "true").strip().lower()
        not in ("0", "false", "no", "off"))

    # program-plan-plane-reachability-preflight (default-on; unset or blank = on, explicit false/0/no/off = off): when on, a SAVING
    # `python -m loom.plan run` (not --dry-run, PLANE_WORKSPACE_SLUG set) probes Plane once
    # before any model call and stops (exit 1, typed planning_plane_unreachable_refused,
    # §6.1-classified) when Plane is unreachable. Off == byte-identical (no probe, no event). BOARD_BACKEND=local never probes (preflight.check_plane_reachable short-circuits first).
    plan_plane_reachability_preflight: bool = field(
        default_factory=lambda: _env("PLAN_PLANE_REACHABILITY_PREFLIGHT", "true").strip().lower()
        not in ("0", "false", "no", "off"))

    # ── ship seam (GRAPH-SPEC §4) ──────────────────────────────────────
    github_api_base: str = field(default_factory=lambda: _env("GITHUB_API_BASE", "https://api.github.com"))
    ci_poll_deadline_sec: int = field(default_factory=lambda: _env_int("CI_POLL_DEADLINE_SEC", 1800))

    # ── plane (work-state backbone; version pinned in deploy/plane) ────
    plane_base_url: str = field(default_factory=lambda: _env("PLANE_BASE_URL", "http://localhost:8091"))
    plane_api_token: str = field(default_factory=lambda: _env("PLANE_API_TOKEN", ""))
    plane_workspace_slug: str = field(default_factory=lambda: _env("PLANE_WORKSPACE_SLUG", ""))
    plane_webhook_secret: str = field(default_factory=lambda: _env("PLANE_WEBHOOK_SECRET", ""))
    # plane-webhook-registration-health-probe (dark, default-off): the read-only
    # webhook_probe.run_webhook_health_probe entry no-ops unless this is true, so
    # production is byte-identical until an operator enables the probe.
    plane_webhook_health_probe: bool = field(
        default_factory=lambda: _env("PLANE_WEBHOOK_HEALTH_PROBE", "false").lower() == "true")
    # Public URL loom's /webhooks/plane route is reachable at (webhook-health url-mismatch
    # check). Blank -> the host/scheme comparison is skipped (active + serving-route checks
    # still run); never inferred from the loopback bind address.
    plane_webhook_url: str = field(default_factory=lambda: _env("PLANE_WEBHOOK_URL", ""))
    # board-backend-setting-resolver: RAW work-board backend name. Never read directly —
    # loom.board_backend.resolve_board_backend resolves it (blank -> local, source default;
    # any value but plane/local -> typed refusal). Blank default keeps default vs operator-set distinct.
    board_backend: str = field(default_factory=lambda: _env("BOARD_BACKEND", ""))
    # local-board-program-missing-nodes-hold (default-on; unset or blank = on, an explicit
    # false/0/no/off = off): under BOARD_BACKEND=local the tick/execute/idle admission holds a
    # program whose persisted nodes are absent from the local board, and resume/release of that
    # hold is refused while they stay absent. Off = byte-identical.
    local_board_program_nodes_hold: bool = field(
        default_factory=lambda: _env("LOCAL_BOARD_PROGRAM_NODES_HOLD", "true").strip().lower()
        not in ("0", "false", "no", "off"))
    # board-comments-on-run-program-pages (default-on; unset or blank = on, explicit
    # false/0/no/off = off): /runs/{run_id} and
    # /ui/programs/{program_id} read the configured board's comments for their issue(s)
    # (loom.ui.board_comments) and show each comment's text, HTML-escaped. Only the local
    # board is read; any other backend is a typed board_comments_read_skipped. Off == byte-identical.
    board_comments_on_pages: bool = field(
        default_factory=lambda: _env("BOARD_COMMENTS_ON_PAGES", "true").strip().lower()
        not in ("0", "false", "no", "off"))
    # program-dag-use-case-acceptance-lights (default-on; explicit false/0/no/off = off): /ui/dag one light per
    # brief use case (pass | fail | not-yet-run) read from the program's recorded battery ledger
    # (loom.ui.dag_acceptance). Off == byte-identical page, no battery read, no event.
    dag_acceptance_lights: bool = field(
        default_factory=lambda: _env("DAG_ACCEPTANCE_LIGHTS", "true").strip().lower()
        not in ("0", "false", "no", "off"))
    # escalation-answer-cli (default-on; explicit false/0/no/off = off): `python -m loom.plan
    # answer-escalation` and the run page's answer form write a VP escalation answer to the
    # escalation issue on the configured board and resume through
    # loom.server.approval.approve_wait (loom.escalation_answer). Off = command and page handler
    # refuse typed (escalation_answer_refused), no form, byte-identical.
    escalation_answer: bool = field(
        default_factory=lambda: _env("ESCALATION_ANSWER", "true").strip().lower()
        not in ("0", "false", "no", "off"))
    # owner-resume-blocked-run-cli (default-on; explicit false/0/no/off = off): `python -m
    # loom.plan resume-blocked` (and later the run page) resume a run paused on a Blocked issue
    # via loom.owner_resume, which calls the graph's own _resume_issue. Off = refused with no
    # ledger/board write, byte-identical.
    owner_resume_blocked: bool = field(
        default_factory=lambda: _env("OWNER_RESUME_BLOCKED", "true").strip().lower()
        not in ("0", "false", "no", "off"))
    # wire-deploy-verify-rollback (default-on; unset or blank = on, explicit
    # false/0/no/off = off): a verified self-deploy records a B33 pending-deploy entry
    # {deployed_sha, predecessor_sha, verify_by} and the watchdog's separate
    # `python -m loom.liveness deploy-verify` pass resolves it via loom.deploy_verify (healthy ->
    # cleared; unhealthy past deadline -> rollback to predecessor). Off == byte-identical.
    deploy_verify_rollback: bool = field(
        default_factory=lambda: _env("DEPLOY_VERIFY_ROLLBACK", "true").strip().lower()
        not in ("0", "false", "no", "off"))

    # probe-brief-read-failure-events (default-on; unset or blank = on, explicit false/0/no/off = off):
    # the rerun watchdog's probe-brief read (rerun_bindings._brief_use_case_ids) emits ONE typed
    # probe_brief_unreadable {program_id, exception_class} when the brief EXISTS but cannot be
    # read/parsed. A missing brief stays silent; declared use cases stay []. Off == byte-identical ledger.
    probe_brief_read_failure_events: bool = field(
        default_factory=lambda: _env("PROBE_BRIEF_READ_FAILURE_EVENTS", "true").strip().lower()
        not in ("0", "false", "no", "off"))

    # ── auth / tenancy ─────────────────────────────────────────────────
    loom_port: int = field(default_factory=lambda: _env_int("LOOM_PORT", 5757))  # MUST match the GitHub OAuth app's registered callback port (catalog external_registrations)
    github_client_id: str = field(default_factory=lambda: _env("GITHUB_CLIENT_ID", ""))
    github_client_secret: str = field(default_factory=lambda: _env("GITHUB_CLIENT_SECRET", ""))
    # oauth-callback-host-canonical-redirect (unset by default): the registered GitHub OAuth
    # callback URL (e.g. http://localhost:5757/auth/callback). When set, GET /auth/github on any
    # other scheme/host/port 307-redirects to /auth/github on the callback origin BEFORE the state
    # cookie is minted, so the cookie lands on the host GitHub returns to. Blank == today.
    oauth_callback_url: str = field(default_factory=lambda: _env("OAUTH_CALLBACK_URL", ""))
    # LOOM_SECRET_KEY MUST be high-entropy random (openssl rand -hex 32): the
    # vault's Fernet key is a raw sha256 of it, with no KDF stretching.
    loom_secret_key: str = field(default_factory=lambda: _env("LOOM_SECRET_KEY", ""))
    session_ttl_hours: int = field(default_factory=lambda: _env_int("SESSION_TTL_HOURS", 720))
    # Secure-flag on auth cookies. Only a plain-http localhost dev run sets false.
    cookie_secure: bool = field(
        default_factory=lambda: _env("COOKIE_SECURE", "true").lower() != "false"
    )

    # ── server ─────────────────────────────────────────────────────────
    server_host: str = field(default_factory=lambda: _env("SERVER_HOST", "127.0.0.1"))
    server_port: int = field(default_factory=lambda: _env_int("SERVER_PORT", 5757))


_config: Config | None = None


def load_env() -> None:
    """Load .env into os.environ (no override). ENTRYPOINTS ONLY — the server
    factory and graph_main call this; config() itself never touches .env, so
    tests that monkeypatch os.environ are hermetic by construction. A .env
    reaching a test through config() was a lived incident (2026-08-02: a
    provisioned clone's SHIP_APPROVAL=auto pierced a delenv fixture and
    quarantined two innocent delegated runs — the V2 'ambient-env-dependent
    tests' regression class)."""
    load_dotenv()


def config() -> Config:
    """Return the process-wide Config from os.environ (see load_env)."""
    global _config
    if _config is None:
        _config = Config()
    return _config


def reset_config() -> None:
    """Drop the cached Config (tests only — after monkeypatching the env)."""
    global _config
    _config = None
