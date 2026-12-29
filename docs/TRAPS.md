# TRAPS — confirmed failure classes

One falsifiable line per trap, from VERIFIED review findings and lived incidents
(never speculation). Injected as a bounded block into implementer prompts
(`loom/core/graph.py::_traps_block`) from the WORKSPACE being built, so any repo
carrying this file teaches its own agents. The WHOLE file must stay <=
`_TRAPS_MAX_CHARS` (4000) or the tail is silently dropped;
`tests/test_traps_injection.py::test_traps_file_within_injection_cap` locks it.
Curation: one tight line per trap, cite the finding; when adding, evict the
weakest line to stay under cap.

- planning-greps: a declared discovery/census grep is derived from the target repo's framework vocabulary and declared non-empty; one that can silently match zero is void — block loud. [loom-obs]
- planning-parallelism: an acceptance test reading a file another issue produces forces a blocks edge; cross-issue file deps and parallelism exclude. [loom-obs]
- targeted-path: a targeted test or promised fixture path is created by a same-or-earlier task in the SAME plan; promising a file you never emit quarantines the run. [ui-bus; loom-2c23ff2b]
- parsing: every NEW model-response parse routes through `loom.jsonrepair.extract_balanced_json` before pydantic validation; a bare `model_validate_json` at a fresh seam is the recurring defect. [battery-author]
- committer-identity: a git op that RE-CREATES commits (rebase/cherry-pick/am) needs `-c user.name -c user.email`; fresh servers/CI lack a global identity and exit 128 only there. [loom #74]
- runner-green: local green is NOT runner green; a verdict counts only from the gate's own environment. [2026-08-03 zero-ships]
- lint-changed: lint the files YOU changed before declaring green (never whole-repo `ruff check .`, which fails on pre-existing errors); unused `with ... as x` and unused lambda/handler params (F841/ARG) are a recurring quarantine — prefix with `_`. [loom-cd0d2d3c, b25, b28]
- lint-env: a missing `ruff`/interpreter in the run env is an ENVIRONMENT failure (pause+escalate), never blamed on the work. [loom-d6ea9c9d]
- config-env-pure: readers are env-pure; `.env` loads ONLY at entrypoints and an env knob raise is inert for resumed subprocess children (they inherit the parent environ) — restart or re-read. [loom #48, B2 F3]
- git-untracked: `git diff <base>` NEVER lists untracked files — at a pre-commit gate union with `git status --porcelain --untracked-files=all`. [F-B28-1]
- interpreters: "the workspace's python" via PATH is YOUR python — use the workspace venv explicitly or skip loudly; never fall back to ambient. [F-B28-2]
- cleanup-last: any agent-invoking repair round can re-introduce what an earlier cleanup removed — cleanup/revert passes run LAST before commit. [F-B31-1]
- failure-classing: a failing gate step fails the PLAN with a typed reason and a state transition, never the whole run and never silently. [F-B28-3]
- pydantic-union: union variants are disjoint only with `extra="forbid"`; smart-union silently resolves an ambiguous payload to the leftmost match. [F-B25-1]
- evidence-not-existence: file existence at HEAD is NOT proof a deliverable is done; satisfaction is a typed judgment, never `cat-file -e`. [b25]
- zero-artifact: 'already satisfied'/'no-op'/'nothing to do' is a POSITIVE claim needing EVIDENCE — no diff means artifact gates pass vacuously; run the mapped probe or ledger a typed unverified event. [7d539012]
- constructor-census: adding a field to a shared deps dataclass (GraphDeps) breaks every constructor — default it OR list the full census (`grep -rln 'Class(' tests/`) in allowed_files; editing an un-listed file to fix self-caused breakage is drift. [loom-39f93f05]
- production-assembly: route/page tests exercise the PRODUCTION app assembly (configure_ui/app_from_config); a helper mounting the router itself proves the module works while the real route silently doesn't exist. [loom-bcf3ce9c]
