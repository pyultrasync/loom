# E2 Graph Spec v4 — node/edge contract for `loom/core/graph.py` (W7)

Status: **binding contract** for the E2 delivery items (§10). Authored by Fable
2026-08-02. v2 reconciled the 17 findings of red-review round 1 (`[RRn]`); v3
reconciled round 2's 4 insufficient-priors and 10 new defects (`[Fn]`); v4
applies the delta-pass dispositions (`[V3-n]`) verbatim.
Ancestry: the predecessor `graph.py` (ported, not imported — DESIGN §10). Reads
with DESIGN §5/§6/§15 and SIMULATION S1–S4.

## 0. Locked decisions (operator, 2026-08-02)

| # | Decision |
|---|---|
| 1 | **Webhook verification**: `test_webhooks` drives the endpoint with synthetic HMAC-signed payloads recorded from Plane CE's webhook format; live Plane→loom delivery is a marked integration test + one manual round-trip. The E2 milestone gate is hermetic. |
| 2 | **Delivery**: contract-scoped cascade items sequenced per §10, with the two security/seam-sensitive pre-items (ship seam, state-machine amendment) built by Fable interactively per the W5 workforce rule. |
| 3 | **Execution model**: the runner body IS the graph process. At a durable `interrupt()` the process checkpoints and **exits**; resume submits a fresh body under the same `run_id` through a reap-then-claim protocol (§5.3) that closes the double-spawn race. |

## 1. Execution model

```
POST /api/runs {repo_url, need}   (ssh-shaped URLs rejected loudly [F2];
                                   https AND absolute local paths accepted
                                   [V3-3] — mirrors.py supports both; projects
                                   table is E3, runs carry repo_url [F4]) [e2d]
  → DB: runs+1 (status=queued, need+repo_url persisted; pgid NULL)  [F3]
  → Runner admission (caps): spawn → status=running + pgid + leader
    start-time recorded at actual spawn [F3, F7]                 [S1-3]
  → Runner.submit(user_id, run_id, argv=GRAPH_RUN_ARGV(run_id)) [RR6]
       argv = [sys.executable, "-m", "loom.core.graph_main", "--run", run_id]
       graph_main reads need/repo_url/user_id from the runs row [F4] and
       executes graph.invoke(...) on thread_id=run_id
  gate interrupt → LG checkpoint → PL best-effort write → DB status
       → PROCESS EXITS                                          [S1-10]
  approval webhook or reconciler → reap → claim → resume submit [S1-11, §5.3]
       argv = [..., "--resume", run_id]
  run completes → worktrees torn down, leases closed → status=done  [S1-12/13]
```

- One LangGraph thread per run (`thread_id = run_id`), `SqliteSaver` at
  `config.graph_checkpoint_path` (default `work/state/checkpoints.sqlite`, WAL).
- The graph process writes its own DB rows (runs status, quota usage §6.2) —
  SQLite WAL + short transactions (storage.py doctrine). The server's Runner
  never needs an in-process callback from the child. [RR4]
- Every wait/poll/clock read takes `sleep=`/`monotonic=` seams.

## 2. RunState (LG state schema)

Port of V2 `RunState` (TypedDict, total=False), loom fields added:
`run_id, user_id, project_id, need, repo_url` · `roadmap` (RoadmapContract) ·
`plan_contracts: dict[slug, PlanContract]` · `plane_refs: dict[slug, PlaneRef]` ·
`escalation_ref: PlaneRef | None` [RR3] · `waves, wave_index` ·
`task_results, commit_shas, worktree_paths` · `drift_reports, approvals, shipped,
failed_plans` · `log: list[str]` · `vp_escalation`. All values JSON-serializable.

## 3. Topology (nodes → edges)

