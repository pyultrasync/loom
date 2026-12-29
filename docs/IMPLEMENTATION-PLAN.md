# loom — Implementation Plan (Phases 3–5)

Test spec (Phase 3), phased plan with milestones (Phase 4), risk table (Phase 5).
Workforce/model per workstream: DESIGN.md §12. Matrix IDs: SIMULATION.md.

## Test spec (Phase 3)

All unit tests are hermetic (`@pytest.mark.unit`): real git in tmpdirs, fake Plane,
fake OAuth provider, fake CLI transport, injectable sleeps. Integration tests
(`@pytest.mark.integration`) need the live local Plane and are excluded from CI.

| Test file | Covers (matrix IDs) | Kind |
|---|---|---|
| `tests/test_config.py` | env defaults, `.env` override doctrine | unit |
| `tests/test_contracts.py` | contract schemas round-trip, malformed JSON → E7 | unit |
| `tests/test_workspace_mirror.py` | E3, R3, C3, C5 — ensure/fetch/flock/gc-off | unit |
| `tests/test_workspace_worktree.py` | S1-6, E4, C1, C2 — leases, doctor, parallel adds | unit |
| `tests/test_auth.py` | S1-1 — fake provider flow, session expiry | unit |
| `tests/test_vault.py` | secrets round-trip, scrub-from-agent-env | unit |
| `tests/test_plane_client.py` | S1-2/4/5, E5, E6, E9 — against THE fake | unit |
| `tests/test_plane_fake.py` | the fake itself honors recorded API shapes | unit |
| `tests/test_runner.py` | S1-3, R2, C2, E10 — process groups, caps, quota | unit |
| `tests/test_runner_integration.py` | C4 (claim), E10 cross-process, R2 teardown — reap-then-claim, DB ledger adapter, holds (GRAPH-SPEC §5.3/§6.2) | unit |
| `tests/test_graph_gates.py` | S1-10/11, E1, E2, E8, E11, E12/E13 (resource pauses), escalation round-trip | unit |
| `tests/test_webhooks.py` | E5, E6, C4 — HMAC, idempotency, single-writer | unit |
| `tests/test_reconciler.py` | R1, R4 — boot disposition, divergence→Blocked, deferred mirrors, consumed approvals (GRAPH-SPEC §7) | unit |
| `tests/integration/test_plane_live.py` | client vs real local Plane (pinned) | integration |

## Phased plan (Phase 4)

### Phase A — Foundation (W0 + W1) · Fable interactive
- `deploy/plane/`: pinned Plane CE compose + env template; bring-up runbook.
- Skeleton: `pyproject.toml` (py3.13, uv), `loom/` package with `config.py`
  (env-overridable dataclass, V2 pattern), `core/contracts.py` (first schemas),
  the repository rules file (hard rules ported + worktree/Plane doctrine), CI workflow
  (ruff + unit + `uv sync --frozen`), test harness + fakes layout.
- **Milestone A:** CI green; `test_config` + `test_contracts` pass; Plane reachable
  at `http://localhost:8091` with API token minted; fresh clone passes
  `pytest --collect-only`.

### Phase B — Workspace manager (W2) · Fable + opus red-review
- `workspace/mirrors.py` (ensure, fetch, flock ctx-manager, `gc.auto=0`,
  maintenance), `workspace/worktrees.py` (add/remove, leases, doctor),
  `workspace/isolation.py` (`ISOLATION=worktree|clone` dispatch).
- **Milestone B:** `test_workspace_*` green incl. parallel-stress (C1/C5 via
  threads on tmpdir repos); red-review verdict clean.

### Phase C — Contracts + Auth (W3a + W5) · Fable + opus red-review
- `plane/schemas.py` + `tests/fakes/plane.py` (THE fake, recorded shapes),
  `plane/mapping.py` (issue↔contract, states, labels).
- `auth/provider.py` (protocol + GitHub impl + fake), `server/sessions.py`,
  `auth/vault.py` (Fernet), `server/app.py` (auth routes, /healthz).
- **Milestone C:** `test_auth`, `test_vault`, `test_plane_fake`, `test_contracts`
  green; red-review of auth/vault clean.

