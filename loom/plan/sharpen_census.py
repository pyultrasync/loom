"""One-shot operator utility: sharpen the CALLER CENSUS instruction in a persisted
Plane issue so the NEXT auto-refire (executor.execute_program reads each
issue.description_html as the run brief, loom/plan/executor.py:165) consumes the
fixed text, not the vacuous function-name-grep-only version. Not imported by
production code (P43 inventory): the operator runs it manually, passing the target
issue UUID resolved from the Plane board (never a hardcoded program-local ordinal).
Idempotent; the board comes from BOARD_BACKEND via loom.board_backend (local or Plane) and stays injectable so the hermetic test drives the fake.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

from loom.board_backend import (
    BOARD_BACKEND_LOCAL,
    BoardBackendRefused,
    build_board,
    resolve_board_backend,
)
from loom.config import config, load_env
from loom.core.events import EventLedger
from loom.plane.client import PlaneClient
from loom.plane.schemas import IssueUpdate
from loom.storage import init_db, make_engine

SHARPEN_CENSUS_RUN_ID = "sharpen-census"

CENSUS_DISCOVERY_MARKER = (
    "must begin with a concrete source-module discovery grep whose output is "
    "recorded in the PR as evidence, before any function-name grep"
)
_SHARPEN_HTML = (
    "<p>CALLER CENSUS - every caller-census instruction "
    + CENSUS_DISCOVERY_MARKER
    + " (e.g. grep -rln over the P&amp;L term family across ai_sema/ to discover "
    "which source modules are in scope).</p>"
)


def sharpen_description(description_html: str) -> str:
    """Pure: prepend the discovery block unless the marker is already present.
    Idempotent by exact-substring test (determinism doctrine), never fuzzy."""
    if CENSUS_DISCOVERY_MARKER in description_html:
        return description_html
    return _SHARPEN_HTML + description_html


def sharpen_issue(client: Any, project_id: str, issue_id: str) -> bool:
    """Fetch the issue, apply sharpen_description, PATCH only when text changed.
    Returns True iff a mutation was sent (False == already sharp)."""
    issue = client.get_issue(project_id, issue_id)
    updated = sharpen_description(issue.description_html)
    if updated == issue.description_html:
        return False
    client.update_issue(project_id, issue_id, IssueUpdate(description_html=updated))
    return True


def main(argv: list[str] | None = None, *, client: Any | None = None) -> int:
    load_env()
    parser = argparse.ArgumentParser(prog="python -m loom.plan.sharpen_census")
    parser.add_argument("--program", default=config().probe_program_id,
                        help="Plane project id (defaults to PROBE_PROGRAM_ID)")
    parser.add_argument("--issue", required=True,
                        help="real Plane issue UUID of the census-bearing issue")
    args = parser.parse_args(argv)
    if not args.program:
        print("no --program and PROBE_PROGRAM_ID unset", file=sys.stderr)
        return 1
    if client is None:
        ledger = EventLedger(Path(config().graph_checkpoint_path).parent / "events.jsonl")
        try:
            backend = resolve_board_backend(config().board_backend, ledger,
                                            run_id=SHARPEN_CENSUS_RUN_ID)
        except BoardBackendRefused as exc:
            print(f"sharpen census refused: {exc}", file=sys.stderr)
            return 1
        engine = None
        if backend == BOARD_BACKEND_LOCAL:
            engine = make_engine(config().database_url)
            init_db(engine)
        client = build_board(backend, engine, plane_factory=PlaneClient)
    changed = sharpen_issue(client, args.program, args.issue)
    print(f"sharpened={changed} program={args.program} issue={args.issue}")
    return 0


if __name__ == "__main__":  # pragma: no cover — module execution wrapper
    raise SystemExit(main())