| Node | Does | PL transition on success |
|---|---|---|
| `vp` | roadmap from need (run_agent, throwaway worktree) | parent issues → `Scoped` [S1-4] |
| `user_gate`/`vp_retry` | VP escalation via a dedicated **escalation issue** (§3.1) | escalation issue → `In Review` |
| `preflight` | repo clean-clone check + credential probes | — |
| `pm_contracts` | contracts per plan (embed_contract into issue body) | issues → `Planned`, cycle "wave-N" [S1-5] |
| `schedule` | waves via `parallel_eligible` (E2: overlap ⇒ forced serial) | — |
| `wave_execute` | per plan: mirror ensure + worktree lease [S1-6], implementer via `run_agent` [S1-7] | issues → `Implementing` |
| `wave_prepush` | the repo's full pre-push check with its bounded repair, before review and approval; `wave_ship` runs it again before push | — (unrepaired: issue → `Blocked`) |
| `wave_review` | reviewer on chunked diffs, drift report as PL comment [S1-8] | issues → `In Review` |
| `wave_gate` | per-plan approval gate (§3.2); **process exits** at interrupt | (human) `In Review` → `Approved` |
| `wave_ship` | ship via the **ship seam** (§4): user-token push, PR, CI-green check, squash-merge [S1-12] | issue → `Shipped` |
| `record` | run bookkeeping, worktree teardown + lease close [S1-13] | — |
| `pm_refine` | remaining contracts refresh [S1-9] → loop or END | — |

Edges: `START→vp`; `vp →(escalate)→ user_gate→vp_retry→(loop)`; `vp→preflight→
pm_contracts→schedule`; `schedule →(empty: E1)→ END (done, "empty roadmap")`;
`schedule→wave_execute→wave_prepush→wave_review→wave_gate→wave_ship→record→pm_refine
→(next_wave)→ wave_execute | (done)→ END`.

**Every PL state write goes through `transition_allowed(from, to)`** — illegal
raises, unknown raises (mapping.py:64-71). `SHIP_APPROVAL=auto` (E11):
`wave_gate` skips the interrupt and performs `In Review→Approved` itself, logged,
still through `transition_allowed`.

### 3.1 Escalation gate — resumable by construction [RR3]

`user_gate` creates a dedicated **escalation issue** identified by
`ESCALATION_LABEL` (a Plane label, s1 — NOT an embedded token, so contract
scans skip it structurally and `issue_to_plan` is never called on it [F14]).
The VP's question goes in a COMMENT; the description starts EMPTY. The issue
enters `In Review`; the graph interrupts and exits with DB
`status=awaiting_approval`, `pending_gate={kind:"escalation", issue_id}`.
**The operator writes the answer into the empty DESCRIPTION** and transitions
`In Review→Approved` — the same APPROVAL_STATE webhook path resumes the run
(§5.3). On resume the node reads the description; still-empty → re-block with
a reminder comment ("unedited" = empty, deterministic). Resolved escalation
issues park in `Approved` (accepted cosmetic limitation, documented).
Escalation issues are created by the gate itself, so no pre-issue gap exists.

### 3.2 Ship gate — re-reads Plane on every entry [RR13]

On EVERY entry (fresh or resume), `wave_gate` reads the CURRENT PL state of all
wave issues via the client and interrupts only for plans not yet `Approved`.
An approval whose webhook was consumed as a no-op (claim already taken by a
sibling's approval) is therefore honored on the very next gate entry, and the
reconciler's mismatch pass (§7) is the bounded fallback, not the primary path.

## 4. The ship seam — `loom/core/ship.py` [RR1]

New seam, **Fable-built (security-sensitive, W5 rule), ONE fake**
(`tests/fakes/github.py` + recorded response shapes):

- `push(lease, repo_url, token, *, sleep=None, monotonic=None)` — calls
  `workspace.worktrees.push_branch` with an EXPLICIT validated `push_url`
  (never the symbolic `origin`, which resolves through agent-writable
  repo-local config — pushurl/insteadOf diversion) and per-invocation
  credential-helper neutralization (`-c credential.helper=`) so a planted
  helper cannot observe the credential [s2-RR F1]. The USER's OAuth token
  travels via an ephemeral `GIT_ASKPASS` helper passed through a new
  keyword-only `extra_env: dict[str, str] | None = None` parameter added
  (additive) to `run_git`/`push_branch`; `extra_env` may never override the
  pinned git hygiene keys (raises) [s2-RR F5]; the https host is pinned to
  `github.com` exactly with charset-validated owner/repo segments — a foreign
  https host would otherwise be OFFERED the token by askpass [s2-RR F2];
  check-runs reads are truncation-guarded (`per_page=100` + total_count
  equality) [s2-RR F3]; empty token fails fast and typed [s2-RR F6]. The
  pre-push census reads the include-EXPANDED effective config (the same view
  the push resolves) and refuses on any diversion-capable key [s2-RR round 3].
  Disclosed residual (accepted): census and push are two subprocesses, so a
  check-then-act window exists in principle — mitigated by the belt `-c`
  flags and by wave_ship running only after the implementer agent completes — **s2's allowed list therefore includes
  `loom/workspace/git.py` and `loom/workspace/worktrees.py` (additive
  parameters only)** [F2]. The token reaches ONLY that one git subprocess env:
  never `os.environ` (no cross-tenant bleed under concurrent ships), never
  argv, never an agent env, never logged. **Flock ownership: `ship.push` holds
  NO lock — `push_branch`'s internal mirror flock is the only one** (no
  double-acquire self-stall). **ssh-shaped remotes are rejected loudly at
  `POST /api/runs`** — git never consults ASKPASS for ssh, which would
  silently ship as the host identity [F2]; https remotes use the token via
  ASKPASS and absolute local paths need no credentials at all (hermetic
  tests + on-host sandboxes, mirrors.py:63-72) [V3-3].
