# Program Planner + DAG Scheduler — Spec Skeleton (B49)

Operator directive (2026-08-03, global improvement): replace ad-hoc rolling
queueing with plan-first program management. Home: LOOM (the full-lifecycle
product organism); the predecessor remains the adversarial harness that supervises
loom (ECOSYSTEM §6 — this item is the first concrete capability of that end
state). Status: SPEC SKELETON — locked decisions below; open items marked.

## 1. The pipeline (five stages, two are model-driven, one is code)

1. **Interview** (STRONGEST available model, adaptive-interviewer doctrine
   ported from the lab): produce a Program Brief. Config-first elicitation —
   standing questions are answered by a checked-in planning config, never
   re-asked (paid-model policy, budget envelope, risk tier, deadline class,
   open-model policy per P28 qualification state). Escalation to the operator
   ONLY for genuinely novel decisions; every escalated question that recurs
   becomes a new config knob (same funnel discipline as everything else).
2. **Program plan** (strongest model): decompose the brief into issues. Per
   issue: complexity score → **model candidate** from a routing table config
   (mechanical → cheap tier, standard → mid tier, hard/novel/security →
   strongest; open-model tiers enter the table only via P28 gate-parity
   evidence); dependencies (edges); priority; labels; acceptance criteria
   derived from the target repo's CI (existing doctrine); estimate.
   **DAG validation is mechanical**: cycle check + every edge resolvable;
   an unplannable cycle is a planning failure, not a scheduling surprise.
3. **Autonomous plan review**: adversarial pass on the plan itself (red-review
   lenses: claims, dependency completeness, contract-vs-CI, file-boundary
   census per the constructor-census trap). Acceptance is autonomous;
   escalation only per stage-1 rules.
4. **Persist to Plane**: issues with labels, priority, and native issue
   relations (`blocks` / `blocked by`) as the DAG edges; modules group the
   program; sub-issues for slices. Plane is the store of record; the queue
   file becomes derived state.
5. **Scheduler/queuer** — **DETERMINISTIC CODE, NOT A MODEL AGENT** (design
   correction to the directive, determinism doctrine: models plan, code
   schedules): topological order over the relation graph + admission =
   deps-satisfied (DEPS_REQUIRE_SUCCESS semantics) ∧ quota envelope (P5)
   ∧ parallelism cap. Model involvement returns ONLY on failure feedback:
   a failed issue routes through the failure taxonomy — transient → requeue
   (B35), environment → pause/repair, work → bounded re-planning amendment of
   the affected subgraph, never silent.

## 2. Plane capability audit (operator question: "is Plane capable?")

- **Yes, natively (CE data model):** priorities (urgent/high/medium/low),
  arbitrary labels, custom states, issue relations incl. blocks/blocked-by,
  sub-issues (parent), modules (program grouping), cycles (time-boxing),
  estimates. The DAG's data lives entirely in Plane.
- **No, natively:** DAG *visualization* and topological *scheduling* — Plane
  stores edges but does not order or render the graph. Both are ours: the
  scheduler computes the order (stage 5); the dashboard (B12) gains a DAG
  panel rendering the same relation data.
