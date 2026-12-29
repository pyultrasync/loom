# loom — Simulation (Phase 2)

Every flow walked with concrete state changes. State notation: `DB:` loom SQLite,
`PL:` Plane, `GIT:` mirrors/worktrees, `LG:` LangGraph checkpointer.

## S1 — Happy path: login → project → run → ship

| Step | Action | State changes |
|---|---|---|
| 1 | User hits `/auth/github`, completes OAuth | `DB: users+1, sessions+1`; cookie set |
| 2 | `POST /api/projects {name, repo_url}` | `DB: projects+1`; `PL: Project created` (client seam); custom states installed |
| 3 | `POST /api/runs {project, need}` | `DB: runs+1 (status=running)`; runner spawns `setsid` group; `LG: thread created` |
| 4 | VP node runs (`run_agent`, cwd=throwaway worktree) | `PL: N parent issues (state=Scoped)` with contract JSON blocks; `DB: quota_ledger+1` |
| 5 | PM composes wave 1 (2 disjoint plans) | `PL: issues → Planned`, cycle "wave-1" created, issues added |
| 6 | Workspace: mirror ensure + 2 worktrees | `GIT: mirrors/<repo>.git` fetched under flock; `work/<u>/<run>/<slug-a>`,`<slug-b>` on `impl/<slug>` branches; `DB: mirrors+1, worktrees+2 (state=leased)` |
| 7 | Implementers run in parallel | `PL: issues → Implementing`; commits on each branch (lock-free); `DB: quota_ledger+=` per call |
| 8 | Wave join → Reviewer (chunked diffs) | `PL: issues → In Review`, drift report as comment |
| 9 | PM refines remaining contracts | `PL: descriptions updated` (contract JSON v2) |
| 10 | Ship gate: `interrupt()` | `LG: paused`; `PL: issue → In Review` w/ approval request comment; `DB: runs.status=awaiting_approval` |
| 11 | User moves issue → `Approved` in Plane | webhook → HMAC ok → resume; `LG: resumes` |
| 12 | Push + PR + merge (user's token, under mirror flock) | `GIT: branch pushed`; PR merged; `PL: issue → Shipped` |
| 13 | Worktrees removed, leases closed | `GIT: worktree remove + prune`; `DB: worktrees.state=closed`; `runs.status=done` |

## S2 — Edge cases

| # | Scenario | Expected behavior |
|---|---|---|
| E1 | VP returns 0 plans | run completes clean, no Plane issues, no worktrees; status=done, note "empty roadmap" |
| E2 | Two plans' `allowed_files` overlap | deterministic set intersection → forced serial (same wave, sequenced); never parallel |
| E3 | Mirror absent on first run | ensure-mirror creates bare clone under flock; subsequent runs fetch only |
| E4 | Dangling worktree (crashed run) | doctor finds lease with dead run → `git worktree remove --force` + prune + lease closed; never touches live leases |
| E5 | Duplicate webhook delivery | idempotency key (event id) in DB; second delivery no-ops with 200 |
| E6 | Webhook for unknown issue/run | 200 + loud structured log; no state change (fail-loud, not fail-silent) |
| E7 | Malformed contract JSON in issue description | reconciler marks run Blocked, `PL: issue → Blocked` + comment; never guesses |
| E8 | User's token lacks push permission | push fails → gate fails → `PL: Blocked` + comment with remedy; run pauses (not dead) |
| E9 | Plane API down mid-run | client retries (injectable backoff, max N) → then Blocked; execution state intact in LG |
| E10 | Quota soft-limit hit mid-wave | runner pauses new agent spawns; run status=quota_paused; resumes next window |
| E11 | `SHIP_APPROVAL=auto` | step 10–11 skipped; gate passes straight through (still logged) |
| E12 | OAuth token expired mid-run | resource-class pause (refresh DEFERRED — see CHANGELOG deferred list): `PL: Blocked` with re-auth remedy comment, DB `resource_paused`; resume via probe after operator re-auth |
| E13 | CLI substrate session/usage limit mid-run (captured V2 sample: "You've hit your session limit · resets 10:20am (America/Toronto)", run loom-5c715646) | RESOURCE class, never a failure: run pauses at checkpoint; `PL: issue → Blocked` with reason + parsed resume-at (cooldown fallback when unparseable); runner holds new spawns fleet-wide; resumes via reconciler when reset passes / probe succeeds. No failure record |
| E14 | Required tool absent from workspace env (captured V2 sample: bare `ruff` FileNotFoundError, run loom-d6ea9c9d) | ENVIRONMENT class, never blamed on the work: repair (provision/resolve exact venv path) → retry once → else `PL: issue → Blocked` with exact remediation command + operator options (retry/skip/instructions). Never quarantine the plan |

## S3 — Error recovery

| # | Scenario | Expected behavior |
|---|---|---|
| R1 | Server restart mid-run | LG checkpointer: run resumes at last node; leases intact; doctor validates worktrees on boot |
| R2 | Run cancel (`POST /runs/{id}/cancel`) | kill process group; worktrees removed; leases closed; `PL: issues → Blocked` w/ "cancelled" |
| R3 | Mirror flock timeout (>T) | fail loud (MirrorLockTimeout); never proceed lock-less. Lock deadline exceeds the git-command timeout; retries are the caller's decision, not the lock's |
| R4 | Crash between Plane write and LG checkpoint | reconciler compares `PL` state vs `LG` state on resume → divergence = Blocked + loud report (no silent repair) |

## S4 — Concurrency

| # | Scenario | Expected behavior |
|---|---|---|
| C1 | Two users, runs on same repo | two PER-USER mirrors (tenancy principle 2): no shared refs/hooks/objects between users; within one user's mirror, fetch/push serialized by flock and commits interleave safely (content-addressed objects, per-branch refs) |
| C2 | Same user, two concurrent runs | per-user cap enforced first (default 1 → second queues), then global cap |
| C3 | gc racing commits | impossible by construction: `gc.auto=0`; maintenance only under flock at idle |
| C4 | Two webhooks racing to resume one run | DB row-lock single-writer on resume; loser no-ops |
| C5 | Worktree add racing fetch on one mirror | both under mirror flock — serialized by definition |

## Test matrix (scenario → test)

Every S/E/R/C row above maps 1:1 to a test in Phase 3; matrix IDs are stable
(`T-S1-…`, `T-E4`, `T-C1`, …) and cited in test docstrings.
