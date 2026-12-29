"""``python -m loom.gate2 <workspace> <contract-json-path>`` — the Layer 2 entry
point invoked from _wave_ship (sibling wiring plan) after approval, before push.
Prints the report and exits with the typed code (see loom/gate2/__init__.py)."""

from __future__ import annotations

import os
import sys

from loom.gate2 import EXIT_BOUNDARY, checks


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 2:
        print("usage: python -m loom.gate2 <workspace> <contract-json-path>",
              file=sys.stderr)
        return EXIT_BOUNDARY  # fail-closed on a malformed invocation
    workspace, contract_path = argv
    code, report = checks.run(workspace, contract_path, os.environ)
    print(report)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