- **B49a VERDICT (2026-08-05, captured live — tests/fixtures/plane_relations_probe.json):
  NOT SUPPORTED.** The pinned CE release returns 404 on every candidate
  issue-relation endpoint shape (issue-relations/, relations/, issue-links/);
  relations exist in the UI but not this release's public REST API. The §2
  fallback decision is therefore LIVE and operator-owned: (a) upgrade the Plane
  pin and re-verify, or (b) loom-owned edges — an edges table in loom's DB as
  the DAG's source of truth, Plane remaining the human board (edges also echoed
  into issue descriptions for visibility). **DECIDED (operator, 2026-08-05, Decision Desk #4): OPTION (b) — loom-owned edges.** The DAG's source of truth is an edges table in loom's database; Plane remains the human board with edges echoed into issue descriptions; the dashboard renders the graph; the deterministic scheduler reads only the loom table. The pin-upgrade path stays parked with the Strategist charter. Original recommendation for the record:
  (b), for determinism and zero dependence on Plane's API surface; the upgrade
  path can be revisited by the Strategist charter when a pin bump is scheduled
  for its own reasons.
- **VERIFY FIRST (task B49a — completed by the verdict above):** the pinned CE release's REST API must expose
  issue-relation CRUD to PlaneClient (UI support ≠ API support). If absent in
  our pinned version: decide upgrade-pin vs. edge storage in issue metadata —
  decision recorded here, not improvised.

## 3. Reuse map (nothing here starts from zero)

| piece | exists as |
|---|---|
| dependency semantics | drive_queue `blocked_by` + DEPS_REQUIRE_SUCCESS knob (live 2026-08-03) |
| interview doctrine | lab skill `adaptive-interviewer` (port, don't import) |
| model tiers | per-role MODEL/EFFORT envs + mechanical tier; routing table generalizes them |
| budget admission | P5 quota envelopes design; B2 redesign feeds the per-run hard stop |
| stuck visibility | B36 held/attention aggregation; B12 dashboard panel |
| plan review lenses | red-review skill + TRAPS doctrine |

## 4. Phasing (each phase cascade-buildable after Fable spec)

B49a Plane relation-API verification + schema mapping → B49b planner
(interview → plan → review → persist) → B49c scheduler code + admission →
B49d dashboard DAG panel — EXPANDED (operator directive 2026-08-05, via pilot) into the CONSOLIDATED DAG VIEW, a first-class dashboard page: (a) one flow diagram (mermaid-style layout, server-rendered from the loom-owned edges table — Decision #4) showing every task node with its relations, order, and priority; (b) a STATUS THEME with an explicit LEGEND — color per status class (queued/running/done/failed/blocked/backlog-not-yet-queued) and hatched/dashed borders for transitional or held states, consistent with the B12 design tokens once extracted; (c) every node CLICKABLE, opening the full item: description/need text, status history, failure evidence, PR links, blockers and dependents; (d) the view spans ALL work states — active queue, registered backlog (not yet queued), and completed (read from the durable events ledger per the B12 history rule, never the swept worklist); (e) glanceability criterion: the operator answers 'what is running, what is next, what is stuck, and why' from this one page without clicking. ready_when: B49a DONE (verdict 2026-08-05, Decision #4 = loom-owned edges); B49b spec next; B49d buildable once the edges table exists.

## 5. AgentSpec — the configurable agent class (B50, operator directive 2026-08-03)

Every model-driven role in this ecosystem — B49's interviewer/planner/plan-
reviewer, P30's warden sweep, and the existing VP/PM/planner/implementer/
reviewer roles — becomes an instance of ONE declarative agent class instead of
hand-wired role code. An AgentSpec is a typed (pydantic, extra="forbid")
configuration record:

- **identity**: name + ledger identity (every call quota-attributed per agent —
  the P25 cost-telemetry precondition falls out of this for free)
- **charter**: the system brief (P30's element charters are charters here)
- **model + effort tier**, and **backend/substrate** per P25/P28:
  subscription-cli | api-billed | qualified open-model endpoint — selectable
  per spec, so the dual/tri-substrate split is configuration, not code
- **tool/permission policy**: what the agent may touch (workspace, network,
  none) — enforced at the run seam, not promised in prose
- **budget**: per-invocation and per-program token/dollar caps with the hard
  stop (hooks into the B2 redesign; an unbudgeted spec is invalid)
- **io contracts**: pydantic input/output schemas — hand-offs stay typed,
  never marker-grepped (hard rule inherited)
- **escalation policy**: what it may ask the operator vs. must answer from
  config (B49 stage-1 discipline, generalized)
- **communication bindings** (added 2026-08-05, operator directive — the predecessor
  P36 event fabric): which scope-tagged event streams this spec SUBSCRIBES to
  (its on-change triggers) and which scopes it may PUBLISH to (normally just the
  triage intake) — declared in the spec, enforced at the dispatch seam; the
  fabric interface is broker-shaped so multi-tenant scale can slot a real broker
  (RabbitMQ already ships in the Plane bundle) behind it without spec changes

**Boundary (design stance):** AgentSpec CONFIGURES the existing single
`run_agent` choke point — it is not a new execution framework, no resident
processes, no agent-to-agent chatter outside typed hand-offs. Specs live in a
declared registry file (cataloged per the resource-declaration invariant,
ECOSYSTEM §5.4) and are themselves elements of the P30 lattice: each spec
carries its doctor (schema validation + budget presence) and charter.
Qualification: a spec's backend/model change goes through the P28 gate-parity
harness before a delivery role adopts it.

## 6. B49b build spec (authored 2026-08-05 — the cascade builds against THIS)

### 6.1 The edges table (Decision #4: loom-owned; build slice 1)

New table `issue_edges` beside `runs` in loom's DB:
`{id, program_id, from_issue_id, to_issue_id, kind: "blocks", created_ts}` —
`from` blocks `to`; unique on (from, to, kind); both ids are Plane issue UUIDs.
Module `loom/plan/edges.py`: typed CRUD (pydantic Edge), `topological_order
(program_id) -> list[list[issue_id]]` (Kahn's algorithm, parallel-safe layers),
`cycle_check(edges) -> list[cycle]` — pure functions over rows, no I/O in the
algorithms. A cycle at insert time raises; the planner catches and re-plans.
Echo rule: on edge insert/delete, the affected Plane issues' descriptions get a
"Blocked by: …" line appended/updated via PlaneClient (best-effort, ledgered on
failure, never blocking).

### 6.2 Typed contracts (build slice 1, same module family)

`loom/plan/contracts.py` (pydantic, extra="forbid"):
- `ProgramBrief {goal, constraints[], config_answers{}, operator_notes[]}`
- `IssueSpec {title, need, complexity: mechanical|standard|hard, model_hint,
  priority, labels[], acceptance[], estimate_pts, scope_tag}`
- `ProgramPlan {brief, issues[IssueSpec], edges[(from_idx,to_idx)], rationale}`
- `PlanReviewVerdict {approved: bool, findings[], amended_plan?}`
Planner/reviewer hand-offs are these objects serialized — never prose markers.

### 6.3 Planning config (config-first elicitation; build slice 2)

`plan-config.yaml` at repo root (cataloged + env-registry cross-noted):
standing answers {paid_models: bool, budget_envelope, risk_tier,
deadline_class, open_model_policy}. The interviewer reads it FIRST and asks
the operator ONLY questions not answered there; every operator answer that
recurs gets a config key proposed via triage (P19 grammar).

### 6.4 The three model stages (build slice 2, as AgentSpec-shaped roles)

1. INTERVIEWER (strongest tier): conversation → `ProgramBrief`. Runs on the
   operator surface (Decision Desk / ops chat), not in a sandbox.
2. PLANNER (strongest tier): `ProgramBrief` → `ProgramPlan`. Prompt embeds:
   TRAPS block, constructor-census rule, the no-whole-repo-lint rule (replaced by
   the CI-matched lint rule when the target's own CI runs a lint command), and CI-
   derived acceptance doctrine. Mechanical validation AFTER: cycle check,
   edge resolvability, every issue has acceptance + scope_tag.
3. PLAN REVIEWER (strongest tier, fresh context): red-review lenses over the
   plan (claims/dependency-completeness/contract-vs-CI/boundary census, PLUS
   the PROCESS-DAG lens per the predecessor ECOSYSTEM invariant 5: any issue that
   defines a mechanism is checked for a self-referential repair path — a
   mechanism depending on itself for its own fix needs an explicit
   operator-rooted bootstrap edge or a redesign) →
   `PlanReviewVerdict`. One bounded amend round back to PLANNER; unresolved →
   operator escalation per config.

### 6.5 Persistence (build slice 3)

Approved plan → Plane: create project-scoped issues (name, description=need +
acceptance, priority, labels) via existing PlaneClient; edges → `issue_edges`;
description echo per 6.1. The drive queue becomes DERIVED: a projection
`loom/plan/projection.py` emits the launch-ready view (queued items whose
blockers are satisfied per topological_order) consumed by the scheduler
(B49c — separate build, NOT this one).

### 6.6 Build slices for the cascade (strict order, each independently green)

- S1 `plan-core`: edges.py + contracts.py + migrations + hermetic tests
  (fixture graphs: chain, diamond, cycle-rejection). No Plane calls.
- S2 `plan-roles`: planning config loader + the three role prompts as
  AgentSpec-shaped definitions + validation pipeline + tests with faked
  model transports (canned ProgramPlan JSON; unparseable → ledgered retry).
- S3 `plan-persist`: PlaneClient issue creation + edge insert + description
  echo + projection; tests against RECORDED PlaneClient fixtures (capture is
  orchestrator-side input per the B49a lesson — fixtures provided in-repo
  BEFORE the slice runs, never captured in-sandbox).
File boundaries per slice enumerated at queue time (constructor-census
discipline). Full CI green per slice.
