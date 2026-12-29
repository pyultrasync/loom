# loom — Product Surface

loom is a multi-user, multi-agent delivery orchestrator. It takes a queued unit
of work and drives it through planning, isolated worktree execution, gated
review, and ship — with the configured board (local or Plane) owning work state and the Claude Code
CLI as the execution substrate. This document names each capability loom
genuinely has at HEAD, in plain language, one entry per capability. Every entry
is backed by a machine-checkable anchor (a module plus a symbol). The test
`tests/test_product_surface.py` parses the capability manifest at the end of
this file and fails loud if any named capability is unreachable in the code, or
if these capability headings drift from the manifest.

### Delivery orchestration graph
Assembles the end-to-end delivery state machine — plan, provision, execute,
review, gate, ship — whose edges are gates a failed check cannot cross.

### Multi-node program execution
Runs a multi-node program: launches each ready node and stamps node work-state
as its run terminates.

### Use-case battery authoring
Authors a red-first use-case battery for a target repo and emits the scenario
tests that prove each use case.

### Typed event ledger
Appends and reads typed, append-only run events so every fallback, skip, or
refusal carries a machine-readable reason.

### Fernet-encrypted secret vault
Stores and retrieves per-user tokens encrypted at rest, scoped so no user's
secret crosses a user boundary.

### Per-user run admission and quota
Admits runs under per-user and global concurrency caps and records spend in the
quota ledger.

### Merge-policy tier decision
Derives the merge tier and approval decision from the gate2 evidence bundle.

### Worktree isolation
Adds an isolated git worktree off the shared bare mirror for an agent to work
in, under a lease.

### Fleet drain-and-restart
Runs one drain → restart → verify → resume episode that quiesces admissions
fleet-wide before restarting the substrate to latest.

### Plane work-state client
Talks to Plane — one of the two board backends — creating and transitioning issues
that own each unit of work's state.

### Dashboard and API server
Builds the FastAPI application that serves the live dashboard and run API.

### Typed hand-off contracts
Defines the pydantic-validated contracts every agent hand-off is validated
against, never markers.

### Independent second gate
Runs the Layer-2 second gate independently over a workspace and its contract
before ship.

## Release one decisions (2026-10-20)

The owner made these release-one product decisions on 2026-10-20. They are
settled; do not re-ask them.

- **First user.** The first user is the owner, and only the owner. The
  multi-user design stays in place so more users stay possible later.
- **Plane.** Plane is optional. The configured board owns work state:
  `BOARD_BACKEND=local` (the blank default) keeps it in loom's own database,
  `BOARD_BACKEND=plane` uses Plane. Ship needs the issue's `Approved` transition on
  the configured board, not a Plane transition, unless `SHIP_APPROVAL=auto`.
  loom's own interface is the approval surface and page approval is always on;
  escalation answers (`ESCALATION_ANSWER`) and command-line resume
  (`OWNER_RESUME_BLOCKED`) are switches on by default (an explicit false turns one
  off). To run without Plane, see docs/SETUP.md, section 'Running without Plane'.
- **Release one leaves out:** the Telegram adapter, the MCP layer, AgentSpec,
  crystallization, multi-host, notification adapters, and the audited
  tool-growing gate.
- **Release one keeps:** setup, README, evaluation, cost telemetry, and the
  ship stage owning green.

## Capability manifest (machine-checked — keep in sync with the sections above)

<!-- capability-manifest -->
```json
{
  "capabilities": [
    {"id": "orchestration-graph", "title": "Delivery orchestration graph", "module": "loom.core.graph", "symbol": "build_graph"},
    {"id": "program-execution", "title": "Multi-node program execution", "module": "loom.plan.executor", "symbol": "execute_program"},
    {"id": "battery-authoring", "title": "Use-case battery authoring", "module": "loom.plan.battery_author", "symbol": "run_battery_authoring"},
    {"id": "event-ledger", "title": "Typed event ledger", "module": "loom.core.events", "symbol": "EventLedger"},
    {"id": "secret-vault", "title": "Fernet-encrypted secret vault", "module": "loom.auth.vault", "symbol": "put_secret"},
    {"id": "run-admission", "title": "Per-user run admission and quota", "module": "loom.runner.runner", "symbol": "Runner"},
    {"id": "merge-policy", "title": "Merge-policy tier decision", "module": "loom.ship.merge_policy", "symbol": "decide"},
    {"id": "worktree-isolation", "title": "Worktree isolation", "module": "loom.workspace.worktrees", "symbol": "add_worktree"},
    {"id": "fleet-drain", "title": "Fleet drain-and-restart", "module": "loom.fleet_drain", "symbol": "drain_restart_episode"},
    {"id": "plane-client", "title": "Plane work-state client", "module": "loom.plane.client", "symbol": "PlaneClient"},
    {"id": "dashboard-server", "title": "Dashboard and API server", "module": "loom.server.app", "symbol": "create_app"},
    {"id": "typed-contracts", "title": "Typed hand-off contracts", "module": "loom.core.contracts", "symbol": "PlanContract"},
    {"id": "second-gate", "title": "Independent second gate", "module": "loom.gate2.checks", "symbol": "run"}
  ]
}
```