### Phase D — Cascade hand-off (W3b + W4) · the predecessor lane `loom`
- D1 `plane/client.py` impl + `test_plane_client` (sonnet; tests haiku).
- D2 `core/transports.py` port: `run_agent` w/ worktree cwd, per-user env
  inject+scrub, usage capture (sonnet; opus red-review).
- Queue items carry: contract from this doc §, allowed_files, forbidden_files
  (everything outside the named modules), matrix IDs to satisfy.
- **Milestone D:** both PRs merged via cascade gates (verify-scope + red-review);
  integration smoke vs live Plane passes locally.

### Phase E — Runner + Graph + UI (W6 → W7 → W8)
- E1 `runner/` (cascade sonnet): process groups, per-user+global caps, quota
  ledger. Milestone: `test_runner` green.
- E2 `core/graph.py` (Fable designs node/edge spec; cascade sonnet implements;
  opus red-review): VP→PM→Planner→Implementer→Reviewer with Plane-state gates,
  webhooks resume, reconciler — PLUS the failure-taxonomy dispositions (DESIGN §15:
  resource/environment pauses as `Blocked`+resume-at held by runner/reconciler,
  `transition_allowed` wired into the real path) and the flywheel capture streams
  (events ledger + typed work-failure records). Milestone: `test_graph_gates`,
  `test_webhooks` green; one end-to-end dry run with fake transport.
- E3 minimal UI (cascade sonnet/haiku): login, project list, run view w/ SSE.
  Milestone: server serves UI; manual smoke.
- **Milestone E (exit):** full unit suite green; first real run: loom builds a
  trivial change in a sandbox repo end-to-end with a Plane approval.
- W9 (post-E3, cascade haiku/sonnet): retro aggregation over the E2 capture streams
  (V2 `retro.py` ancestry) — reads events + failure records + quota ledger, emits the
  findings report. Deferred deliberately; capture is NOT deferred (lands with E2).

Sequencing: A → B → C → D(D1∥D2) → E1 → E2 → E3. B and C could interleave but are
kept serial: B's lock discipline informs C's runner assumptions.
Backward compat: n/a (greenfield); Plane version pinned from day one.

## Risk table (Phase 5)

| # | Risk | Sev | Likelihood | Mitigation |
|---|---|---|---|---|
| 1 | Shared-mirror corruption under concurrency (the worktree thesis fails) | High | Med→**Low** | flock on all shared-ref ops; `gc.auto=0` + locked idle maintenance; per-agent branches; lease doctor; C1/C3/C5 stress tests gate Phase B; `ISOLATION=clone` one-flip fallback |
| 2 | Secrets leak into agent subprocess envs | High | Med→**Low** | allowlist-based env construction (port V2 scrub, inverted: inject only named vars); vault encrypted at rest; tests assert absence; opus red-review on W5 |
| 3 | Plane API drift breaks the backbone | Med | Med→**Low** | version pinned in compose; ONE client seam; fake recorded from pinned version; reconciler fails loud (R4/E7); integration test vs live instance |
| 4 | Webhook forgery / replay resumes a graph | High | Low | HMAC verification; event-id idempotency (E5); DB single-writer resume (C4) |
| 5 | Cascade builds on unstable seams (D before B/C truly settle) | Med | Med→**Low** | hand-off rule: D enqueued only after Milestones B+C; queue items carry exact contracts + matrix IDs; cascade's own verify-scope + red-review gates |
| 6 | Single-host subscription contention across users | Med | Med | per-user caps + global cap + quota ledgers (E10); documented accepted limitation; `CLAUDE_CONFIG_DIR` seam reserved |
| 7 | SQLite contention (multi-user writes) | Low | Low | WAL mode, short transactions; SQLModel keeps Postgres cutover cheap (design §14.3) |
| 8 | Colima/Plane fragility on this Intel Mac | Low | Med | Plane needed only for integration tests + real runs, never unit CI; compose pinned; healthcheck in doctor |
| 9 | OAuth scope over-grant (users grant repo to loom) | Med | Low | minimal scopes; tokens encrypted; never logged; revocation documented |

No High-severity risk retains ≥Medium likelihood after mitigation. Risks 6 and 8
are accepted (documented limitations), not eliminated.
