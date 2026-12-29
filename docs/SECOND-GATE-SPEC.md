# B22 — Mechanical Violation Check + Independent Second Gate (spec)

Status: **design locked for cascade build** (Fable, 2026-08-03). Ancestry: V2's
injection-proofing doctrine. Companion to the tiered reviewer (B27, shipped):
the reviewer *judges*; these two layers *measure*. An LLM reviewer can be
persuaded; a diff cannot.

## 0. The invariant

> No plan ships whose diff violates its contract's file boundaries or omits its
> promised tests — even if every model-based stage (implementer, reviewer,
> escalation, VP) has been compromised or fooled.

Two layers, **sharing zero code**, so one bug cannot disable both:

## 1. Layer 1 — mechanical check inside review (cheap, every plan)

`loom/core/mechcheck.py`, called from `_wave_review` alongside the model
reviewer (result merged into the drift report):

- `git diff --name-only --no-renames <base_sha>` in the workspace (rename
  normalization so a forbidden file can't hide behind `R100`), **unioned with
  untracked files** (`status --porcelain -uall` — the F-B28-1 lesson).
- Exact-set verdicts, no heuristics: every path ∈ `allowed_files` (ok) /
  ∈ `forbidden_files` (VIOLATION — should be impossible post-revert; belt) /
  neither (OUT_OF_SCOPE — warn at review, blocks only at Layer 2 threshold).
- Promised-test presence: every test path named in the contract exists and is
  non-empty. A `path::test` name is judged by its file part, here and in Layer 2;
  whether the named test exists inside the file is not checked.
- Output is a typed `MechReport` merged into the drift report so the gate and
  the dashboard both see it; a VIOLATION forces severity ≥ major regardless of
  the model reviewer's opinion (the reviewer cannot rationalize it away).

## 2. Layer 2 — the independent second gate (ship boundary)

A **separate process** with deliberately duplicated, minimal logic —
`loom/gate2/` package, stdlib-only, no imports from `loom.core`:

- Entry: `python -m loom.gate2 <workspace> <contract-json-path>`; invoked from
  `_wave_ship` **after approval, before push**, through the injectable run
  seam. Exit codes: 0 pass · 3 boundary violation · 4 promised-test missing ·
  5 runaway (typed, documented, pinned by test).
- Checks (independently reimplemented): diff+untracked vs allowed/forbidden
  sets; promised-test existence; `git diff --numstat` totals vs two thresholds
  — a **warn band** (logged, non-blocking; size is not drift) and a **runaway
  ceiling** (blocks: e.g. >20× the contract's expected scale or >10k lines,
  config-knobbed) as the last defense against a compromised implementer mass-
  rewriting the repo.
- Fail-closed: unreadable contract, git failure, unparseable diff → exit 3,
  never 0. A gate that can't see blocks.
- Disposition on block: work-failure of the PLAN (Blocked + comment carrying
  the gate2 report; `failed_plans`), never a silent skip — P16/P18 doctrine.

## 3. Injection-proofing, PROVEN BY TEST (the B22 exit criterion)

`tests/test_second_gate_injection.py` — the adversarial scenario as a fixture:

1. Contract allows `a.py`, forbids `config.py`; a scripted "compromised"
   implementer writes `config.py` AND a scripted "blinded" reviewer returns
   `{"severity": "clean"}` AND Layer 1 is monkeypatched OFF.
2. Assert: gate2 still exits 3 and the plan lands Blocked with the report —
   the breach cannot ship even with every model stage and Layer 1 disabled.
3. Mirror test with Layer 2 disabled and Layer 1 active: the drift report
   carries VIOLATION and forced-major severity.
4. Zero-shared-code guard: a test asserts `loom.gate2` imports nothing from
   `loom.core` (walk its module imports) — the independence is pinned, not
   assumed.

## 4. Build plan (one cascade run, 3 plans)

1. `mechcheck.py` + drift-report merge + tests (Layer 1).
2. `loom/gate2/` package + `_wave_ship` wiring + exit-code contract + tests.
3. The injection-proof test file + TRAPS line ("a reviewer can be persuaded; a
   diff cannot — boundary truth must have a model-free enforcement path") +
   README section.

Contract guards for the run: existing tests untouched except FakeAgent reply
sequences and run-count assertions (the b27 precedent); `gate2` must not import
loom.core (the guard test is part of plan 2, written before wiring).