- `open_pr(repo, head, base, title, body) -> pr_number` and
  `merge_pr(repo, pr_number, method="squash")` — GitHub REST via httpx
  (plane client pattern): typed results, non-2xx → `GitHubAPIError(status,
  body)`, never grep response text.
- `ci_conclusion(repo, sha)` — check-runs poll with injectable backoff. The
  FULL conclusion vocabulary is pinned from recorded check-runs shapes (s2
  fixtures) and each value has an explicit disposition: `success` → green;
  `failure`/`timed_out`/`action_required`/`startup_failure`/`cancelled` →
  blocking; `neutral`/`skipped` → non-blocking (path-filtered jobs are
  routine); `stale` → re-poll; in-progress/queued → pending; **anything else
  raises** (recognized-states doctrine) [F10]. Merge requires all
  non-non-blocking checks green. **Zero check runs on the sha is a vacuous
  pass — stated deliberately** (fail-soft gate doctrine: a repo that declares
  no CI is not invented one) [V3-4]. The whole poll carries a deadline
  (`config.ci_poll_deadline_sec`, default 1800, injectable); exceeding it is a
  resource-class pause, never an unbounded loop [V3-4].
- Token materialization: vault → ship seam call sites inside `wave_ship` only.

## 5. Pause/resume protocol

### 5.1 Pause states — DB is the source of truth [RR7]

DB `runs.status` is authoritative; the PL `Blocked` mirror is **best-effort at
pause time and eventually-consistent via the reconciler** — so E9 (Plane itself
down) pauses cleanly with a DB-only write and the PL mirror lands when Plane
returns. Statuses: `queued | running | awaiting_approval | resuming | quota_paused |
resource_paused | done | failed | cancelled` [RR14, F3 — `queued` covers the
caps-held window; `quota_paused` matches SIMULATION E10 and
Runner.RunStatus.QUOTA_PAUSED].

A pause with no PL surface yet (resource/environment failure during `vp` or
`preflight`, before any issue exists — E13-at-vp) is DB-only by design; the run
view and reconciler log carry the reason. [RR17]

### 5.2 Blocked return-states [RR2] — stored in the DB, never in the issue

Pausing an issue writes `Blocked` in Plane and records the return state in
**`runs.pause_state`** (JSON `{issue_id: {return_state, reason, ts}}`) — the DB
is the source of truth (§5.1); the issue gets only a human-readable comment.
Nothing is embedded in the issue body, so `issue_to_plan`/`extract_contract`
(single-token-strict) never sees a second token — a pause can never corrupt a
contract [F1]. A pause on an ALREADY-paused issue preserves the existing
`pause_state` entry (never overwritten — no `Blocked→Blocked` return loops);
cancel likewise preserves it. **A successful resume DELETES the issue's
`pause_state` entry after the `Blocked → return_state` transition succeeds —
the preserve rule applies only while the issue is still Blocked** [V3-1], so a
later unrelated pause records the CURRENT state, never a stale one. Resume transitions `Blocked → return_state`
through `transition_allowed`. **Seam amendment (pre-item s1):** `mapping.py
_ALLOWED` adds `"Approved"` to Blocked's targets so a pause at ship (E8) can
legally return to `Approved` and then ship; s1 also adds `ESCALATION_LABEL`
(§3.1) and a test asserting `issue_to_plan` works on a paused issue. `Shipped`
stays unreachable from `Blocked` — cancel/pause skip `Shipped` issues [F9].

