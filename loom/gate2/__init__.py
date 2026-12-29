"""loom.gate2 — Layer 2 independent second gate (docs/SECOND-GATE-SPEC.md §2).

A SEPARATE process with deliberately duplicated, minimal, stdlib-only logic that
shares ZERO code with ``loom.core`` and never imports ``loom.config``: a bug or a
compromise in the model-driven pipeline cannot disable this ship-boundary check
(§0 invariant — a reviewer can be persuaded, a diff cannot). All configuration is
read from ``os.environ`` directly; the guard test in tests/test_gate2.py pins the
independence by walking every module's imports.

Entry point: ``python -m loom.gate2 <workspace> <contract-json-path>``.

Typed exit codes (documented here, pinned by tests/test_gate2.py):
  0  PASS
  3  BOUNDARY — a changed or untracked file is forbidden, or lies outside
     ``allowed_files``; ALSO every fail-closed path (unreadable/invalid contract,
     git failure, unparseable diff) — a gate that cannot see blocks.
  4  PROMISED_TEST_MISSING — a contract-named test file is absent or empty.
  5  RUNAWAY — ``git diff --numstat`` total exceeds ``GATE2_CEILING_LINES``.
"""

from __future__ import annotations

EXIT_PASS = 0
EXIT_BOUNDARY = 3
EXIT_PROMISED_TEST_MISSING = 4
EXIT_RUNAWAY = 5
