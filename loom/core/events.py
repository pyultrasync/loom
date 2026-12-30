"""Append-only JSONL event ledger + typed work-failure records.

GRAPH-SPEC.md v4 §6.2 (capture streams, V2 ancestry) and §6.1 (only WORK-class
failures produce a failure record; resource/environment PAUSES produce none).
Every ts read goes through an injectable ``now=`` seam.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from loom.findings import FindingsLedger, class_slug_for

SCHEMA_VERSION = 1

# Blocker-halt typing: a failed blocker issue halts its transitive dependents
event_blocker_halted_dependents = "blocker_halted_dependents"

# program_tick idempotency: a ready issue already launched (running/terminal
# program_nodes row) is skipped this tick, never relaunched (no-silent-seams)
event_program_tick_skip_launched = "program_tick_skip_launched"

# program_tick ownership guard: a ready issue that already has a LIVE run row
# (queued/running/awaiting_approval/resuming/quota_paused/resource_paused) is
# never launched again — the 2026-09-07 19:42 double launch (dc7bcbbd resuming
# after a restart, dd88d1b9 launched on top; the duplicate's failure overwrote the
# node verdict while the owner shipped PR #18). Detail names the owning run.
event_program_tick_skip_live_run = "program_tick_skip_live_run"

# Sanctioned expected-failure exclusion: the per-run battery gate drops a scenario
# carrying Scenario.expected_fail_reason (red-by-design, B60) from its quarantine
# decision; each exclusion emits this typed event (no silent skip).
event_battery_expected_fail_excluded = "battery_expected_fail_excluded"

# Program-completion expected-fail gate (B60): completion is HELD while any
# marker-carrying (Scenario.expected_fail_reason) scenario is still red across the
# program, ALLOWED once every marked scenario turns green. Each evaluation emits
# exactly one of these — held (with the outstanding scenarios + reasons) or cleared
# (with the satisfied scenarios) — never a silent completion.
event_program_completion_held = "program_completion_held"
event_program_completion_gate_cleared = "program_completion_gate_cleared"

# gate-completion-on-marked-scenario-check: the DARK completion-WRITE gate
# (write_proof) held the completion record because the marked-scenario gate
# (evaluate_completion_gate) returned a not-permitted verdict. Emitted at the
# write site (distinct from event_program_completion_held emitted inside the gate)
# so the held WRITE is itself a loud typed decision, never a silent skipped write.
event_program_completion_write_held = "program_completion_write_held"

# Promised-scenario completion gate (B60): distinct from the expected-fail gate
# above — completion is HELD while ANY promised scenario (every committed
# scenario_*.py, not only marked ones) has a latest persisted status that is not
# green (red OR never-passed), CLEARED once every promised scenario is green. Each
# evaluation emits exactly one — held (with the failing scenarios) or cleared (with
# the attached passing-run record) — never a silent completion.
event_program_scenario_pass_gate_held = "program_scenario_pass_gate_held"
event_program_scenario_pass_gate_cleared = "program_scenario_pass_gate_cleared"

# Fleet drain→restart→resume episode (dark, DRAIN_RESTART_EXECUTOR). One typed
# event per phase; a classified phase failure emits fleet_phase_failure_held and the
# episode stays OPEN (admissions never re-opened) until an operator resolves it.
event_fleet_drain_armed = "fleet_drain_armed"
event_fleet_quiesced = "fleet_quiesced"
event_fleet_restart_triggered = "fleet_restart_triggered"
event_fleet_verified = "fleet_verified"
event_fleet_resumed = "fleet_resumed"
event_fleet_phase_failure_held = "fleet_phase_failure_held"

# Running-sha currency drift (loom-running-sha-currency-check): the currency check
# compares the sha the running server FROZE at boot against the live on-disk HEAD;
# a mismatch is a pulled-but-unrestarted checkout. This typed event carries both
# shas and the guarded restart is invoked (never a silent 'current').
event_self_deploy_running_sha_drift = "self_deploy_running_sha_drift"

# completion-attempt-blocks-self-deploy (COMPLETION_ATTEMPT_BLOCKS_RESTART, dark): a completion
# attempt dispatched within COMPLETION_ATTEMPT_ACTIVE_WINDOW_SEC counted as active work.
# Self-deploy idle check reported not idle (detail: behind, attempts[{program_id, age_sec}]).
event_self_deploy_completion_attempt_active = "self_deploy_completion_attempt_active"
# Guarded `make deploy-restart` refused (detail: attempts[{program_id, age_sec}]).
event_deploy_restart_refused_completion_attempt = "deploy_restart_refused_completion_attempt"
# stale-dispatch-marker-redispatch (COMPLETION_ATTEMPT_REDISPATCH_STALE, dark): once per server
# start, a dispatched marker older than COMPLETION_ATTEMPT_ACTIVE_WINDOW_SEC was re-dispatched ONCE
# (detail: program_id, attempt_id, marker_age_sec, window_sec, reason, battery).
event_program_completion_attempt_redispatched = "program_completion_attempt_redispatched"
# A stale dispatched marker that could not be re-dispatched (detail: program_id, attempt_id,
# marker_age_sec, reason) — never a silent skip.
event_program_completion_attempt_redispatch_skipped = "program_completion_attempt_redispatch_skipped"

# Planner⇄reviewer bounded amend loop (planner-reviewer-bounded-rounds): one typed
# event per amend round carrying the round index, the severity-tagged findings fed
# back to the planner, and whether they repeat the prior round verbatim (no forward
# progress). Emitted through run_planning's injectable ledger= seam, never a bare return.
event_planning_review_round = "planning_review_round"
# Planner transport body unparseable before the ONE bounded re-ask (pipeline
# _plan_from_transport): the CLI run path lands it on the durable ledger with the
# stage/attempt/error the pipeline recorded — never the no-op seam.
event_planning_transport_unparseable = "planning_transport_unparseable"

# Terminal planning escalation (preserve-and-attribute-planning-escalation): a run_planning
# outcome that escalated to the operator (planner/reviewer unparseable or review_rejected).
# Emitted once at the CLI escalation exit through write_planning_escalation's ledger= seam,
# carrying run_id=<program slug>, the reason/findings, the durable escalation-artifact path
# (which holds the FULL rejected plan), and program_id — EXPLICITLY empty pre-persist
# ("program_association": "none-pre-persist"), never silently omitted (B48 no-silent-seams).
event_planning_escalated = "planning_escalated"


# deterministic-final-finding-repair-pass (DARK, default-off): run_planning granted ONE
# bounded extra planner amend because the round cap was exhausted with deterministic
# (validate_plan) findings only -- findings that never reached the planner as an amend.
# Emitted through the ledger= seam exactly once when the extra pass is granted (no silent
# divergence from the normal escalate path); off-knob runs never emit it.
event_planning_deterministic_final_repair = "planning_deterministic_final_repair"

# Stale battery-scenario re-author (battery-author-reauthor-stale-scenario): a
# pre-existing scenario file whose SCENARIO identity does not match the program being
# planned ('mismatch') or which cannot be parsed to a SCENARIO ('malformed') is
# RE-AUTHORED in place rather than halting the planning run; this typed event carries the
# reason and the affected scenario_file/program_id (no silent overwrite, no halt).
event_battery_scenario_reauthored = "battery_scenario_reauthored"

# Server idle program-advance (program-tick-idle-advance): the reconciler idle loop
# advances every approved, unheld persisted program on its own tick. Exactly one of
# these is emitted per unheld program per pass, carrying reason in {advanced, no-repo,
# lease-held} plus the launched issue-ids (no bare return-None / silent skip).
event_program_idle_tick = "program_idle_tick"

# idle-pass-program-advance-failure-event: one program's idle-pass advance
# (program_tick_drive) raised. ONE per failure signature per program (signature =
# exception_class + reason, compared on the bounded reason); not repeated while the same
# signature repeats, re-recorded on a new signature or after a successful advance.
# Dedup is in-memory per process (one re-emission after restart is expected). A message
# embedding volatile data (timestamps, ids) defeats dedup -- accepted. run_id = plan_slug =
# program_id. detail: {program_id, exception_class (type(exc).__name__), reason (str(exc)[:500])}.
event_program_advance_failed = "program_advance_failed"

# Driver refuses to submit while a self-deploy kickstart is pending
# (driver-refuse-submit-during-kickstart): the idle-advance driver must not submit
# new runs into an in-memory runner about to be killed and replaced by a pending
# self-deploy restart (liveness.is_restart_pending). Each declined program emits
# this typed skip carrying program_id + reason (no silent return); the DB row stays
# queued for the successor/reconciler to claim.
event_driver_submit_skipped_kickstart_pending = "driver_submit_skipped_kickstart_pending"

# Server background-loop observability (server-loop-heartbeat-isolation): the
# reconciler_loop emits exactly one heartbeat per full pass (tick counter + wall
# ts a watchdog can read) and isolates each sub-pass — a raising sub-pass emits
# pass_failed (pass name + exception class + reason) and the loop continues,
# never a silent loop death (B48 no-silent-seams).
event_server_loop_heartbeat = "server_loop_heartbeat"
event_server_loop_pass_failed = "server_loop_pass_failed"

# Watchdog false-healthy kickstart (watchdog-stale-heartbeat-kickstart): the launchd
# watchdog reads the reconciler-loop heartbeat beat and, when it is STALE while
# /healthz still answers 200 (a wedged background loop the server-beat/health check
# misses), fires the existing kickstart path. Emitted once per tick the loop is
# stale-while-healthy, carrying verdict + beat age + threshold; a synthetic run_id
# ('loom-watchdog') keeps it OFF the run path (an infra event, never a run-path step).
event_watchdog_heartbeat_stale_kickstart = "watchdog_heartbeat_stale_kickstart"

# Gate-failure terminal disposition (run-gate-failure-records-failed): a run whose
# plans resolved ONLY to gate/work failures — failed_plans present, NO shipped PR and
# NO satisfied verdict — is recorded FAILED (never done); a finished node reading
# `done` there would mean nothing landed. Emitted once at the graph_main done-guard
# divergence, carrying the failure_class + terminal evidence (no silent 'done').
event_run_gate_failed = "run_gate_failed"

# Terminal-status-from-typed-outcome (run-terminal-status-from-typed-outcome):
# when TERMINAL_STATUS_FROM_OUTCOME is on, a run whose typed outcome shows no
# shipped PR and no VERIFIED satisfied claim is recorded FAILED; this typed event
# carries the derived failure_class + reason + terminal evidence (no silent done).
event_run_terminal_from_outcome = "run_terminal_from_outcome"

# Terminal-status CAS yield (run-terminal-status-single-cas-writer): the run's
# terminal status is written by exactly one compare-and-swap writer keyed on the
# OBSERVED status. When a terminal verdict has already landed, a later
# (lower-authority) stamp CAS-fails and emits this event carrying attempted +
# observed instead of clobbering the verdict (no silent overwrite, no swallowed no-op).
event_run_terminal_cas_yield = "run_terminal_cas_yield"

# Operator cancel of a RUNNING run (cancel-stops-work-frees-slot): Runner.cancel
# terminates the live child (killpg SIGTERM) and frees its admission slot; this
# typed event fires EXACTLY on that RUNNING branch, colocated with the killpg, so
# a cancel that actually signals a child is never silent.
# Never fired for a queued/paused/terminal (not-running) cancel — that is a no-op.
event_run_cancelled = "run_cancelled"

# Program silent-limbo stall (program-stalled-terminal-no-proof): a program whose
# every node reached a terminal state (done/failed) but whose acceptance battery
# never ran and for which no completion proof exists is neither complete nor failed.
# The idle tick emits exactly ONE of these per program (gated on the ledger not
# already carrying one for the program) carrying the terminal node ids + the
# missing-proof reason — the single operator notice, never a per-tick re-notify.
event_program_stalled = "program_stalled"

# program-completion-battery-on-idle (COMPLETION_BATTERY_ON_IDLE, dark): the idle tick makes
# ONE durable acceptance-battery attempt per finished program (marker file under
# <state>/completion_attempts/). Each kind is emitted once per outcome, never per tick:
# _dispatched (off-loop worker spawned), _proof_written (all green -> PROOF written),
# _red (a scenario red), _failed (checkout/battery/write failure, typed failure_class),
# _no_battery (no declared battery / no scenarios), _skipped (probe-owned / proof exists).
event_program_completion_battery_dispatched = "program_completion_battery_dispatched"
event_program_completion_proof_written = "program_completion_proof_written"
event_program_completion_battery_red = "program_completion_battery_red"
event_program_completion_battery_failed = "program_completion_battery_failed"
event_program_completion_battery_no_battery = "program_completion_battery_no_battery"
event_program_completion_battery_skipped = "program_completion_battery_skipped"
# completion-proof-lists-own-attempt: emitted once after
# the on-idle green proof is written with its own attempt listed (detail: program_id, sha).
event_program_completion_proof_attempt_listed = "program_completion_proof_attempt_listed"

# red-battery-program-hold (DARK, PROGRAM_BATTERY_RED_HOLD): the idle tick that reads a RED
# completion-battery attempt for an un-held finished program holds it (ProgramHold) and emits
# _held ONCE per hold. detail: {program_id, reason="battery_red", red, output, output_empty,
# battery, sha, held_at, hold_reason}. A later idle pass that skips that held program emits
# _hold_skipped ONCE per hold epoch. detail: {program_id, reason="battery_red", held_at,
# hold_reason}.
event_program_battery_red_held = "program_battery_red_held"
event_program_battery_red_hold_skipped = "program_battery_red_hold_skipped"

# red-battery-hold-main-moved-notice (DARK, RED_HOLD_MAIN_MOVED_NOTICE): an idle pass over a
# battery-red-held program read the target's main and found a commit != the red attempt's sha,
# not announced before for that (red_sha, main_sha). ONE per new commit. detail: {program_id,
# red_sha, main_sha, held_at, ref="refs/heads/main", notice}.
event_program_red_hold_main_moved = "program_red_hold_main_moved"
# ... the main read failed; no announcement, the pass continues. detail: {program_id, red_sha,
# held_at, ref, reason: "read_error"|"empty_reply", error}.
event_program_red_hold_main_read_failed = "program_red_hold_main_read_failed"

# red-battery-hold-recheck-on-main-move (DARK, RED_HOLD_RECHECK_ON_MAIN_MOVE): one battery
# attempt per new main commit of a battery-red hold. _dispatched once per checked commit
# detail: {program_id, red_sha, checked_sha, held_at, outcome}. _cleared (green; hold cleared)
# detail: {program_id, red_sha, checked_sha, sha, prior_held_at, proof}. _reheld (red; new
# evidence) detail: {program_id, red_sha, checked_sha, sha, prior_held_at, held_at, red,
# hold_reason}. _skipped ONCE per (held_at, reason, main_sha) detail: {program_id, held_at,
# reason: main-not-moved|already-checked|recheck-in-flight|hold-changed|recheck-marker-unreadable,
# main_sha?, checked_sha?}.
event_program_red_hold_recheck_dispatched = "program_red_hold_recheck_dispatched"
event_program_red_hold_recheck_cleared = "program_red_hold_recheck_cleared"
event_program_red_hold_recheck_reheld = "program_red_hold_recheck_reheld"
event_program_red_hold_recheck_skipped = "program_red_hold_recheck_skipped"

# program-skip-finished-green (DARK, PROGRAM_SKIP_FINISHED_GREEN): the idle-advance pass
# found a program all-done (every program_nodes row done, no unfinished issue) whose completion
# attempt reads proof_written with its proof file present. ONE per program; later passes skip it
# with no per-pass event. detail: {program_id, reason="all-done-green-proof", proof, battery, sha}.
event_program_finished_green = "program_finished_green"

# program-scenario-regression-halt (B60 part three): after a program issue completes
# successfully its acceptance scenarios are re-run; a scenario green at the prior
# red_status.jsonl checkpoint that now reports red HALTS the program. Exactly one of
# these fires per post-success check: _halt (regressed, carries regressed scenario_ids
# + triggering issue), _cleared (ran, none regressed), _skipped (feature on but no
# checkout to run against — never a silent skip).
event_program_scenario_regression_halt = "program_scenario_regression_halt"
event_program_scenario_regression_cleared = "program_scenario_regression_cleared"
event_program_scenario_regression_skipped = "program_scenario_regression_skipped"

# Grounding-gate bounded re-author (grounding-gate-bounded-reauthor-round): a
# behavior-not-text authoring-gate refusal no longer halts the planning run — the
# exact finding is fed back to the author for a bounded number of re-author rounds.
# Exactly one of these is emitted per re-author round carrying the round index + the
# refusal finding; exhaustion re-raises the loud AuthoringGateError to the operator.
event_grounding_gate_reauthor = "grounding_gate_reauthor"


# Green-before-build bounded re-author (green-before-build-reauthor-loop): a red-verify
# that reports GREEN pre-build (P42 red-green identity) no longer halts the planning run
# when BATTERY_RED_REAUTHOR_MAX >= 1 — the finding is fed back to the author for a bounded
# number of re-author rounds. Exactly one of these is emitted per round carrying the round
# index + finding; exhaustion re-raises the loud RedGateError to the operator.
event_red_gate_reauthor = "red_gate_reauthor"

# Durable approved-plan write (planning-durable-plan-artifact): the planning run
# serializes the APPROVED ProgramPlan to its durable, slug-addressed artifact file
# BEFORE the persist step runs, so a persist failure costs a cheap persist-only
# retry, not a full planning re-run. Exactly one of these is emitted at the write
# site carrying the program slug + artifact path (no silent write).
event_approved_plan_durable_write = "approved_plan_durable_write"


# Durable approved-plan checkpoint-resume load (plan-stage-artifact-checkpoint): the
# persist-only re-entry LOADS the durable approved-plan artifact and resumes from the
# next unstarted stage (persist) instead of re-running the approved planning rounds.
# Exactly one of these is emitted at the load site carrying the program slug + artifact
# path — the symmetric partner of event_approved_plan_durable_write (no silent resume).
event_approved_plan_checkpoint_resume = "approved_plan_checkpoint_resume"


# Self-provision a missing battery checkout (self-provision-battery-checkout): a
# configured target-repo checkout that is absent at battery-authoring bootstrap is
# provisioned exactly ONCE (apply-once-then-escalate) before any escalation path. This
# typed event carries program_id, checkout path, repo, and the provision failure string
# (None on success) — never a silent halt-and-wait, never an unbounded retry.
event_battery_checkout_provisioned = "battery_checkout_provisioned"

# scenario-to-executable-tests (DARK, default-off BATTERY_EMIT_SCENARIO_TESTS): after
# battery_author red-verifies each authored scenario, one pytest-collectible test case is
# written per scenario into the target checkout's test tree; this typed event carries the
# scenario_file->rel_test_path mapping + count so the emission is never a silent seam.
event_battery_scenario_tests_emitted = "battery_scenario_tests_emitted"

# battery-binding-drops-phantom-project-name (DARK, BATTERY_BINDING_DROP_PHANTOM_NAME): the
# normalized [project].name was dropped from the battery author's binding list because no
# module or package of that name exists in the checkout. detail: {program_id, dropped_name,
# reason} with reason == "no_module_or_package_in_checkout".
event_battery_binding_name_dropped = "battery_binding_name_dropped"

# battery-scenario-red-command-evidence (DARK, BATTERY_AUTHOR_REPORT_COMMAND_EVIDENCE): the
# battery author prompt asked scenarios to report command exit code + captured output.
# detail: {program_id, use_case_count}.
event_battery_author_command_evidence_requested = "battery_author_command_evidence_requested"

# battery-author-declared-commands (DARK, BATTERY_DECLARED_COMMANDS_GATE): the battery
# author's typed declared_commands field. recorded fires once per use case after its gates
# pass, detail {program_id, scenario_file, use_case_id, declared_commands}; missing fires on
# a gate refusal, detail {program_id, scenario_file, use_case_id, missing_programs, reason};
# unavailable fires when a reused scenario file has no authored declaration, detail
# {program_id, scenario_file, use_case_id, reason} with reason == "reused_existing_scenario";
# normalized fires when the boundary normalizer changed the raw value, detail
# {program_id, scenario_file, use_case_id, declared_commands}.
event_battery_declared_commands_recorded = "battery_declared_commands_recorded"
event_battery_declared_command_missing = "battery_declared_command_missing"
event_battery_declared_commands_unavailable = "battery_declared_commands_unavailable"
event_battery_declared_commands_normalized = "battery_declared_commands_normalized"

# plan-check-recorded-battery-commands (DARK, PLAN_CHECK_RECORDED_COMMANDS): run_planning bound
# the recorded battery commands as typed binding planner input, detail {use_case_ids}; skipped
# fires per miss, detail {reason, use_case_ids} with reason in {brief_has_no_use_cases,
# brief_has_no_program, recorded_battery_ledger_absent, recorded_battery_ledger_unreadable: <Exc>,
# recorded_battery_row_malformed, no_recorded_commands_for_program,
# no_recorded_commands_for_use_case}.
event_plan_recorded_commands_bound = "plan_recorded_commands_bound"
event_plan_recorded_commands_skipped = "plan_recorded_commands_skipped"

# planner-standing-repo-constraints (DARK, PLANNER_REPO_CONSTRAINTS): run_planning appended the
# repo's standing constraints to the planner prompt, detail {repo, count}; skipped fires ONCE per
# planning run when the list could not be used, detail {reason, repo} with reason in
# {brief_has_no_repo, repo_constraints_file_unreadable: <Exc>, repo_constraints_file_not_object,
# repo_constraints_entry_malformed}. No list on record writes NO event (deliberate silence).
event_planner_repo_constraints_applied = "planner_repo_constraints_applied"
event_planner_repo_constraints_skipped = "planner_repo_constraints_skipped"

# planner-input-head-and-repo-config (always on, no setting): ONE per run_planning call. supplied =
# the planner prompt carries the target head commit and the repository's test/lint/CI settings,
# detail {head_commit, test_files, ci_files, truncated, unreadable} (lists of paths); skipped =
# neither could be read, detail {reason (no_checkout_path|head_unresolved), checkout, error}.
event_planner_repo_config_supplied = "planner_repo_config_supplied"
event_planner_repo_config_skipped = "planner_repo_config_skipped"

# Planning-stage checkpoint + resume (planning-stage-checkpoint-resume): each approved
# planning-pipeline stage (battery_author; the planning stage reuses the existing
# approved-plan durable artifact) is checkpointed keyed by (slug, stage), and a retry loads
# the highest completed checkpoint and SKIPS already-approved stages.
# event_planning_stage_checkpointed fires at each stage-checkpoint write;
# event_planning_stage_resumed fires at each resume/skip decision -- no silent re-run,
# no silent skip.
event_planning_stage_checkpointed = "planning_stage_checkpointed"
event_planning_stage_resumed = "planning_stage_resumed"
# planning-resume-brief-match: a PRESENT stage checkpoint that is NOT resumed (brief fingerprint
# changed, fingerprint absent on a legacy record, checkpoint unreadable, or approved-plan
# artifact absent) fires this with detail reason -- the stage then plans afresh, never silently.
event_planning_stage_resume_declined = "planning_stage_resume_declined"

# Resume program from last verified node (resume-program-from-verified-node): on the
# next tick after an interruption, the program driver skips every node already durably
# marked verified-complete (its program_nodes RunStatus.done row) and resumes at the
# remaining ready frontier. The resume decision emits one event carrying the skipped
# verified ids + launch candidates; each skipped-because-verified node emits its own
# event — the resume path is never silent (no-silent-seams).
event_program_resume_from_verified = "program_resume_from_verified"
event_program_node_skipped_verified = "program_node_skipped_verified"

# Program node resume (program-node-resume): a program tick that launches a
# mid-program node whose blockers are already durably 'done' is resuming from the
# last verified node, not re-running from the top. Emitted once per launched
# mid-program node carrying its verified blockers + the verified-node set (no
# silent seam — resume is always observable).
event_program_node_resumed = "program_node_resumed"

# Wiring-consumers derived from DAG edges (derive-wiring-consumers-from-dag-edges): in a
# PROGRAM run the scheduler feeds the wave wiring gate correct wiring-consumer
# declarations DERIVED from the run's own DAG — for each foundation plan, one
# inventory_tag per REAL downstream plan (another plan's depends_on edge) — so a
# foundation-first DAG clears the gate as excused instead of halting on unexcused
# orphans. Emitted once per plan that gains derived consumers (no silent derivation).
event_wiring_consumers_derived_from_dag = "wiring_consumers_derived_from_dag"

# Foundation symbol excused by a downstream PROGRAM node (wave-wiring-excuse-
# downstream-program-nodes): in a program run the wave wiring gate spares a foundation
# orphan whose declared consumer (inventory_tag) is a typed downstream PROGRAM node
# carried on the RunBrief (RunBrief.program_downstream) rather than a later wave of
# this run. Emitted once per spared orphan carrying the excused symbol + the excusing
# downstream node id(s) — the program-level excuse is never silent.
event_wiring_excused_by_downstream_program_node = "wiring_excused_by_downstream_program_node"

# Wiring-consumers derived from a run's downstream PROGRAM nodes (derive-declarations-
# from-program-downstream): when a run brief carries typed downstream PROGRAM nodes
# (RunBrief.program_downstream) the scheduler emits one wiring-consumer declaration per
# (new production module x downstream node) so a SINGLE-PLAN foundation node with no
# intra-run plan dependency is still excused by the wave wiring gate. Emitted once per
# plan that gains derived consumers -- never a silent derivation.
event_wiring_consumers_derived_from_program_downstream = (
    "wiring_consumers_derived_from_program_downstream")


# Run need repo-id prefix (prefix-run-need-with-repo-id): every brief-composed run need
# opens with a redundant, human-readable statement of the target repo's registered id so
# any model hop knows the repo, though the run still binds SOLELY through the typed repo
# url. The ecosystem twin of the predecessor's write-seam repo-name rule. Emitted once per
# APPLIED prefix (never on the idempotent skip) carrying the repo id it prefixed — the
# prefix is never a silent seam.
event_run_need_repo_id_prefixed = "run_need_repo_id_prefixed"

# Brief-shape normalization (brief-shape-normalizer): the deterministic shape layer
# normalizes a program brief at LOAD time, BEFORE any model spends tokens. Exactly one of
# these is emitted per APPLIED normalization (never on the idempotent no-op) carrying the
# field path + before + after values — the auto-correction is never a silent seam.
event_brief_shape_normalized = "brief_shape_normalized"

# brief-library-answer-normalize: brief LOAD refused a brief whose shape cannot be
# deterministically normalized (loom.plan.brief_shape.BriefShapeRefusal). detail:
# {reason (BriefShapeRefusalReason value), field, detail}. The brief never reaches planning.
event_brief_shape_refused = "brief_shape_refused"

# Substrate-limit re-pause of a misrecorded run (reconciler-substrate-repause-
# misclassified-runs): a run stored failed/work whose recorded failure text carries a
# pinned _SUBSTRATE_LIMIT_MARKERS marker was a weekly/session limit HELD as a work
# failure — terminally stuck with no resume path. The reconciler reclassifies it to
# resource_paused carrying the parsed reset time; exactly one of these is emitted per
# reclassification carrying the run identity + reason + parsed resume_after (never a
# silent restamp).
event_run_repaused_substrate_limit = "run_repaused_substrate_limit"

# reconciler-substrate-repause knob OFF: the reconciler loop names the skipped pass
# once per loop (never a silent config-resolved skip). Detail carries the knob name.
event_reconciler_substrate_repause_skipped = "reconciler_substrate_repause_skipped"


# unclassified-substrate-limit-pause: an agent failure whose text matches the
# limit/quota/usage shape but NO pinned substrate marker is a novel/unpinned limit —
# HELD as resource_paused at failure time (never blamed on the work). Exactly one is
# emitted per hold, detail carrying the FailureRecord (unclassified_shape + the
# captured error_tail sample as its reason).
event_run_paused_unclassified_substrate = "run_paused_unclassified_substrate"


# Checkout fast-forward sync outcomes (checkout-ff-sync-guard): exactly one of these
# is emitted per sync_checkout_ff call — never a silent no-op.
event_checkout_sync_ff = "checkout_sync_ff"
event_checkout_sync_noop = "checkout_sync_noop"
event_checkout_sync_refused_dirty = "checkout_sync_refused_dirty"
event_checkout_sync_refused_diverged = "checkout_sync_refused_diverged"

# planning-ff-lock-resync (DARK, PLANNING_CHECKOUT_LOCK_RESYNC): a planning fast-forward crossed a
# uv.lock change and the checkout's locked env was re-synced (uv sync --frozen). Emitted AFTER
# checkout_sync_ff. detail: {old_sha, new_sha, lockfile}.
event_checkout_lock_resynced = "checkout_lock_resynced"
# ... the re-sync FAILED: ENVIRONMENT class, planning refused. detail: {old_sha, new_sha, lockfile,
# failure_class=environment, reason (env_provision REASON_*), + evidence (exit_code|output_tail|error_tail|timeout_sec)}.
event_checkout_lock_resync_failed = "checkout_lock_resync_failed"

# Gate2 BOUNDARY-refusal census diagnostic (census-create-entries-in-allowed-files):
# when the Layer-2 gate2 boundary check REFUSES ship (EXIT_BOUNDARY) the ship stage
# emits this typed event enumerating every file_census entry NOT contributed to
# allowed_files and the reason it was dropped — no silent drop (No-silent-seams).
# wire-ff-guard-into-planning: the planning stage runs the fast-forward-or-refuse
# checkout guard FIRST. A target path that is not a git repository STOPS planning with
# this typed event (distinct from the guard's own checkout_sync_refused_* outcomes); a
# successful sync records the resolved HEAD as the planned-against commit.
event_planning_checkout_not_a_repo = "planning_checkout_not_a_repo"
event_planning_planned_against_commit = "planning_planned_against_commit"

event_gate2_boundary_census_dropped = "gate2_boundary_census_dropped"


# Scheduler empty-universe stall (scheduler-full-issue-universe): the admission
# scheduler builds its issue universe from every persisted issue (issue_advances rows)
# UNION the DAG edges; when that universe is empty it emits this typed event carrying
# the program id instead of returning a bare empty decision (No-silent-seams).
event_scheduler_empty_universe = "scheduler_empty_universe"

# Durable program halt (program-durable-halt, PROGRAM_DURABLE_HALT): a program halt is
# a STORED fact (program_halts row). It is DERIVED from the durable node/run state on
# every pass (so a failure from an earlier process halts too) and recorded once:
# program_halt_recorded fires when the row is written, with a reason from the pinned
# halt vocabulary {high_severity_failure, failed_node_with_dependents, failed_node}
# plus the halting issue (a fourth reason, acknowledged_at_resume, is written by
# `resume` onto a PRE-ACKNOWLEDGED row — never a halt, so never this event). program_halted_skip fires when
# execute_program / program_tick_drive / the idle-advance driver consults the row and
# admits nothing — ONCE PER HALT EPOCH, not per consult (a halt stands until an
# operator acts while the loop consults it every beat); every consult still returns the
# typed halted result its caller surfaces. `python -m loom.plan resume` clears it.
event_program_halt_recorded = "program_halt_recorded"
event_program_halted_skip = "program_halted_skip"
# ... and program_halt_cleared fires once per `python -m loom.plan resume` that
# acknowledged halted rows (the un-halt is a state transition on the run path —
# never a stdout-only seam), carrying the acknowledged issues + reasons.
event_program_halt_cleared = "program_halt_cleared"
# program_halt_deferred: a HIGH launch failure whose run of record carries a
# reconciler-owned failure class (transient / environment / resource) is NOT halted
# on — the orchestrator's bounded requeue / pause + resume owns it (DESIGN §15).
# program_halt_released: the reconciler reclassified the halting run's failure as a
# substrate-limit pause (it was never a work failure) and released the halt row.
event_program_halt_deferred = "program_halt_deferred"
event_program_halt_released = "program_halt_released"
# program_halt_release_declined: the repaused run is NOT the run the standing halt
# latched on, so the halt keeps standing. A resolution divergence on a run path is
# never silent — the operator who expected the un-halt is told which run owns it.
event_program_halt_release_declined = "program_halt_release_declined"

# Held-program paused-run notice (reconciler-held-program-paused-run-notice), REPORT-ONLY:
# held_program_paused_run fires ONCE per (paused run, ProgramHold epoch keyed by held_at)
# naming the hold's reason; _cleared fires when a stamped run's program is no longer held
# (stale notice removed); _check_skipped fires when the hold record cannot be read (a
# miss is never silent). None of the three changes any run's status.
event_held_program_paused_run = "held_program_paused_run"
event_held_program_paused_run_cleared = "held_program_paused_run_cleared"
event_held_program_check_skipped = "held_program_check_skipped"

# Reconciler write-back of a finished run's Done (loom.plan.done_writeback): _written_back
# fires once per run whose Done the reconciler wrote to the board because no driver had;
# _failed fires once per run and error type while the write is retried each tick.
event_program_node_done_written_back = "program_node_done_written_back"
event_program_node_done_writeback_failed = "program_node_done_writeback_failed"

# Single owner per deliverable (program-single-owner, PROGRAM_SINGLE_OWNER):
# persist_plan refused a second approved program whose deliverables or slug collide
# with an ACTIVE program on the same repo — emitted before any Plane write, carrying
# the owning program ids and the overlapping deliverables.
event_program_single_owner_refused = "program_single_owner_refused"

# Halted-name pre-plan refusal (halted-program-name-preplan-refusal,
# HALTED_PROGRAM_NAME_PREPLAN_REFUSAL, dark): `run` / `persist` refused a brief whose
# program slug + repo match a durably halted program, before any planner call or board
# write; detail carries command, repo, slug, halted_programs [{program_id, halt_issue,
# reason, halted_at}] and ways_forward (resume command per program + a new program name).
# _check_failed: the halt lookup itself raised (unreadable store) — the command REFUSES
# (fail closed: save needs the same store) and names the reason; never a silent pass.
event_halted_program_name_refused = "halted_program_name_refused"
event_halted_program_name_check_failed = "halted_program_name_check_failed"

# Dead-blocked program (program-durable-halt follow-through): every remaining
# unfinished issue is transitively blocked by a FAILED node — the scheduler never
# re-admits a failed node (its Plane issue is Cancelled) and nothing requeues a
# work-class failure — so the program can never progress. Emitted ONCE per program
# (gated on the ledger) by the idle-advance driver, naming the dead issues and their
# failed blockers, instead of an `advanced launched=[]` tick forever. The remedy
# is the operator's: re-plan (the program no longer owns its deliverables), or
# repair the blocker's Plane state and re-open it.
event_program_dead_blocked = "program_dead_blocked"

# Dead-failed program hold (program-hold-dead-failed, PROGRAM_HOLD_DEAD_FAILED, dark): every
# program node is terminal, >=1 is failed, and NO failed node is one the reconciler's bounded
# requeue still owns (executor._reconciler_owns). The idle-advance driver holds the program
# through the SAME edges.set_hold writer dead-blocked uses (reason prefix `dead_failed`) and
# emits this ONCE per hold write — the single operator notice; held programs are skipped
# before any board read until an operator `resume`.
event_program_dead_failed_held = "program_dead_failed_held"

# In-flight program with no live run: every unfinished node reads in flight, and no run row of
# any of them is anything but cancelled (or there is none). The idle-advance driver holds the
# program (edges.set_hold, reason prefix `no_live_run`) and emits this ONCE per hold write;
# held programs are skipped until the owner's `resume` or `release`. detail: {program_id,
# reason="no_live_run", nodes: {issue_id: {status, cancelled_run_ids}}, notice}.
event_program_no_live_run_held = "program_no_live_run_held"

# program_source_brief_unparseable: a stored ProgramSource.brief_json that does not
# validate as a ProgramBrief (a rolled-back field, a newer-loom write — the brief
# schema is extra="forbid"). The reader falls back to an EMPTY brief (the program
# contributes no deliverables) and says so; a stored shape defect is never a
# traceback on an operator command (shape-defect doctrine).
event_program_source_brief_unparseable = "program_source_brief_unparseable"

# Per-project merge tier (merge-policy-tier-per-project, MERGE_GATE_DETERMINISTIC):
# ONE event per ship-time merge-policy consult naming the resolution source
# (config_answers | loom_config | default) + the resolved risk_tier + TierConfig.
# Fires ONLY under MERGE_GATE_DETERMINISTIC and MERGE_POLICY=enforce (No-silent-seams).
event_merge_policy_tier_resolved = "merge_policy_tier_resolved"

# deterministic-merge-policy-hold-resume: (a) SHIP_APPROVAL=auto standing approval —
# _consult_merge_policy self-approves an operator_gate-tier plan at consult time (no
# external mirror write). (b) a merge-policy ship hold (pending_gate kind below) resumes
# ONLY on the recorded approval flag, never inferred from the live Plane mirror (the
# 2026-09-07 early-ship/stuck race). The webhook records the approval + emits the event;
# the reconciler keys resume on the recorded flag alone.
MERGE_POLICY_HOLD_KIND = "merge_policy_hold"
event_merge_policy_auto_approved = "merge_policy_auto_approved"
event_merge_policy_approval_recorded = "merge_policy_approval_recorded"
# The merge policy's operator hold took the owner's ship-gate approval of the exact commit about to be
# pushed as its yes. detail: {commit, tier}; run and plan are the ledger row's own fields.
event_merge_policy_ship_approval_accepted = "merge_policy_ship_approval_accepted"
# shared-approval-step: loom.server.approval.approve_wait is the ONE record-approval-and-resume
# step (Plane webhook + the run page's approve route). A second approval of the same wait
# (incl. Plane echoing loom's own Approved write) never resumes twice: it emits
# run_approval_already_applied. detail: {issue_id, reason: "run_in_flight"|"claim_lost", run_status}.
event_run_approval_already_applied = "run_approval_already_applied"
# Typed refusal of an approval. detail: {reason, issue_id?, user_id?, current_state?}.
event_run_approval_refused = "run_approval_refused"
# Page approval: Approved recorded on the configured board. detail: {issue_ids}.
event_run_approval_board_recorded = "run_approval_board_recorded"

# per-project-approval-policy (No-silent-seams): the ship-approval decision point resolved a
# per-project policy on the typed RunBrief (state['brief'].approval_policy) that WON over the
# global config().ship_approval. detail={source:'project', policy:<value>}. Fires ONLY on the
# per-project hit; the unset path reads the global setting with no event (byte-identical).
event_ship_approval_policy_resolved = "ship_approval_policy_resolved"


# plane-webhook-registration-health-probe: the read-only webhook health probe found the
# registration serving loom's /webhooks/plane route inactive, mis-pointed vs
# PLANE_WEBHOOK_URL, in a reported failed delivery state, or absent. detail.reason carries
# the verdict token (inactive | url-mismatch | delivery-failing | no-registration). Fires
# only under PLANE_WEBHOOK_HEALTH_PROBE; a healthy registration is silent.
event_webhook_health_probe_failed = "webhook_health_probe_failed"


# Grounding preflight refusal (wire-grounding-preflight-refusal, GROUNDING_PREFLIGHT_
# REFUSE): the deterministic grounding pre-check runs after brief-shape validation and
# before the planner. Knob ON + a non-empty check_grounding() list -> planning is
# REFUSED (exit 1) and this event carries the findings + reason (each finding's exact
# claim + repo evidence). Knob OFF + non-empty list -> the SHADOW event fires instead
# and planning proceeds, so the dark period measures the false-positive rate (no silent
# seam either way).
event_grounding_preflight_refused = "grounding_preflight_refused"
event_grounding_preflight_findings_shadowed = "grounding_preflight_findings_shadowed"


# require-brief-target-checkout (DARK, default-off knob require_brief_checkout): an
# authored brief reaching `python -m loom.plan run` omitted a present target-repo
# checkout (config_answers['checkout']) and was REFUSED before any model stage, rather
# than silently planning from prose alone -- this event carries the refusal reason + the
# absent/unusable checkout value (no silent seam).
event_brief_missing_target_checkout = "brief_missing_target_checkout"

# program-plan-plane-reachability-preflight (DARK, PLAN_PLANE_REACHABILITY_PREFLIGHT): a saving
# program-planning run found Plane unreachable BEFORE any model call and stopped. detail:
# {reason, failure_class, classifying_rule, error, plane_base_url}.
event_planning_plane_unreachable_refused = "planning_plane_unreachable_refused"
# ... switch on, no probe ran. detail: {reason} with reason one of skipped_dry_run |
# skipped_no_workspace (preflight PLANE_REACH_SKIPPED_*).
event_planning_plane_preflight_skipped = "planning_plane_preflight_skipped"

# board-save-failure-typed-refusal: `python -m loom.plan run` / `persist` saved the
# approved plan locally but the board refused the save (PlaneAPIError reply) or could not
# be reached (httpx.TransportError). The command exits 1 and the artifact is kept for
# `persist --plan`. detail: {command, refusal_class (refused|unreachable), failure_class,
# classifying_rule, error, http_status, artifact}.
event_board_save_refused = "board_save_refused"


# planner-target-checkout-view (DARK, default-off knob planning_checkout_view): the
# planning stage was engaged with the checkout-view seam but no target-repo checkout
# path was provided -- emitted through run_planning's ledger= seam, never a bare return
# (no-silent-seams).
event_planning_checkout_view_skipped = "planning_checkout_view_skipped"


# Stale-queued orphan claim (reconcile-orphaned-queued-runs): the reconciler's B42
# stale-queued pass claimed a QUEUED run whose creator died at the parallel cap and
# fresh-submitted it WITHOUT a restart. Exactly one of these is emitted per claimed
# orphan (only after the WHERE status==queued CAS wins) carrying the run identity +
# reason — the orphan reclaim is never a silent claim release (No-silent-seams).
event_stale_queued_run_claimed = "stale_queued_run_claimed"

# B59 post-deploy integration-probe run (b59-run-declared-integration-probes-post-deploy):
# after a VERIFIED self-deploy, the declared probes tied to the change are run and their
# pass/fail recorded. A pass IS the done-evidence for that feature. Emitted through the
# EventLedger seam self_deploy_check already owns; dark (LOOM_INTEGRATION_PROBES) — off-knob
# runs emit nothing (inert), matching event_planning_deterministic_final_repair.
event_integration_probes_selected = "integration_probes_selected"
event_integration_probe_passed = "integration_probe_passed"
event_integration_probe_failed = "integration_probe_failed"
event_integration_probe_skipped = "integration_probe_skipped"


# B33 deploy verify/rollback (loom.deploy_verify): a self-deploy is recorded PENDING
# with {deployed_sha, predecessor_sha, verify_by} and resolved by an OUT-OF-PROCESS
# tick — healthy -> verified; deadline elapsed still-unhealthy -> predecessor restored
# (rolled-back, non-verifying sha added to the bad-sha ledger). One typed event per
# transition; the resolve path never returns bare/None (no-silent-seams).
event_deploy_verify_pending_recorded = "deploy_verify_pending_recorded"
event_deploy_verify_verified = "deploy_verify_verified"
event_deploy_verify_health_miss = "deploy_verify_health_miss"
event_deploy_verify_rolled_back = "deploy_verify_rolled_back"
event_deploy_verify_rollback_failed = "deploy_verify_rollback_failed"
event_deploy_verify_no_pending = "deploy_verify_no_pending"
# wire-deploy-verify-rollback-dark (DARK, DEPLOY_VERIFY_ROLLBACK): wiring around loom.deploy_verify.
# A verified self-deploy that could not record a pending entry. run_id loom-self-deploy.
# detail: {reason (predecessor_unresolved | predecessor_equals_target), deployed_sha, predecessor_sha}.
event_deploy_verify_record_skipped = "deploy_verify_record_skipped"
# The watchdog deploy-verify pass did not resolve. run_id loom-deploy-verify.
# detail: {reason (disabled | resolve_error), error?}.
event_deploy_verify_pass_skipped = "deploy_verify_pass_skipped"
# The pass removed a resolved record. run_id loom-deploy-verify.
# detail: {verdict (verified | rolled-back | already-resolved), deployed_sha?}.
event_deploy_verify_pending_cleared = "deploy_verify_pending_cleared"

# named-deliverable-diff-guard (NAMED_DELIVERABLE_GUARD, default-on): at the ship
# seam, one typed event per WRITE-mode file_census deliverable the plan declared that
# is ABSENT from this plan's diff -- a silently dropped deliverable that gate2 and the
# wiring gate both pass. detail={deliverable, changed_files}. Fires only under the knob;
# an empty-absent ship is byte-identical to today (No-silent-seams).
event_ship_deliverable_absent = "ship_deliverable_absent"

# ship-red-check-job-log-tail (SHIP_RED_CHECK_LOG_TAIL): a red-check work failure whose
# job-log tail could not be carried (read failed / refused / empty / no job id / not
# read). detail={reason, job_id}. Fires only under the knob; the plan still fails with
# today's exact message (No-silent-seams).
event_ship_log_tail_unavailable = "ship_log_tail_unavailable"

# ship-red-same-branch-repair: one typed event per repair round
# (detail={round, sha, error, job_id}), per same-branch push (detail={round, sha}) and per
# exhaustion/refusal (detail={reason, rounds, sha, error, job_id, output}; reason is
# rounds_spent | repair_no_change | prepush_gate_red).
event_ship_red_repair_round = "ship_red_repair_round"
event_ship_red_repair_pushed = "ship_red_repair_pushed"
event_ship_red_repair_exhausted = "ship_red_repair_exhausted"

# ship-retry-first-failure-event: the ship stage's environment-class first attempt failed
# and the one bounded retry (§6.1) is about to run. Diagnostic only — NOT a failure record,
# so a recovered ship stays a clean success. ONE per retried ship, emitted before the retry.
# detail: {stage=ship, error (failures.error_tail-bounded), error_truncated, failure_class}.
event_ship_first_attempt_failed = "ship_first_attempt_failed"

# ship-retry-reuses-opened-pr (DARK, SHIP_RETRY_REUSE_PR): the same-step environment retry
# REUSED the PR number the first attempt's open_pr returned (no second create call).
# detail: {repo, pr_number, reason=same_step_retry_after_environment_failure}.
event_ship_retry_reused_pr = "ship_retry_reused_pr"
# ... switch on but the first attempt recorded no PR (failed before/inside open_pr): the retry
# opens one as today. detail: {repo, reason=no_pr_recorded_by_first_attempt}.
event_ship_retry_reuse_unavailable = "ship_retry_reuse_unavailable"

# ship-adopt-open-pr-on-resume (DARK, SHIP_ADOPT_OPEN_PR): the ship step found the run branch's
# already-OPEN pull request (head+base verified) and adopted it instead of creating a second.
# detail: {repo, pr_number, pr_url, branch, base}.
event_ship_open_pr_adopted = "ship_open_pr_adopted"

# ship-wait-for-checks-to-register (DARK, SHIP_ZERO_CHECKS_GRACE): wait_ci_green saw ZERO check
# runs, opened the bounded grace window, and a check run then registered (handled by the
# existing pending/green/red logic). detail: {sha, empty_polls, reason=check_runs_registered}.
event_ship_zero_checks_grace_checks_appeared = "ship_zero_checks_grace_checks_appeared"
# ... the grace window ran out with zero check runs: the commit ships as having no CI.
# detail: {sha, empty_polls, grace_sec, reason=no_check_runs_registered}.
event_ship_zero_checks_grace_expired = "ship_zero_checks_grace_expired"

# bound-workspace-cleanup-attempts (GC_CLEANUP_MAX_ATTEMPTS): a worktree that cannot
# be removed was retried on EVERY GC pass forever (~16k identical stack traces in
# loom-server.err, run 2d173d06). The per-subject cleanup now bounds attempts; once the
# cap is reached a SINGLE typed give-up fires carrying run_id + failure reason + attempt
# count, then that subject is skipped on every later pass (no re-emit, no bare return
# — silence-is-never-success).
event_gc_worktree_cleanup_gave_up = "gc_worktree_cleanup_gave_up"

# signature-aware-requeue-decline: reconciler pass (g) declined a bounded auto-requeue
# because this run's latest failure signature matches its previous failure signature —
# one typed event carrying the matched signature (no silent return). Fires only under
# the REQUEUE_SIGNATURE_DECLINE knob.
event_requeue_declined_repeat_signature = "requeue_declined_repeat_signature"

# program-persist-identifier-collision-retry: Plane refused the program project's
# derived name/identifier as taken (captured 409), and persist_plan retried with a
# deterministic suffixed identity. Emitted exactly once per persist that NEEDED a retry,
# carrying the attempt count and the chosen name + identifier. A collision-free persist
# emits nothing.
event_program_project_identity_disambiguated = "program_project_identity_disambiguated"

# plane-program-identifier-unique (PROGRAM_IDENTIFIER_UNIQUE, dark): persist_plan chose a
# slug-digest identifier for a NEW program's project (chosen), hit the captured 409 on a
# candidate and moved to the next attempt (conflict), or every bounded attempt was refused
# (exhausted, then the PlaneAPIError is re-raised with a note). Each carries `reason`.
event_program_project_identifier_unique_chosen = "program_project_identifier_unique_chosen"
event_program_project_identifier_unique_conflict = "program_project_identifier_unique_conflict"
event_program_project_identifier_unique_exhausted = (
    "program_project_identifier_unique_exhausted")

# program-persist-adopt-own-project: a repeat persist found loom's OWN durable record
# (ProgramSource row: same repo_key + stored brief `program` slug) of an already-persisted
# program, verified the project present in Plane with persisted work items, and adopted
# it: no project, work item or edge created. Emitted exactly once per adopting persist.
event_program_project_adopted = "program_project_adopted"
# A matching durable record was passed over (reason: project_absent_in_plane |
# no_persisted_items); persist falls back to today's create/disambiguate path.
event_program_project_adoption_skipped = "program_project_adoption_skipped"

# B67 rerun-watchdog-refuse-unconfigured: the production watchdog entry found
# PROBE_PROGRAM_ID and/or PROBE_BRIEF_PATH unset or blank and refused before any
# engine, brief read or refire. detail: {missing: [env names], reason}.
event_rerun_watchdog_refused_unconfigured = "rerun_watchdog_refused_unconfigured"

# relaunch-prior-failure-into-planning (DARK, RELAUNCH_PRIOR_FAILURE): a program node's
# launch attached the previous run's WORK failure record to the new need. detail:
# {program_id, issue_id, prior_run_id, failure_class, error_tail_chars}.
event_relaunch_prior_failure_attached = "relaunch_prior_failure_attached"
# ... or could not attach it (planning proceeds). detail: {program_id, issue_id,
# prior_run_id, reason} with reason one of no_prior_run | prior_run_no_failure_class |
# prior_run_not_work_failure | error_tail_absent (execute_bindings PRIOR_FAILURE_*).
event_relaunch_prior_failure_unavailable = "relaunch_prior_failure_unavailable"

# boolean-setting-unrecognized-report: emitted ONCE at server startup (app_from_config)
# with every true-or-false setting whose value its own reader treats as neither on nor
# off. Informs only, never refuses. Always emitted — an empty report is outcome=clean.
# detail: {outcome: clean|unrecognized, count, entries: [{setting, value, reads_as}]}.
event_bool_settings_unrecognized_report = "bool_settings_unrecognized_report"

# boot-switch-report (BOOT_SWITCH_REPORT, default-off): emitted at most ONCE per server
# start (app_from_config) when the on/off state of any true-or-false setting differs from
# <state dir>/bool_switch_states.json. detail: {"changed": [sorted setting names]} — names
# only, no values, no counts. STALE-RECORD SEMANTICS: the record is only rewritten by a
# start with the switch ON, so the comparison is against the previous ON-start; flips made
# while the switch was off are all named by the next on-start's event.
event_bool_switch_states_changed = "bool_switch_states_changed"
# ... emitted INSTEAD of the above (never both) when the previous record cannot be used.
# detail: {"reason": "unreadable"|"malformed"}. unreadable = the file exists but open,
# decode or JSON parse failed (OSError, UnicodeDecodeError, invalid or empty JSON);
# malformed = valid JSON of the wrong shape (a non-object, or any value that is not a real
# bool — ints, strings and null are not bools). A missing file is the first start, not this.
event_bool_switch_record_replaced = "bool_switch_record_replaced"
# ... the record write (mkdir, .tmp write or os.replace) raised OSError and was given up. Emitted
# AT MOST ONCE per start (single give-up point in _record_boot_switch_states), independent of the
# two events above; the start continues. detail: {"reason": "<OSError subclass name>: <str(exc)>",
# "path": <record path>}. Knob off = never emitted.
event_bool_switch_record_write_failed = "bool_switch_record_write_failed"

# board-backend-setting-resolver: emitted ONCE per resolution of BOARD_BACKEND
# (loom.board_backend.resolve_board_backend), before any Plane client is built.
# detail: {value: "plane"|"local", source: "default"|"operator"}.
event_board_backend_resolved = "board_backend_resolved"
# ... BOARD_BACKEND named a value outside the accepted set; start-up refuses, never
# falls back to plane. detail: {value, accepted: ["local", "plane"], reason="unknown_board_backend",
# failure_class="environment"}.
event_board_backend_refused = "board_backend_refused"
# local-board-backend-wired: a Plane preflight on the run path was SKIPPED because
# BOARD_BACKEND resolved to local (no Plane to check). Emitted by create_run once the run
# row exists. detail: {preflight: "run_credentials_plane_token",
# reason: "local_board_backend", board_backend: "local"}.
event_plane_preflight_skipped = "plane_preflight_skipped"

# local-board-run-missing-project-hold: under BOARD_BACKEND=local, an unfinished run whose
# checkpoint plane_refs name a project the local board does not hold is HELD (status
# resource_paused, pending_gate.kind == LOCAL_BOARD_PROJECT_MISSING_HOLD_KIND) and never
# resumed by any resume path. Emitted ONCE when the hold lands. detail: {reason=
# "checkpoint_project_absent_from_local_board", board_backend="local", missing_project_ids,
# prior_status, resume_path, failure_class="environment"}.
event_run_held_local_board_project_missing = "run_held_local_board_project_missing"
LOCAL_BOARD_PROJECT_MISSING_HOLD_KIND = "local_board_project_missing"

# local-board-program-missing-nodes-hold (DARK, LOCAL_BOARD_PROGRAM_NODES_HOLD): under
# BOARD_BACKEND=local, a program whose persisted issue ids (issue_advances) are not all on the
# local board is HELD at tick/execute admission (durable ProgramHold, reason ==
# loom.plan.local_board_program_hold.HOLD_REASON). Emitted ONCE when the hold lands. detail:
# {program_id, reason, board_backend="local", missing_issue_ids, admission_path, failure_class="environment"}.
event_program_held_local_board_nodes_missing = "program_held_local_board_nodes_missing"
# ... resume/release of that hold REFUSED while nodes are still missing; the hold row is left
# unchanged. detail: {program_id, reason, op: "resume"|"release", missing_issue_ids,
# failure_class="environment"}.
event_program_resume_refused_local_board_nodes_missing = (
    "program_resume_refused_local_board_nodes_missing")

# reconciler-quiet-running-run-event (DARK, RECONCILER_QUIET_RUN_EVENT): a run still
# `running` whose latest own recorded activity (its events.jsonl rows + quota_ledger
# rows; baseline its start) is older than RECONCILER_QUIET_RUN_SEC. ONE per quiet
# episode, report-only — status never changes. Distinct from program_stalled.
# detail: {reason, run_id, quiet_sec, last_activity_ts, quiet_limit_sec, run_status}.
event_run_quiet_running = "run_quiet_running"

# resume_shape_uninterpretable (B48 loud-skip; widened by paused-env-run-with-refs-report,
# DARK RECONCILER_PAUSED_REFS_REPORT): a resource_paused run with NO resume_after that the
# reconciler can never auto-resume, named ONCE (pending_gate.resume_shape_uninterpretable_flagged).
# detail: {reason, pending_gate_keys, pause_state_keys}; the referenced-run case adds
# {issue_refs: [{project_id, issue_id}], resume_options: [str, ...]}.
event_resume_shape_uninterpretable = "resume_shape_uninterpretable"

# refuse-unchanged-relaunch-after-two-fails (DARK, REFUSE_UNCHANGED_RELAUNCH): a program
# node's launch was REFUSED before create_run because its last two runs both failed
# work-class with an EQUAL FailureSignature and an unchanged operator-authored need.
# detail: {program_id, issue_id, prior_run_ids: [older, latest], signature, reason}.
event_relaunch_refused_unchanged = "relaunch_refused_unchanged"

# workspace-locked-env-provision (always on): a run workspace for a
# Python target repo declaring pyproject.toml + uv.lock got its locked env installed at
# <ws>/.venv (excluded from diff by construction). detail: {env_path, installer, exclude_line}.
event_workspace_env_provisioned = "workspace_env_provisioned"
# ... the repo declares no locked env. detail: {reason=no_locked_env, missing, workspace}.
event_workspace_env_provision_skipped = "workspace_env_provision_skipped"
# ... ENVIRONMENT-class install/exclude failure; the run continues with today's fail-soft
# check skips. detail: {reason, failure_class=environment, workspace, + evidence}; reason one of
# exclude_unwritable | installer_absent | install_timeout | install_nonzero_exit |
# env_absent_after_install (loom.workspace.env_provision REASON_*).
event_workspace_env_provision_failed = "workspace_env_provision_failed"

# battery-checkout-locked-env-provision (always on): the completion-battery
# checkout got the build workspace's locked env (env_provision rule) before any scenario ran.
# detail: {program_id, checkout, env_path, installer}.
event_battery_env_provisioned = "battery_env_provisioned"
# ... checkout declares no locked env. detail: {program_id, reason=no_locked_env, missing, checkout}.
event_battery_env_provision_skipped = "battery_env_provision_skipped"
# ... ENVIRONMENT-class install/exclude failure; zero scenarios run, attempt recorded run_failed
# stage=provision failure_class=environment. detail: {program_id, reason, failure_class, checkout,
# + evidence (output_tail | error_tail | timeout_sec | exit_code | env_path)}.
event_battery_env_provision_failed = "battery_env_provision_failed"
# battery-installer-withheld-env (DARK, BATTERY_DECLARED_COMMAND_WITHHELD_ENV): the completion-
# battery checkout's locked-env installer ran with transports.build_withheld_env(), not the server
# env. detail: {program_id, checkout, kept}.
event_battery_env_install_env_withheld = "battery_env_install_env_withheld"

# battery-declared-command-runner (DARK, BATTERY_DECLARED_COMMAND_RUNNER): ran detail {program,
# checkout, kind, argv, exit_code}; unresolved detail {program, checkout, searched, reason in
# not_found|no_checkout_interpreter}; failed detail {program, checkout, argv, reason in
# timeout|os_error}; runner_disabled detail {program, checkout, reason=switch_off}.
event_battery_declared_command_ran = "battery_declared_command_ran"
event_battery_declared_command_unresolved = "battery_declared_command_unresolved"
event_battery_declared_command_failed = "battery_declared_command_failed"
event_battery_declared_command_runner_disabled = "battery_declared_command_runner_disabled"
# battery-command-event-program-context: every runner detail above now names the command in
# `command` (was `program`) plus program_id/program_slug when the checkout carries a
# BatteryCommandContext; no_program_context fires once per call without one, detail
# {command, checkout, reason=no_program_context}, and the command still runs.
event_battery_declared_command_no_program_context = (
    "battery_declared_command_no_program_context")

# ship-prepush-battery-command-check (DARK, SHIP_PREPUSH_BATTERY_COMMANDS): ran detail {use_case_id,
# command, argv, exit_code, output, round}; timed_out {use_case_id, command, argv, timeout_sec,
# output, round}; unresolved {use_case_id, command, searched, reason, round}; skipped
# {use_case_id (None for whole-node), reason in not_a_program_run|node_advances_no_use_case|
# advanced_by_other_pending_node|no_recorded_commands_for_use_case, pending_nodes?,
# read_skip_reason?}; tree_dirty {paths, round} (command writes not restorable -> gate red).
event_ship_prepush_battery_command_ran = "ship_prepush_battery_command_ran"
event_ship_prepush_battery_command_timed_out = "ship_prepush_battery_command_timed_out"
event_ship_prepush_battery_command_unresolved = "ship_prepush_battery_command_unresolved"
event_ship_prepush_battery_skipped = "ship_prepush_battery_skipped"
event_ship_prepush_battery_tree_dirty = "ship_prepush_battery_tree_dirty"

# build-gate-pinned-selector-collect (DARK, BUILD_GATE_SELECTOR_COLLECT): the build gate ran each
# recorded pytest battery command scoped to this node collect-only before review. passed/empty
# detail {use_case_id, command, round, argv, exit_code, output}; skipped {use_case_id, command,
# round, reason in not_pytest|unresolved|timeout|collect_exit_nonzero, + resolve_reason/searched |
# argv/timeout_sec | argv/exit_code/output} or {source_kind, + the scope_commands skip detail};
# repair_iteration {iteration}; exhausted {iterations, output}; tree_dirty {paths, round}.
event_build_selector_collect_passed = "build_selector_collect_passed"
event_build_selector_collect_empty = "build_selector_collect_empty"
event_build_selector_collect_skipped = "build_selector_collect_skipped"
event_build_selector_collect_repair_iteration = "build_selector_collect_repair_iteration"
event_build_selector_collect_exhausted = "build_selector_collect_exhausted"
event_build_selector_collect_tree_dirty = "build_selector_collect_tree_dirty"

# check-commands-withheld-env (DARK, CHECK_COMMANDS_WITHHELD_ENV): a gate call ran its target-repo
# check commands with the withheld agent env (transports.build_withheld_env), not the server env.
# ONE event per gate call that has commands. detail: {gate (lint|prepush), kept (sorted env KEY
# names passed; never values)}.
event_check_command_env_withheld = "check_command_env_withheld"

# battery-declared-command-withheld-env (DARK, BATTERY_DECLARED_COMMAND_WITHHELD_ENV): a resolved
# battery declared command ran with the withheld agent env (transports.build_withheld_env), not
# the server env. ONE event per declared-command run, emitted before the run. detail: {command,
# checkout, [program_id, program_slug], kept (sorted env KEY names passed; never values)}.
event_battery_declared_command_env_withheld = "battery_declared_command_env_withheld"

# repair-output-fit (DARK, REPAIR_OUTPUT_FIT): a repair prompt's gate output exceeded
# REPAIR_OUTPUT_FIT_LIMIT and only the prompt copy was cut. ONE event per cut prompt.
# detail: {gate (lint|prepush), original_chars, kept_chars, limit}.
event_repair_output_fitted = "repair_output_fitted"

# prepush-exhaustion-output-bound (DARK, PREPUSH_EXHAUSTION_OUTPUT_FIT): one pre-push
# repair-exhaustion sink's copy of the gate output exceeded REPAIR_OUTPUT_FIT_LIMIT and was
# cut. ONE event per cut sink. detail: {sink (ledger|work_failure|board_comment),
# original_chars, kept_chars, limit}.
event_prepush_exhaustion_output_fitted = "prepush_exhaustion_output_fitted"

# cli-error-reply-text-classification (DARK, CLI_ERROR_REPLY_CLASSIFICATION): a non-zero-exit
# CLI reply classified from its own JSON error text. ONE per classified reply. detail:
# {returncode, reason (prompt_too_long|error_text), result (first 500 chars)}.
event_cli_error_reply_classified = "cli_error_reply_classified"
# ... the reply could not be classified that way, so today's path runs. ONE per failed attempt.
# detail: {returncode, reason (not_json|not_object|is_error_missing|is_error_false|
# result_missing|result_empty)}.
event_cli_error_reply_fallback = "cli_error_reply_fallback"

# frozen-files-guard (DARK, FROZEN_FILES_GUARD): a plan whose file scope (allowed_files +
# write-mode file_census) names a brief frozen file was refused before any implementer
# session. ONE event per path. detail: {path, reason=frozen_file_in_plan_scope}.
event_frozen_file_plan_refused = "frozen_file_plan_refused"
# ... a frozen path changed since the plan's base sha (modify/add/delete) was restored to its
# base content before push. ONE event per path per guard pass. detail: {path, stage, base_sha};
# stage one of wave_execute | wave_ship | ship_red_repair.
event_frozen_file_restored = "frozen_file_restored"

# program-advance-nonblocking-launch (DARK, PROGRAM_ADVANCE_NONBLOCKING): the idle-advance pass
# handed a program's drive to an off-loop worker instead of running it on the loop thread.
# detail: {program_id, worker}. ONE event per dispatch.
event_program_advance_dispatched = "program_advance_dispatched"
# ... the handed-off worker created a run (create_run returned) — names the launched run.
# detail: {program_id, issue_id, run_id, handoff="nonblocking"}.
event_program_advance_handed_off = "program_advance_handed_off"

# program-planning-usage-rows: one quota_ledger row was
# written for a program-planning or battery-authoring model call (keyed run_id == brief program).
# detail: {program, role, model, input_tokens, output_tokens}.
event_planning_usage_recorded = "planning_usage_recorded"
# ... the row was NOT written (no program name on the brief, or the DB write raised); the planning
# call still proceeds. detail: {program, role, model, reason}.
event_planning_usage_record_failed = "planning_usage_record_failed"

# program-work-failure-evidence-relaunch (DARK, PROGRAM_WORK_FAILURE_RELAUNCH): a program
# issue's FIRST work-class failure was relaunched once through the launch seam.
# detail: {program_id, issue_id, failed_run_id}.
event_program_work_failure_relaunched = "program_work_failure_relaunched"
# ... switch on but no relaunch; today's halt/block path runs. detail: {program_id,
# issue_id, run_id, reason, failure_class} with reason one of evidence_switch_off |
# not_first_work_failure | not_work_failure | no_run_of_record (work_relaunch SKIP_*).
event_program_work_failure_relaunch_skipped = "program_work_failure_relaunch_skipped"
# `run-program` ended on an exception while planning, starting or following. detail:
# {program_id, error, failure_class, classifying_rule}.
event_program_run_command_failed = "program_run_command_failed"

# server-program-brief-submission (always on, no setting): a submitted brief left planning. ONE per
# submission, run_id = submission id. detail: {status (planned|refused|failed), reason, program_id,
# plus failure_class + classifying_rule when failed}.
event_brief_submission_settled = "brief_submission_settled"

# drift-lesson-writer (always on, no setting): graph._wave_review appended ONE
# DriftLesson for a plan whose FINAL drift verdict is above clean. detail: {severity, chars}.
event_drift_lesson_recorded = "drift_lesson_recorded"
# ... no lesson written. detail: {severity, reason} with reason one of
# review_unavailable | review_unreadable | review_input_missing | verdict_clean | no_violations
# (drift_lessons SKIP_*).
event_drift_lesson_skipped = "drift_lesson_skipped"
# ... the ledger append raised OSError; the run continues. detail: {severity, error}.
event_drift_lesson_write_failed = "drift_lesson_write_failed"

# program-save-durable-creation-record (always on): persist_plan rewrote
# the durable creation record after creating the board project (stage=project) or one issue
# (stage=issue). detail: {slug, stage, index, program_id, issue_id, artifact}.
event_program_save_record_written = "program_save_record_written"
# ... the record write raised OSError; the save continues. detail: {slug, stage, index,
# artifact, error}.
event_program_save_record_write_failed = "program_save_record_write_failed"

# program-save-retry-adopts-local (DARK, PROGRAM_SAVE_RETRY_ADOPT): persist_plan adopted the board
# project + issues a prior failed save recorded, by id. detail: {slug, program_id, adopted_issues
# ({index: issue_id}), missing_indexes, reason="creation_record", artifact}.
event_program_save_retry_adopted = "program_save_retry_adopted"
# ... knob on, nothing adopted, today's create path runs. detail: {slug, reason} with reason one
# of no_record | save_completed, plus program_id when known.
event_program_save_retry_adopt_skipped = "program_save_retry_adopt_skipped"
# ... a recorded id is gone from the board or the record disagrees with the plan; the save is
# refused (never a replacement project). detail: {slug, program_id, reason, index, issue_id,
# artifact} with reason one of project_absent | issue_absent | record_plan_mismatch |
# record_unreadable.
event_program_save_retry_adopt_refused = "program_save_retry_adopt_refused"

# board-comments-on-run-program-pages (DARK, BOARD_COMMENTS_ON_PAGES): a run or program page
# rendered >=1 board comment for an issue. detail: {page, project_id, issue_id, count}.
event_board_comments_shown = "board_comments_shown"
# ... no board read was made. detail: {page, project_id, issue_id, reason} with reason one of
# no_board_issue | board_backend_not_local (plus value = the raw BOARD_BACKEND).
event_board_comments_read_skipped = "board_comments_read_skipped"
# ... the local-board read raised; the page renders without comments. detail: {page,
# project_id, issue_id, reason="board_read_error", error}.
event_board_comments_read_failed = "board_comments_read_failed"
# approve-page-shows-change: the run page offered Approve but could not show the change (or part of it).
# plan_slug names the plan (None when no recorded plan matches the approval). detail: {reason}.
event_approval_change_unreadable = "approval_change_unreadable"
# program-dag-use-case-acceptance-lights (DARK, DAG_ACCEPTANCE_LIGHTS): /ui/dag rendered use-case
# lights for a program. detail: {program_id, battery_key, pass, fail, not_yet_run} (counts).
event_dag_acceptance_lights_shown = "dag_acceptance_lights_shown"
# ... a read gave no result for a program. detail: {program_id, reason} (+ battery_key, error when
# known) with reason one of no-program-source | no-use-cases | no-battery-result | battery-unreadable.
event_dag_acceptance_lights_skipped = "dag_acceptance_lights_skipped"
# run-page-comments-all-run-issues (DARK, BOARD_COMMENTS_ON_PAGES): the run page read only the
# run's assigned issue because no other issue the run wrote to was found. detail: {page,
# project_id, issue_id, reason} with reason one of no_run_created_issues |
# run_issue_lookup_failed (plus error).
event_run_page_issue_set_fallback = "run_page_issue_set_fallback"
# program-page-run-issue-comments (DARK, BOARD_COMMENTS_ON_PAGES): a program-page node read
# only its own issue because no other issue its runs wrote to was found. ONE per node, never
# per comment. detail: {page, project_id, issue_id, reason} with reason one of no_run |
# no_run_created_issues | run_issue_lookup_failed (plus error).
event_program_page_issue_set_fallback = "program_page_issue_set_fallback"

# escalation-answer-cli (DARK, ESCALATION_ANSWER): a VP escalation answer was written to the
# escalation issue and handed to the shared approval step. detail: {issue_id, actor, source
# ("cli"|"page"), approval (ApprovalOutcome value)}.
event_escalation_answered = "escalation_answered"
# ... an answer was refused. detail: {reason, actor, source, issue_id?, run_status?, approval?,
# error?}; reason is one of loom.escalation_answer.REFUSE_*.
event_escalation_answer_refused = "escalation_answer_refused"

# owner-resume-blocked-run-cli (DARK, OWNER_RESUME_BLOCKED): the run's owner resumed a run paused on
# a Blocked issue through graph._resume_issue. detail: {issue_id, project_id, actor, source
# ("cli"|"page"), return_state}.
event_run_owner_resumed = "run_owner_resumed"
# ... an owner resume was refused. detail: {reason, issue_id, actor, source, observed_state?,
# error?}; reason is one of loom.owner_resume.REFUSE_*.
event_run_owner_resume_refused = "run_owner_resume_refused"

# owner-cancel-run-command: the run's owner cancelled a NOT-executing run
# (quota_paused|resource_paused|awaiting_approval) through loom.server.runs.cancel_run. detail:
# {reason ("owner_cancel"), actor, source ("cli"|"page"), prior_status,
# owner_reason? (the owner's own words, page only)}.
event_run_owner_cancelled = "run_owner_cancelled"
# ... an owner cancel was refused. detail: {reason, actor, source, observed_status?}; reason is one
# of loom.owner_cancel.REFUSE_* or, from the page, loom.server.approval.REFUSE_NOT_WAITING |
# REFUSE_ALREADY_APPROVED.
event_run_owner_cancel_refused = "run_owner_cancel_refused"

# commit-adoption-typed-event: loom's commit step found nothing to commit but the workspace HEAD
# moved off the pre-step sha, i.e. an agent committed the work itself and loom adopted that
# commit. detail: {sha, author_name, author_email, prior_sha, stage ("wave_execute"|
# "red_review_repair"|"prepush_repair"|"ship_red_repair")}; author_* read from git's own record of `sha`.
event_commit_adopted = "commit_adopted"

# node-constraints-on-run-brief: runner_launch found NO issue_declared_constraints row for the
# launched program node, so RunBrief.declared_file_census/declared_boundaries stay empty (never
# derived). detail: {program_id, issue_id, reason ("no_declared_constraints_row")}.
event_run_brief_constraints_undeclared = "run_brief_constraints_undeclared"

# run-contract-census-divergence-event: graph _schedule found the run's contract file list
# (every plan's allowed_files UNION its WRITE-mode file_census) differs as a set from the node
# census on its RunBrief (WRITE-mode declared_file_census paths). Observation only, no gate.
# detail: {program_id, plan_slugs, added_files (sorted), dropped_files (sorted)}.
event_run_contract_census_diverged = "run_contract_census_diverged"

# drift-review-contract-event (always on, no setting): graph _wave_review handed a drift reviewer
# an input. ONE per drift reviewer call that returned (errored replies included), so one for a
# review that does not escalate and two for one that does; the red-review emits none.
# plan_slug=<slug>. detail: {tier ("first_pass" | "escalation"; absent on rows written before the
# label existed, all first-pass), contract_supplied (bool), contract_chars (int, characters of
# plan-contract text in that reviewer's input after budget trimming; 0 when not supplied)}.
# Observation only, no gate.
event_review_drift_contract_input = "review_drift_contract_input"

# drift-verdict-missing-input (always on, no setting): in graph _wave_review a drift reviewer's
# verdict declared, in its typed missing_input field, that an input it needed was not provided.
# At most ONE per reviewed plan, none when nothing was declared. plan_slug=<slug>. detail:
# {missing_inputs: {tier ("first_pass" | "escalation"): declared input name, first 500 chars}},
# holding only the tiers that declared one. Observation only, no gate.
event_review_input_declared_missing = "review_input_declared_missing"

# run-contract-seeded-from-node-census (dark, RUN_CONTRACT_SEED_FROM_CENSUS): graph _schedule merged
# the RunBrief node census/boundaries into one plan's contract. plan_slug=<slug>. detail: {program_id,
# added_files (normalized WRITE-mode census paths added to allowed_files, order of census),
# boundaries (declared_boundaries newly carried, verbatim), forbidden_conflicts (census paths NOT
# added because the plan's forbidden_files names them)}.
event_run_contract_seeded_from_census = "run_contract_seeded_from_census"

# run-contract-standing-constraints (default-on, RUN_CONTRACT_REPO_CONSTRAINTS): the run graph's
# _vp stage appended the run repo's standing constraints to the VP prompt, detail {repo, count};
# skipped fires once per VP call when the list could not be used, detail {reason, repo} with
# reason in {run_has_no_repo, repo_constraints_file_unreadable: <Exc>,
# repo_constraints_file_not_object, repo_constraints_entry_malformed}. None on record: NO event.
event_run_contract_repo_constraints_applied = "run_contract_repo_constraints_applied"
event_run_contract_repo_constraints_skipped = "run_contract_repo_constraints_skipped"

# unchanged-workspace-decided-before-gates (dark, UNCHANGED_WORKSPACE_DECISION): graph _wave_execute
# found a plan's build left the workspace unchanged (HEAD == base, nothing to stage) and decided it
# before any build gate or reviewer. plan_slug=<slug>. detail: {decision ("already_delivered" |
# "repair" | "repair_exhausted"), deliverables_checked, absent, repair_rounds (0|1), still_unchanged}.
event_unchanged_workspace_decided = "unchanged_workspace_decided"

# library-deliverable-test-use-credit (dark, WIRING_LIBRARY_TEST_CREDIT): graph _wave_ship's wiring
# gate credited one ORPHAN new public symbol because the run brief declares library_deliverable and
# a changed test file uses it beyond importing it (call / instantiation / assert / load reference).
# plan_slug=<slug>. detail: {module, symbol, test_file, program_id}.
event_wiring_library_test_use_credited = "wiring_library_test_use_credited"

# library-test-credit-tracked-tests (dark, WIRING_LIBRARY_TEST_CREDIT): the wiring gate's library
# test credit skipped one TRACKED test file outside the change that could not be read/parsed (it
# neither credits nor refuses), or could not list the worktree's tracked files at all.
# plan_slug=<slug>. detail: {test_file ("" when listing failed), reason ("tracked_test_unparseable" |
# "tracked_list_unavailable"), error, program_id}.
event_wiring_library_test_tracked_skipped = "wiring_library_test_tracked_skipped"

# library-battery-test-program-binding (dark, BATTERY_LIBRARY_TEST_BINDING): the battery author bound
# one library-deliverable scenario to the target's test program. run_id=<program>. detail:
# {program_id, scenario_file, use_case_id, test_program, selectors}.
event_battery_library_test_bound = "battery_library_test_bound"
# ... refused a library binding. detail: {program_id, scenario_file ("" when target-level),
# use_case_id ("" when target-level), reason ("library_target_no_test_program" |
# "library_scenario_foreign_program" | "library_scenario_no_selector" |
# "library_scenario_shell_launch" | "library_scenario_unreadable_launch"), detail}.
event_battery_library_binding_refused = "battery_library_binding_refused"

# battery-author-constraints-and-siblings: a library battery's scenario file already on disk names
# no statically readable test selector, so the other scenarios' author prompts cannot list it.
# detail: {program_id, scenario_file, use_case_id, reason} with reason ==
# "no_statically_readable_test_selector".
event_battery_existing_selector_unreadable = "battery_existing_selector_unreadable"

# library-switch-pair-mismatch-refusal (LIBRARY_SWITCH_PAIR_REFUSAL): a brief declaring
# library_deliverable reached the `loom.plan run` entry with exactly ONE of the two library switches
# (WIRING_LIBRARY_TEST_CREDIT, BATTERY_LIBRARY_TEST_BINDING) on. Knob ON -> refused before any model
# call (exit 1); knob OFF -> observed and planning proceeds unchanged. ONE per planning entry.
# run_id=plan_slug=<program>. detail: {reason ("library_switch_pair_half_on"), switch_on, switch_off}
# (switch_* are the .env knob names).
event_library_switch_pair_refused = "library_switch_pair_refused"
event_library_switch_pair_half_on_observed = "library_switch_pair_half_on_observed"

# library-red-row-outcome-class (LIBRARY_RED_OUTCOME_CLASS): a finished program's completion battery
# came back RED with >=1 bound library scenario classified. ONE per red attempt, right after
# program_completion_battery_red. run_id=plan_slug=<program>. detail: {program_id, battery, sha,
# classes: {scenario_id: {outcome_class, exit_code}}} (outcome_class: selected_test_missing |
# no_tests_collected | test_failed | unclassified; exit_code null when absent).
event_battery_library_outcome_classified = "battery_library_outcome_classified"

# repair-head-boundary-guard (dark, REPAIR_HEAD_GUARD): a repair step (prepush repair or ship
# red-check repair) handed on a head that does not descend from the prior head or whose
# base..head diff touches a forbidden / out-of-scope file; the head is never pushed and the
# step takes its existing work disposition. ONE per refusal. plan_slug=<slug>. detail: {reason
# (repair_head_forbidden_file | repair_head_out_of_scope_file | repair_head_not_descendant |
# repair_head_ancestry_unverifiable | repair_head_boundary_unreadable), stage (prepush_repair |
# ship_red_repair), prior_sha, new_sha, paths, detail}.
event_repair_head_guard_refused = "repair_head_guard_refused"

# ship-ci-wait-binds-pushed-head (DARK, SHIP_CI_WAIT_PUSHED_HEAD): the ship step's CI wait polls
# the head actually pushed (run workspace HEAD via the head_sha seam, read after push), and that
# head differs from the commit recorded before the prepush gate (e.g. a run resumed mid prepush
# repair whose agent had committed). ONE per ship attempt. run_id/plan_slug ride the ledger
# context. detail: {recorded_sha, pushed_sha}.
event_ship_ci_wait_pushed_head_diverged = "ship_ci_wait_pushed_head_diverged"
# ... the pushed head could not be read; the CI wait falls back to the recorded commit.
# detail: {recorded_sha, reason (head_sha_read_failed | head_sha_empty), error}.
event_ship_ci_wait_pushed_head_unresolved = "ship_ci_wait_pushed_head_unresolved"

# probe-completion-announce-once (DARK, PROBE_COMPLETION_ANNOUNCE_ONCE): the B59 rerun watchdog
# observed COMPLETION for a program whose newest status-pass row is already a completion
# (probe_completion or this hold): no proof written, no battery run, no completion row.
# ONE per such pass. run_id/plan_slug = program id. detail: {reason: "already-proven"}.
event_probe_hold_already_proven = "probe_hold_already_proven"

# dormant-switch-decision-surfacing (DARK, DORMANT_SWITCH_DECISIONS): emitted at server start
# (app_from_config) by loom.switch_decisions. run_id="loom-server-boot".
# ONE per switch EVER (surface-once record <state dir>/surfaced_switch_decisions.json). detail:
# {switch, reason (dormant|on_never_fired), fire_class, fire_count, landed_at, soak_days,
# options: ["keep", "fold_into_mode", "remove"]}. Never acts on the decision.
event_switch_decision_surfaced = "switch_decision_surfaced"
# ... the fire report outcome was inapplicable (empty registry). ONE per start, no decisions.
# detail: {outcome: "inapplicable", reason}.
event_switch_decisions_inapplicable = "switch_decisions_inapplicable"
# ... at most ONE per start: switches not surfaced, by typed reason. detail: {not_surfaced:
# {"no_recording_point"|"already_surfaced": [sorted switch names]}}.
event_switch_decisions_not_surfaced = "switch_decisions_not_surfaced"
# ... surfacing skipped for this start with no decisions emitted and the state file untouched.
# detail: {reason (ledger_missing | ledger_unreadable | state_unreadable | state_malformed),
# detail, path}.
event_switch_decisions_skipped = "switch_decisions_skipped"
# ... writing the surfaced record failed (OSError). No decision events are emitted, so the
# pending switches surface on a later start. detail: {reason, path, pending: [sorted names]}.
event_switch_decision_state_write_failed = "switch_decision_state_write_failed"

# agent-sandbox-command-builder (DARK, AGENT_SANDBOX): run_agent's sandbox branch. run_id="".
# ONE per sandboxed run_agent call before the first attempt. detail: {container, runtime, image}.
event_agent_sandbox_call_built = "agent_sandbox_call_built"
# ... the agent call timed out and `<runtime> kill <container>` exited 0.
# detail: {container, runtime, returncode}.
event_agent_sandbox_container_killed = "agent_sandbox_container_killed"
# ... the kill exited non-zero (detail returncode) or raised SubprocessError/OSError (detail
# error). The timeout still propagates.
event_agent_sandbox_kill_failed = "agent_sandbox_kill_failed"
# sandbox-unavailable-environment-hold (DARK, AGENT_SANDBOX): run_agent's pre-call probe found
# the runtime or image absent, so the run is HELD (environment class) and the agent never runs bare. run_id="".
# ONE per held call. detail: {failure_class: "environment", reason (runtime_missing|image_missing),
# runtime, image, probe: argv, returncode+stderr | error}.
event_agent_sandbox_unavailable = "agent_sandbox_unavailable"
# agent-permission-mode-setting (always on, no setting): graph _wave_execute stopped the run because
# Claude Code refused the building agent's tools and the workspace is unchanged. ONE per stopped run,
# also its pending_gate kind. plan_slug=<slug>. detail: {failure_class: "environment",
# refused_tools (sorted names), permission_mode (current value, "" = not set), message}.
event_agent_permission_refused = "agent_permission_refused"
# gate-check-sandbox-runner (DARK, AGENT_SANDBOX): loom.core.check_sandbox.run_check wrapped a
# target-repo check command in a token-free per-call container. ONE per sandboxed check call;
# never on the mode-off path. A timeout also emits the existing agent_sandbox_container_killed /
# agent_sandbox_kill_failed. detail: {label, container, runtime, image, outcome
# (passed|failed|timed_out|error), elapsed_sec, returncode | error}.
event_sandboxed_check_ran = "sandboxed_check_ran"
# node-plan-head-staleness-report (DARK, NODE_PLAN_HEAD_STALENESS=report): one per program-node launch, before create_run. detail: {program_id, issue_id, verdict (fresh|stale-suspect|unknown), plan_head (str|None), current_head, reason, changed_declared_files}.
event_node_plan_head_staleness = "node_plan_head_staleness"
# ... or the check could not judge (the launch proceeds unchanged). detail: {program_id, issue_id, reason, plus plan_head/current_head/mode/error where known}.
event_node_plan_head_staleness_miss = "node_plan_head_staleness_miss"
# plan-drop-reason-events: the graph dropped a plan into failed_plans.
# ONE per dropped slug per run (plan_slug set). detail: {reason (token from graph._PLAN_DROP_KINDS),
# drop_kind (repair_exhausted|check_refused|ship_failed)}.
event_plan_dropped = "plan_dropped"

# probe-brief-read-failure-events (DARK, PROBE_BRIEF_READ_FAILURE_EVENTS): the rerun watchdog's
# probe brief EXISTS but could not be read or parsed (declared use cases fall back to []).
# ONE per brief read. run_id = plan_slug = the probe program id. detail: {program_id,
# exception_class (type(exc).__name__), reason}. Never emitted for a missing brief or with the switch off.
event_probe_brief_unreadable = "probe_brief_unreadable"

# new-dependency-near-miss-refusal (always on, no setting): the dependency guard could not judge a
# manifest (unparseable text, unresolvable base sha, or workspace listing failed) and skipped it.
# ONE per skipped manifest per guard pass. detail: {manifest (repo-relative path or "*"), side,
# reason (unparseable|base_unresolved|listing_failed), error}. A refusal itself is a work_failure record.
event_dependency_guard_manifest_skipped = "dependency_guard_manifest_skipped"

# new-dependency-minimum-age-gate (always on, no setting; dep_guard.MIN_DEPENDENCY_AGE_DAYS):
# ONE per newly declared package per guard pass. too_young_refused detail: {manifest, ecosystem,
# package, age_days, min_age_days} (the refusal itself is a work_failure record);
# registry_unknown detail: {manifest, ecosystem, package, reason}; registry_unreachable detail:
# {manifest, ecosystem, package, error}. Unknown/unreachable only report, never refuse.
event_dependency_too_young_refused = "dependency_too_young_refused"
event_dependency_registry_unknown = "dependency_registry_unknown"
event_dependency_registry_unreachable = "dependency_registry_unreachable"

# DESIGN §15 / GRAPH-SPEC §6.1 failure classes. Only "work" writes a record.
FAILURE_CLASSES = frozenset({"transient", "resource", "environment", "work"})
# The classes the reconciler's bounded REQUEUE accepts (B35, reconciler.requeue pass).
# Defined ONCE here — a failure class added to FAILURE_CLASSES must not have to be
# remembered in the halt path and the ownership path separately.
# A run stored `failed` with any OTHER class — `resource` included — is requeued by
# nobody: the resource path acts on the resource_paused STATUS, never on a failed row,
# so its attempts counter never moves and a class-only ownership test would defer such
# a node's halt forever (a silent zombie program). Consumers of "will anything still
# act on this failure?" read THIS set.
REQUEUE_ELIGIBLE_CLASSES = frozenset({"transient", "environment"})


class EventLedger:
	"""Append-only JSONL ledger. One record per line, keys stable across the
	file (schema_version, ts, kind, run_id, plan_slug, detail)."""

	def __init__(self, path: str | Path, *, now: Callable[[], float] = time.time,
				 findings: FindingsLedger | None = None) -> None:
		self._path = Path(path)
		self._now = now
		self._findings = findings if findings is not None else FindingsLedger(
			self._path.parent / "findings.jsonl", now=now)

	def append(
		self,
		*,
		kind: str,
		run_id: str,
		plan_slug: str | None = None,
		detail: dict[str, Any] | None = None,
	) -> dict[str, Any]:
		record = {
			"schema_version": SCHEMA_VERSION,
			"ts": self._now(),
			"kind": kind,
			"run_id": run_id,
			"plan_slug": plan_slug,
			"detail": detail or {},
		}
		self._path.parent.mkdir(parents=True, exist_ok=True)
		with self._path.open("a", encoding="utf-8") as fh:
			fh.write(json.dumps(record, sort_keys=True) + "\n")
		if kind == "park_refused":
			d = detail or {}
			self._findings.append(
				source="loom", repo="loom", pr_or_run=run_id,
				class_slug="park:" + str(d.get("verdict", "")),
				file=plan_slug or "", claim=str(d.get("blocked_reason", "")),
				severity="park")
		if kind == event_integration_probe_failed:
			d = detail or {}
			self._findings.append(
				source="loom", repo="loom", pr_or_run=run_id,
				class_slug=class_slug_for("work", "integration-probe-failed"),
				file=str(d.get("feature", "")),
				claim=f"probe {d.get('name', '')} failed: expected "
				      f"{d.get('expected', '')}, got {d.get('actual', '')}",
				severity="work")
		return record

	def read(self) -> list[dict[str, Any]]:
		if not self._path.exists():
			return []
		return [
			json.loads(line)
			for line in self._path.read_text(encoding="utf-8").splitlines()
			if line.strip()
		]

	def record_failure(
		self,
		*,
		failure_class: str,
		run_id: str,
		plan_slug: str | None = None,
		detail: dict[str, Any] | None = None,
		classifying_rule: str | None = None,
	) -> dict[str, Any] | None:
		"""Write a work-failure record for WORK-class failures only (§6.1).
		resource/environment/transient classes are PAUSES/retries and write
		nothing — returns None."""
		if failure_class not in FAILURE_CLASSES:
			raise ValueError(f"unknown failure_class: {failure_class!r}")
		self._findings.append(
			source="loom", repo="loom", pr_or_run=run_id,
			class_slug=class_slug_for(failure_class, classifying_rule),
			file=plan_slug or "", claim=str((detail or {}).get("error", "")),
			severity=failure_class)
		if failure_class != "work":
			return None
		d = dict(detail or {})
		d["failure_class"] = failure_class
		return self.append(kind="work_failure", run_id=run_id, plan_slug=plan_slug, detail=d)