E8 walkthrough: push denied → issue `Approved→Blocked` (+remedy comment,
return_state=Approved) → DB `resource_paused` → operator fixes token →
reconciler/probe resumes → `Blocked→Approved` → wave_ship retries → `Approved→
Shipped`. Legal at every step.

### 5.3 Reap-then-claim resume — closes the double-spawn race [RR5]

Resume (webhook or reconciler, identical path):
1. `Runner.reap()` — collect exited children; a run whose process is still
   alive (`poll() is None`) is NOT claimable; the deferred attempt is OWNED BY
   THE RECONCILER [F14] — the webhook is idempotency-consumed and never
   retries; reconciler action (b) picks the run up within
   `reconciler_poll_sec`. Reap triggers: every webhook resume attempt, every
   reconciler tick, every admission cycle. [RR5 reap owner]
2. Claim: `UPDATE runs SET status='resuming', resuming_ts=? WHERE run_id=?
   AND status IN ('awaiting_approval','quota_paused','resource_paused')` —
   rowcount 1 wins; loser no-ops (C4). **`resuming` is leased, not terminal
   [F6]:** boot and every reconciler tick treat a `resuming` row with no live
   runner entry and `now - resuming_ts > config.claim_lease_sec` (default 120,
   injectable) as claimable again — a crash between claim and submit
   self-heals instead of hanging forever. **The re-claim is the SAME
   single-UPDATE rowcount-1 pattern with the observed `resuming_ts` in the
   predicate** (`... SET resuming_ts=? WHERE run_id=? AND status='resuming'
   AND resuming_ts=?`) — boot and a concurrent tick cannot both win [V3-5].
3. `Runner.submit(user_id, run_id, argv=GRAPH_RESUME_ARGV(run_id))`. **Submit
   semantics amendment (e2d): submitting a run_id whose entry is live is an
   error** — never a silent overwrite; caps count honestly.

### 5.4 Restart disposition (R1) [RR9]

`runs.pgid` AND the group leader's process start time are persisted at actual
spawn [F7]. On server boot (lifespan, before serving):
- `status='queued'` rows → fresh submit (they have NO checkpoint — never a
  resume) [F3]. Cancel-of-queued dequeues and marks `cancelled` (Runner.cancel
  amended in e2d to handle QUEUED entries) [F3].
- `status='running'` rows → probe the process group; **kill ONLY on identity
  match** — pgid alive AND its leader's start time equals the recorded one
  (within 1s); a recycled pgid after reboot/pid-wrap is treated as dead, never
  killed [F7]. A matched orphan is terminated (SIGTERM group, bounded wait,
  SIGKILL) — session leaders cannot be re-adopted; R1's contract is
  resume-at-last-node, not process continuity. Either way: boot-only claim →
  resume submit.
- stale `resuming` rows → re-claim per the §5.3 lease [F6].
Runner in-memory state is rebuilt empty; the boot pass is the reconciliation.

### 5.5 Cancel (R2)

`POST /api/runs/{id}/cancel` [e2d]: `Runner.cancel` (SIGTERM→SIGKILL the
group; dequeue if QUEUED [F3]) → **DB `cancelled` FIRST** (DB-authoritative,
§5.1) → **the SERVER performs teardown** (worktrees removed, leases closed —
the dead process cannot) → PL mirror best-effort: `Blocked` ("cancelled") ONLY
on issues with a legal path to Blocked — `Shipped` issues are skipped and
logged, never written [F9]. Checkpoint survives; resumable only by explicit
operator action.

## 6. Failure taxonomy dispositions + capture streams

### 6.1 Dispositions (DESIGN §15 — normative)

