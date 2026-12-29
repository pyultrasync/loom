# Context Altitude — B23 build spec (2026-08-07, operator-prioritized token lever)

Per-role DETERMINISTIC context builders with hard character budgets. Ancestry:
the predecessor context.py (port the pattern, not the code). Goal per the P33
scorecard: input+output tokens per ship fall at CONSTANT quarantine/repair
rate. The PM is the primary target (58% of ledger spend).

## 1. The altitude table (hard budgets, env-registry same-change)

| role        | sees                                                        | budget (chars) |
|-------------|-------------------------------------------------------------|----------------|
| vp          | need + repo file tree (names only) + BACKLOG row refs       | 6,000          |
| pm          | need + STRUCTURAL digest (signatures/docstrings of touched  | 12,000         |
|             | modules, no bodies) + contract schema + TRAPS block         |                |
| planner     | contract + scope bundle: full text of allowed_files ONLY,   | 24,000         |
|             | anchor windows (±40 lines) for referenced symbols elsewhere |                |
| implementer | current task + its files' anchor windows (±40 lines) +      | 20,000         |
|             | contract acceptance + TRAPS                                 |                |
| reviewer    | diff + contract + claims list (never the builder's context) | 16,000         |

Budgets are knobs: CTX_BUDGET_<ROLE> (defaults above). Overflow rule:
DETERMINISTIC truncation with a visible marker line stating what was cut
(never silent), preferring to drop bodies before signatures, comments before
code, oldest before newest.

## 2. Build slices (cascade, in order)

- S1 `ctx-builders`: loom/context.py — pure functions per role
  (build_vp_context(...), build_pm_context(...), ...) taking explicit inputs
  (workspace path, need, contract, task), returning {text, truncated: bool,
  dropped: [what]}; structural digest = ast-based signatures+docstrings
  (python) with a captured-shape fallback to head-of-file for non-python.
  Hermetic tests: budget enforcement, marker on overflow, digest correctness
  on a fixture module, determinism (same input → same text).
- S2 `ctx-wiring`: each wave role's prompt assembly calls its builder instead
  of ad-hoc context; role prompts otherwise unchanged; every call ledgers
  input_chars so the scorecard can attribute the cut. FakeAgent tests per the
  b27 precedent; full CI green.

## 3. Measurement

Each role's wiring marks a new P33 metric generation. Success: tokens/ship
falls ≥20% at constant quarantine rate over the grace period; regression:
revert wiring per role (builders stay — they are pure and harmless unwired).
