# Changelog

## Foundation era

- 2026-08-24: Catalog enforcement — scripts/catalog-doctor.sh deleted; all call sites confirmed clear; catalogd check is now the single catalog enforcement path.

- 2026-08-02: Phase C — Plane contract layer + auth/tenancy (two independent opus
  red-reviews, both BLOCK-then-fixed). W3a: schemas + THE fake pinned to RECORDED
  live v1.4.0 responses (happy path AND error bodies — the fake's 404/409/400 shapes
  are validated against captured files, not invented); gate-state mapping reusing
  Plane's seeded states (no duplicate `Backlog`); transitions as set-membership
  edges. W5: GitHub OAuth behind a pluggable Protocol, CSRF state double-submit,
  Secure/HttpOnly/SameSite cookies, sessions stored as sha256 hashes with
  logout/revoke-all/purge, Fernet vault with (user,name) context binding and an
  entropy floor.
  Notable review catches: contract fence relied on newlines surviving Plane's
  rich-text serializer (would have detonated in Phase D) → single-line base64
  token, delimited both ends, no `html.unescape` (entity-forgery vector);
  identity keyed on `provider_user_id` alone → cross-provider account takeover
  (now `UNIQUE (provider, provider_user_id)`); vault ciphertext relocatable
  between users → context-bound. 80 unit tests.
  **Deferred, tracked:** Fernet key rotation (MultiFernet + key-id) and PBKDF2/scrypt
  derivation; Authlib/PKCE/`redirect_uri` (currently a hand-rolled httpx flow);
  OAuth refresh-token handling (SIMULATION E12); Plane list pagination (no
  list-issues caller yet); `IssueUpdate` null-clearing; gate enforcement is wired
  in Phase E (`transition_allowed` has no production caller until the graph lands).

- 2026-08-02: Phase B — workspace manager (the worktree thesis, red-review hardened).
  Per-user bare mirrors (tenancy: no shared refs/hooks/objects between users — closes
  the cross-tenant RCE channel the opus red-review reproduced), fully pinned git config
  env (global/system/templates + hooksPath/gpgsign per-invocation), self-healing
  ensure_mirror (safety config re-asserted every call), flock with injectable waits and
  a deadline above the git timeout, leases (fsynced atomic JSON; DB-backed store lands
  with the server), two-directional doctor (grace window, orphan sweep, per-lease fault
  boundaries, quarantine), clone-mode parity via leases. Lock tests prove mutual
  exclusion (no-op-detectable) and cross-process conflict. 38 unit tests. Two-round
  opus red-review: round 1 BLOCK (7 findings incl. cross-tenant hooks RCE →
  per-user mirrors), round 2 BLOCK (4 follow-ups incl. torn-lease live-work loss →
  liveness-gated sweep), round 3 PASS. Logged residuals: empty-upstream repos
  re-fetch on every ensure (latency only); agent-env pinning is Phase E1/W6's
  contract (repo-level safety config already binds agent git).

- 2026-08-02: Phase A — pinned Plane CE v1.4.0 deployment (`deploy/plane/`), package
  skeleton (`config`, `core/contracts` with strict Plane fenced-block codec +
  wave-composition rules), hermetic test harness, CI (ruff + unit + frozen sync).
  Design contract, simulation matrix, phased plan + risk table (PRs #1, #2).