| Class | In-graph behavior | PL (best-effort, §5.1) |
|---|---|---|
| transient | bounded retry inside `run_agent` (exists) | — |
| resource (E9/E10/E12/E13) | typed `ResourceUnavailableError(resource, resume_after_ts)`; checkpoint + exit; DB `resource_paused` (`quota_paused` for E10); per-class hold in runner [e2d owns, RR8]; reconciler resubmits after resume-at/probe | issue → `Blocked` + reason + resume-at |
| environment (E14) | repair → retry once → checkpoint + exit, DB `resource_paused` | issue → `Blocked` + exact remediation + options |
| work | reviewer verdict / gate refusal; one bounded repair round then fail the PLAN (not the run) | `In Review→Implementing` bounce or → `Blocked` |

E12 note [RR16]: OAuth token refresh is DEFERRED (CHANGELOG deferred list — no
refresh tokens yet), so E12 is a plain resource pause with a re-auth remedy;
**SIMULATION.md E12 row is amended in this PR** to match (refresh noted as
deferred). No failure record for resource/environment (pauses); work-class
failures write the typed failure record.

### 6.2 Capture streams (flywheel) + quota persistence [RR4]

- `loom/core/events.py`: append-only JSONL ledger (schema_version, ts, kind,
  run_id, plan_slug, detail — V2 ancestry). Lands with e2a.
- **`quota_ledger` DB table** (user_id, run_id, input_tokens, output_tokens,
  cache_read_input_tokens, cache_creation_input_tokens (both nullable: NULL == not recorded; never in a cap or spend total),
  ts): the GRAPH process inserts a row after every `run_agent` call; the
  Runner's admission/soft-limit reads aggregate from the DB through a DB-backed
  ledger adapter [e2d]. **Interface AMENDMENT, not drop-in [F8]: persisted `ts`
  and window boundaries are WALL-CLOCK (injectable `now=`)** — the in-memory
  ledger's monotonic domain is per-process and meaningless across the
  graph/server boundary; it survives only in unit tests. Survives restarts;
  E10 works across the process boundary.

## 7. Webhooks (e2b) + reconciler (e2c)

- `POST /webhooks/plane`. **Registered ONLY when `config.plane_webhook_secret`
  is non-empty; empty secret → route absent + loud startup log, reconciler poll
  is the sole resume path** [RR15]. HMAC via constant-time compare; bad/absent
  signature → 401, loud log.
- Idempotency (E5): `webhook_events` table by event id; duplicate → 200 no-op.
  Unknown issue/run (E6): 200 + loud log. Only APPROVAL_STATE transitions on a
  claimable run trigger §5.3; everything else is bookkeeping.
- Payload shapes captured from pinned Plane CE v1.4.0 into
  `tests/fakes/recorded/webhook_*.json` BEFORE e2b queues; degenerate cases:
  missing signature, malformed JSON, unknown event id, **unset secret**.
- **Reconciler (e2c)**: each tick (injectable `config.reconciler_poll_sec`,
  default 300) and each boot: reap; then for each active run compare DB status,
  LG checkpoint state, and PL state. Actions, **resume-before-mirror** [F5]:
  (a) DB `awaiting_approval`/paused runs whose PL says `Approved` or whose
  resume-at passed → §5.3 resume (covers lost AND consumed-no-op webhooks
  [RR13], and deferred still-alive attempts [F14]); (b) deferred-mirror writes,
  scoped EXPLICITLY to `status IN (quota_paused, resource_paused)`, skipping
  any issue whose current PL state is `Approved` (a resume signal belongs to
  (a), never overwritten [F5]) and skipping runs with zero issues (pre-issue
  DB-only pauses [F14]); (c) stale `resuming` re-claims [F6]; (d) genuine
  divergence → `PL: Blocked` + loud report, never silent repair (R4).
  (b1) finished-run write-back: a program node whose newest run is `done` but whose
  issue is not completed on the board gets the driver's own `Done` write, once per
  run (`node_done_writebacks`), so a dead launching process never strands its
  dependents; a failed write is retried on the next tick.

## 8. Storage + config additions (all additive)

