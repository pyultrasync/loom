# loom — V3 Design

## Design Status: IN PROGRESS

Multi-user, multi-agent delivery orchestrator. Successor generation to
a private predecessor (V2). This document is the
design contract: read it before any change (same doctrine as V2).

---

## 0. Prime objective (operator directive 2026-08-10 — the north star)

**Loom's purpose is to be the ecosystem's EFFICIENT AUTONOMOUS ORCHESTRATOR — the
highest-capability project handler.** Not a task runner: a *project* handler that
takes a goal, plans a dependency-ordered program, executes it end-to-end, and ships
— hands-off — improving its own efficiency over time. Every loom design decision is
judged against this.

**Measurable definition (the acceptance bar):**
1. AUTONOMOUS: a real multi-issue program runs brief → plan → execute → ship with zero
   human intervention on the happy path (interventions are capability-gap telemetry,
   P19, and must trend down per program).
2. PROJECT-LEVEL: the unit of work is a DAG of issues with real dependencies, not a
   single task — the deterministic scheduler walks it (models plan, code schedules).
3. EFFICIENT (two measured axes, both must improve): (a) iterations-per-ship falling at
   constant quality — hardened seams, tiered model routing, context altitude; (b) COST
   falling as stable LLM steps CRYSTALLIZE into deterministic Python (B57 / the predecessor
   P48) — the orchestrator gets cheaper and more deterministic the longer it runs.
4. HIGHEST-CAPABILITY: handles programs the predecessor cascade cannot (cross-repo,
   long-horizon, multi-wave) — the successor generation, not a peer.

**Two load-bearing roadmap pillars:**
- **Execution completeness** — the scheduler→runner bridge (B58): today loom can PLAN a
  program (B49, first live DAG 2026-08-09) but has no wired consumer turning the
  scheduler's topological order into executed runs. THE gap between "plans a project" and
  "does a project"; nothing else in the objective is reachable without it.
- **Efficiency over time** — crystallization (B57): the standing lifecycle converting
  proven LLM workflows into deterministic code under shadow/canary.

By the P49 first-integration rule, loom's autonomous-orchestrator capability is NOT
"done" until one real program runs brief→ship hands-off with that run on record.

---

## 1. Problem statement (grounded in V2, not hypotheticals)

Observed in the running the predecessor system (soak era, 2026-07 → 2026-08):

| V2 pain | Evidence | loom answer |
|---|---|---|
| **Clone tax** — every plan in every wave gets a fresh full clone + dep sync | V2 hard rule "agents work in fresh clones"; wave of N plans ⇒ N clones of the whole repo + N venv builds; disk and wall-clock scale with repo size × parallelism | Shared bare mirror per repo + one worktree per agent: objects stored once, worktree add is O(checkout) not O(history) |
| **Plans are opaque text** — the human surface is Telegram prose; the drive queue is a local file invisible to anyone but the host operator | V2's own docs: "the queue is the issue tracker" — but it is queryable only via dashboard/MCP on one machine; roadmap contracts live inside checkpointer state | The configured board (loom's local board or self-hosted Plane, chosen by BOARD_BACKEND) is the source of truth for work state: issues/states are the queryable, multi-user project surface; loom holds only execution state |
| **Single-user to the bone** — one `TELEGRAM_CHAT_ID`, one quota ledger, one secrets env, one `state/` dir | V2 `.env` has exactly one identity everywhere; no login concept | Multi-user from the first commit: GitHub OAuth, per-user projects/quota/secrets/process groups |
| **One approval surface** — ship gate is a Telegram tap in a single group | V2 `SHIP_APPROVAL=telegram` | Approval = an Approved transition on the configured board (Plane webhook, or the run page), per-user by construction |