Tables [e2a]: `runs` (run_id PK, user_id, **need, repo_url** [F4], status,
pgid, **proc_start_ts** [F7], **resuming_ts** [F6], **pause_state JSON** [F1],
pending_gate JSON, created/updated_ts) · `webhook_events` (event_id PK,
received_ts) · `quota_ledger` (§6.2, wall-clock ts [F8]). No `projects` table
in E2 — runs carry repo_url directly; projects arrive in E3 [F4]. Config:
`graph_checkpoint_path` [e2a], `reconciler_poll_sec`, `claim_lease_sec` [e2d], `ci_poll_deadline_sec` + `github_api_base` [s2]
— **`loom/config.py` additive fields are in e2a's and e2d's allowed lists**
[RR12]. Knobs .env-overridable per doctrine.

## 9. Test matrix (milestone gates)

| Test file | Covers |
|---|---|
| `tests/test_graph_gates.py` [e2a] | S1-10/11 (interrupt→exit→resume shape), E1, E2, E8 (full §5.2 walkthrough), E11, E13-at-vp (DB-only pause), escalation round-trip (§3.1), gate re-read (§3.2); every PL write asserted through `transition_allowed` |
| `tests/test_webhooks.py` [e2b] | E5, E6, C4 (race → single writer), HMAC reject, malformed payload, unset-secret → route absent |
| `tests/test_reconciler.py` [e2c] | R4 (divergence → Blocked) [RR11], deferred-mirror write, consumed-approval resume, boot pass (R1: alive-orphan kill + resume, dead → resume), resume-at expiry |
| `tests/test_runner_integration.py` [e2d] | reap-then-claim (§5.3), submit-on-live-run_id error, DB-backed quota adapter (E10 across processes), per-class holds, cancel teardown (R2) |
| integration (marked) | live Plane round-trip; live GitHub ship against a sandbox repo |

**Milestone E2 exit**: all four unit files green [RR11] + one end-to-end dry run
with fake transport + fake github (`SHIP_APPROVAL=auto`, sandbox tmp repo)
driving all nodes.

## 10. Delivery plan [RR8/10/11/12 — split v2]

| Item | Builder | Allowed files | Depends on |
|---|---|---|---|
| **s1** state-machine amendment | **Fable** | `loom/plane/mapping.py` (+Blocked→Approved, `ESCALATION_LABEL`; NO embedded tokens — pause state is DB-only per §5.2), its tests incl. paused-issue `issue_to_plan` regression | spec merge |
| **s2** ship seam | **Fable** (security) | `loom/core/ship.py` + `ship_askpass.sh`, `loom/workspace/git.py` + `loom/workspace/worktrees.py` (additive `extra_env`/`push_url` parameters ONLY [F2, s2-RR F1]), `loom/config.py` (additive: `ci_poll_deadline_sec`, `github_api_base`) [s2-RR F4], `tests/fakes/github.py`, recorded shapes, its tests | spec merge |
| `loom-e2a-graph-core` | cascade | `loom/core/graph.py`, `loom/core/graph_main.py`, `loom/core/events.py`, `loom/storage.py` (additive), `loom/config.py` (additive), `tests/test_graph_gates.py` | s1, s2 |
| `loom-e2d-runner-api` | cascade | `loom/server/runs.py`, `loom/server/app.py` (factory params + lifespan), `loom/runner/*` (additive: DB ledger adapter, **`loom/runner/resume.py` — the ONE §5.3 claim/resume helper** [F11], holds, reap/submit semantics), `loom/config.py` (additive), `tests/test_runner_integration.py` | e2a |
| `loom-e2b-webhooks` | cascade | `loom/server/webhooks.py`, `loom/server/app.py` (route registration), `tests/fakes/recorded/webhook_*.json`, `tests/test_webhooks.py` — resume ONLY via `loom.runner.resume` [F11] | **e2d** [F11] |
| `loom-e2c-reconciler` | cascade | `loom/core/reconciler.py`, `tests/test_reconciler.py` — resume ONLY via `loom.runner.resume` | e2b |

Order: s1, s2 (Fable) → e2a → e2d → e2b → e2c — strictly serial (loom's own
delivery queue is same-repo serial, and e2b/e2d overlap on app.py) [F11].
Everything not in an item's allowed list is forbidden for it. Acceptance for
every item = loom's own CI (uv sync --frozen · ruff check . · pytest -q -m
unit), per the CI-derived-criteria doctrine.