**What V2 got right and loom keeps (port, don't import):** typed pydantic contracts at
every hand-off; gates as graph edges; LangGraph + SQLite checkpointer for durable
resume; scope-contract discipline (allowed/forbidden files, derisked + rejected
actions, determinism doctrine); wave engine with disjoint `allowed_files` and per-wave
drift refinement; context altitude per role; quota as the budget; injectable waits;
Claude Code CLI as the execution substrate (subscription billing, no API keys);
external-command dialogues have ONE fake.

---

## 2. Design principles

1. **Port, don't import.** Proven V2 patterns are re-implemented here against loom's
   contracts; no cross-repo imports.
2. **Shared-nothing between users; shared-mirror between agents.** User state never
   crosses a tenancy boundary; git objects are shared read-mostly infrastructure.
3. **The configured board owns work state; loom owns execution state.** The board is
   loom's local board or Plane (`BOARD_BACKEND`); Plane is optional. If it answers "what
   should be built / what is its status?" it lives on the board. If it answers "what is process X
   doing right now?" it lives in loom.
4. **Every external system behind one seam with one fake** (git, Plane, GitHub OAuth,
   Claude CLI). Never detect success by grepping output text.
5. **Gates are graph edges.** A failed gate cannot reach ship. Ship requires an
   approval transition unless `SHIP_APPROVAL=auto`.
6. **Injectable waits** — every poll/retry takes `sleep=`/`monotonic=` seams.
7. **Isolation insurance.** `ISOLATION=worktree` (default) | `clone` — the V2-style
   full clone remains one env flip away if worktree sharing misbehaves.

---

## 3. Architecture overview

```
                       GitHub OAuth        Plane CE (docker, self-hosted)
                            │                    ▲            │ webhooks
                            ▼                    │ REST       ▼
   Browser ──────► loom-server (FastAPI) ────────┴──── /webhooks/plane
                    │  sessions · tenancy · API · SSE
                    ▼
              runner (per-user process groups, quota ledgers)
                    │ spawns
                    ▼
              cascade graph (LangGraph + SQLite checkpointer)
               VP → PM → Planner → Implementer → Reviewer   (wave engine, ported)
                    │ agent nodes exec in
                    ▼
              workspace manager
               mirrors/<user>/<repo>.git  (bare, per-user, flock-serialized fetch/push/gc)
               work/<user>/<run>/<plan-slug>/   (one worktree per agent, own branch)
                    │
                    ▼
              run_agent() → Claude Code CLI (--output-format json, per-call usage)
```

Human-in-the-loop: LangGraph `interrupt()` pauses durably; a state transition on the
configured board (a Plane webhook when Plane is the board) or a loom-UI action resumes
the graph. Telegram is **not** in Phase 1 — it
becomes an optional notification adapter later.

---

## 4. Worktree execution model (thesis 1)

**Layout** (all under `LOOM_HOME`, default `~/loom`):

```
mirrors/<user-id>/<host>/<owner>/<repo>.git   bare mirror; origin = real remote
                                      (per-user: tenants share no object store,
                                       refs namespace, or hooks dir — principle 2)
work/<user-id>/<run-id>/<plan-slug>/  worktree, branch impl/<plan-slug>
```

**Concurrency discipline** (the correctness core):

- One `flock` per mirror serializes: `fetch`, `worktree add/remove`, `push`,
  maintenance. Rationale: these touch shared refs/packs.
- Commits inside worktrees run lock-free: object writes are content-addressed
  (concurrent-safe) and each agent owns its branch ref and its own index.
- `gc.auto=0` on every mirror; maintenance is an explicit, lock-held, idle-time task.
  (Auto-gc racing a concurrent commit is the classic shared-repo corruption source.)
- Worktree leases: DB row per worktree (user, run, path, created, state). A doctor
  task prunes dangling worktrees (`git worktree prune`) and stale leases — nothing is
  ever deleted while its lease is live.
- Pushes go to the real origin using the **user's** credentials (per §5), from within
  the worktree, under the mirror lock.

**Fallback:** `ISOLATION=clone` restores V2 semantics per-run with zero code-path
changes above the workspace-manager seam.

---

## 5. Multi-user tenancy (thesis 2)

- **Identity:** GitHub OAuth (Authlib). Provider is pluggable behind `auth/provider.py`;
  GitHub ships first. Server-side sessions (DB-backed, httpOnly cookie).
- **Per-user rows:** projects (1:1 with Plane projects), quota ledger, runner budget
  (`per_user_max_parallel`), encrypted secrets (Fernet; key from `LOOM_SECRET_KEY`),
  workspace subtree `work/<user-id>/`.
- **Git identity:** runs commit/push as the *user* — their OAuth token (repo scope)
  is materialized ONLY inside the ship seam's git subprocess env (`GIT_ASKPASS`
  via an `extra_env` seam; GRAPH-SPEC §4), never in an agent env, never in argv,
  never logged. Agent envs remain allowlist-built with no token. No shared bot
  identity; ship requires an https remote (ssh would silently use the host
  identity and is rejected loudly).
- **Process isolation:** each run is a `setsid` process group tagged `user:run`;
  cancel = kill-tree; caps enforced per-user then globally.
- **Substrate accounting (accepted Phase-1 limitation):** one host Claude subscription;
  per-user *token ledgers* provide fairness accounting, not billing separation. Seam
  reserved: `CLAUDE_CONFIG_DIR` per user enables per-user subscriptions later.

---

## 6. The work board: local or Plane (thesis 3)

`BOARD_BACKEND` selects the board that owns work state: `local` (loom.local_board.LocalBoard over loom's own database; the blank default) or `plane`. Plane is optional. Ship needs the issue's `Approved` transition on the configured board, not a Plane transition, unless `SHIP_APPROVAL=auto`. On loom's own surface, page approval is always available to the run's owner; escalation answers (`ESCALATION_ANSWER`) and command-line resume (`OWNER_RESUME_BLOCKED`) are switches that are on by default (an explicit false, 0, no or off turns one off). Under `MERGE_POLICY=enforce` the operator hold accepts the owner's page approval at the ship gate while the commit to be pushed is the one the page showed; otherwise it asks again. The deploy and mapping below describe the Plane backend.

- **Deploy:** Plane CE via docker compose on Colima (this host), Phase-1 workstream W0.
  Version pinned; upgrade is a deliberate act.
- **Mapping:**

| loom concept | Plane object |
|---|---|
| project (per user) | Project |
| roadmap plan | Issue (parent) |
| task contract | Sub-issue |
| wave | Cycle |
| gate status | Workflow state: `Backlog → Scoped → Planned → Implementing → In Review → Approved → Shipped` (+ `Blocked`) |
| escalation | Comment + assignee mention |

- **Contracts in issues:** the pydantic contract JSON travels as a single-line entity-safe token (contracts codec) in the
  issue description; labels carry routing (`profile:code-edit`, `wave:N`). The
  checkpointer remains the execution source of truth — Plane is the *work* source of
  truth; a reconciler detects divergence and fails loud (no silent drift).
- **Approvals:** moving an issue to `Approved` fires a webhook → loom resumes the
  interrupted graph node. The loom UI offers the same transition as a button (both
  paths converge on one resume seam).
- **Client seam:** `plane/client.py` is the ONLY module speaking Plane HTTP;
  `tests/fakes/plane.py` is the ONE fake (V2 doctrine). Pin + record the API version.
- **Webhook health (dark, default-off `PLANE_WEBHOOK_HEALTH_PROBE`):** a read-only probe
  (`loom/plane/webhook_probe.py`) lists the live workspace webhook registration and emits a
  typed `webhook_health_probe_failed` event when the one serving `/webhooks/plane` is
  inactive, mis-pointed vs `PLANE_WEBHOOK_URL`, in a failed delivery state, or absent. No
  Plane writes; inert until an operator enables it.

---

## 7. Cascade graph

The V2 hierarchy is ported intact — VP → PM → Planner → Implementer(profiles) →
Reviewer, wave engine with disjoint-`allowed_files` parallelism, per-wave contract
refinement, escalation budgets, context altitude — with two rewires:

1. Plans/tasks materialize as issues on the configured board at creation time (not only checkpointer
   state); state transitions accompany every gate edge.
2. Escalations post as comments on the configured board instead of Telegram messages; the owner answers them through ESCALATION_ANSWER (default on).

---

## 8. Data model (SQLite + WAL via SQLModel; Postgres-ready)

```
users(id, gh_login, gh_user_id, email, created_ts)
sessions(id, user_id, expires_ts)
secrets(user_id, name, ciphertext, updated_ts)
projects(id, user_id, name, repo_url, plane_project_id, status)
runs(id, project_id, user_id, status, graph_thread_id, created_ts, finished_ts)
quota_ledger(id, user_id, run_id, role, model, in_tokens, out_tokens, cost_est, ts)
mirrors(id, repo_url, path, last_fetch_ts)
worktrees(id, mirror_id, run_id, user_id, path, branch, state, created_ts)
```

---

## 9. API surface (Phase 1, minimal)

```
GET  /auth/github            → OAuth redirect
GET  /auth/callback          → session cookie
GET  /api/me
GET  /api/projects           POST /api/projects        (creates Plane project too)
POST /api/runs               GET  /api/runs/{id}       (status + live SSE)
POST /api/runs/{id}/cancel
POST /webhooks/plane         (HMAC-verified)
GET  /healthz
```

---

## 10. Source mapping (V2 ancestry per component)

| loom module | Origin |
|---|---|
| `core/contracts.py` | port of V2 contract schemas, extended with Plane ids |
| `core/graph.py` | port of V2 graph shape; gates rewired to Plane transitions |
| `core/transports.py` (`run_agent`) | port of `the predecessor's transports.py`; cwd = worktree; per-user env injection/scrub |
| `core/quota.py` | port of V2 quota monitor, keyed by user |
| `workspace/` | **new** (replaces V2 clone logic) |
| `plane/` | **new** (replaces free-text plans + drive queue) |
| `server/`, `auth/` | **new** (replaces listener + Telegram intake) |
| `runner/` | **new** (replaces launchd-singleton listener loop) |
| V2 listener/telegram/pilot/voice | **not ported** (Phase-1 non-goals) |

---

## 11. Repository layout

```
loom/
  loom/            server/ · auth/ · core/ · workspace/ · plane/ · runner/
  tests/           unit (hermetic, fakes only) · integration (live Plane, marked)
  docs/            DESIGN.md · SIMULATION.md · IMPLEMENTATION-PLAN.md · CHANGELOG.md
  deploy/plane/    pinned docker-compose + env template
  .github/workflows/ci.yml   ruff + unit suite + uv sync --frozen
```

---

## 12. Workforce & model assignment

Optimization order: correctness-risk → Fable/interactive; judgment-with-precedent →
opus review; contract-scoped grind → cascade (sonnet); mechanical → cascade (haiku).

| WS | Workstream | Workforce | Model tier | Rationale |
|---|---|---|---|---|
| W0 | Plane deploy (compose, pinned) | **Fable interactive** | — | touches host + secrets; cascade agents must never touch host services |
| W1 | Skeleton: pyproject, config, repository rules file, CI, test harness | **Fable interactive** | fable | sets every downstream convention; highest leverage per line |
| W2 | Workspace manager (mirrors/worktrees/locks) | **Fable interactive**, then red-review | fable + **opus** review | the concurrency-correctness core; hardest failure modes |
| W3a | Plane contract schemas + THE fake | **Fable interactive** | fable | contract design = judgment |
| W3b | Plane client impl + tests against fake | **the predecessor cascade** | sonnet impl / haiku tests | contract-scoped grind once W3a pins the seam |
| W4 | `run_agent` transport port | **the predecessor cascade** | sonnet + opus review | port with sharp edges (env scrub, usage capture) |
| W5 | Auth + sessions + secrets vault | **Fable interactive**, red-review | fable + **opus** review | security-sensitive; no delegation |
| W6 | Runner + per-user quota | **the predecessor cascade** | sonnet | well-seamed after W2/W4 land |
| W7 | Graph wiring (cascade + Plane gates) | design **Fable**; impl cascade | fable design / sonnet impl / opus red-review | highest-order behavior, but precedented by V2 |
| W8 | Minimal UI (login, runs view) | **the predecessor cascade** | sonnet / haiku | precedented by V2 dashboard |
| — | Docs/CHANGELOG upkeep | **the predecessor cascade** | haiku | mechanical |

**Cascade hand-off rule:** W3b/W4/W6/W8 enter the predecessor's drive queue (lane `loom`)
only after W1 merges (tests + conventions exist = contracts have ground truth).
Order: W0/W1 → {W2, W3a, W5} → queue {W3b, W4} → W6 → W7 → W8.

---

## 13. Non-goals (Phase 1)

Telegram/voice surfaces · multi-host execution · per-user billing separation ·
V1/V2 data migration · Plane HA/backup automation · fine-grained RBAC beyond
owner-only projects.

### 13.1 Telegram: decided shape when it eventually lands (2026-08-02)

**loom does NOT get a Telegram surface in Phase 1, and never inherits V2's.**
Approval is an `Approved` transition on the configured board (§6); the loom UI offers
the same action.
Telegram, if it arrives at all, is an **out-of-band notification adapter behind a
seam** — never a second source of truth for approvals, because two approval paths
means two places a gate can be satisfied.

When it does land, three constraints are already decided:

1. **A NEW bot, never V2's.** A bot token is total control of that bot. loom is
   the multi-user, less-hardened system; a compromise here must not hand over
   the cascade-control surface of the orchestrator that builds it.
2. **Per-user DM binding, NEVER a shared group.** A group is a single-tenant
   surface: it would leak every tenant's run activity to everyone in it, which
   contradicts DESIGN principle 2 (shared-nothing between users). Users `/start`
   the bot; loom stores their `chat_id` against their user row and routes
   per-user.
3. **Its own verb namespace.** V2's group already spends the namespace — plain
   text ≥ `MIN_NEED_WORDS` words means "build this", `pilot <msg>` is the private
   side-channel. Sharing a group makes that collision permanent (see below).

**The collision, measured (V2 listener, 2026-08-02).** During loom's build a
reporting agent posts into V2's group under a distinct badge. That direction is
safe — Telegram never returns a bot's own messages via `getUpdates`, so those
posts cannot self-trigger the cascade (verified). The *human* direction is not:
`classify_trigger` maps any plain message of ≥4 words to `need`, which launches a
run. `approve`/`yes` classify as `hint` and are safe; a conversational reply such
as "thanks, that looks good to me" starts a cascade. Build-time mitigation is to
keep group replies to bare approval tokens and converse via `pilot`. The
permanent fix is this section: loom brings its own bot and its own namespace.

---

## 14. Open questions (proposed defaults in parentheses)

1. Plane accounts ↔ loom accounts mapping (match by email; loom-UI approval works
   regardless).
2. Worktree venv strategy — per-worktree `uv sync` vs shared cache (uv's global cache
   already dedupes; measure in W2).
3. Postgres cutover trigger (defer until >1 host or >5 users).

---

## 15. Failure taxonomy & data flywheel (E2 design input; doctrine from V2, 2026-08-02)

**Failure taxonomy.** Every failure path in loom is classified with a matching
disposition — an unclassified terminal failure is a design defect.

**The REPAIR state (amendment 2026-08-04, operator doctrine — the P19 hard lesson):**
repair is a first-class node of the wave state machine, not an exception path. A
gate failure classified LOCALLY REPAIRABLE (lint, format, convention, small
targeted-test break) transitions verify → REPAIR → re-verify: deterministic
auto-fix first (pinned tooling, zero tokens), then bounded iterations feeding the
exact failure output to the SAME builder session while it is hot. Blocked/parked is
the exhaustion outcome only, and carries the final evidence. Implementation: B52.

Classes and dispositions:

| Class | Examples | Disposition |
|---|---|---|
| transient | network blip, 5xx, overloaded | bounded short retry at the seam (exists in `run_agent`) |
| resource | substrate session limit (E13), origin down, OAuth expiry (E12), quota (E10) | pause, never fail: checkpoint kept, `PL: Blocked` with reason + resume-at (parsed when the resource states it, else cheap probe / launch-as-probe on cooldown); per-class fleet hold in the runner |
| environment | tool absent in workspace (E14), provisioning gap | repair → retry once → `PL: Blocked` with exact remediation + operator options; NEVER a work failure |
| work | tests red, drift, contract breach | gate refusal / review verdict / diagnosis — the only class cascade agents escalate |

Resume control for resource/environment classes is held by the ORCHESTRATOR
(runner/reconciler — deterministic, always alive) with the OPERATOR as escalation
target via Plane; never by cascade agents, which are unreachable by construction when
the substrate is down. E2's graph must wire `transition_allowed` into these Blocked
transitions (carried from CHANGELOG deferred list).

**Data flywheel (ported doctrine, not yet implemented).** V2's improvement loop —
typed failure records, an events ledger, per-repo memory, nightly retro aggregation —
has no loom counterpart yet. Capture must start when the streams originate, not
retrofit: the events ledger + typed failure records (work-class only, per the taxonomy)
land WITH E2; retro aggregation is a small post-E3 workstream (W9). You cannot retro
data you never recorded.
