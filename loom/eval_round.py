"""Run one evaluation round: every brief of docs/EVALUATION.md, one after the other.

Usage: uv run python -m loom.eval_round ROUND CHECKOUT --user USER_ID

ROUND is the round number and CHECKOUT a sandbox checkout carrying the seed laid by
loom.eval_seed for that round. The round copies of the briefs and manifest.json go to
eval-rounds/r<ROUND>/ beside the graph checkpoint database.

Exit codes: 0 = every program ran and is recorded (whatever its final state),
2 = refused before anything was written, 130 = interrupted.
"""
from __future__ import annotations

import argparse
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from loom.config import config, load_env
from loom.eval_seed import seed_problems
from loom.plan.__main__ import main as plan_main
from loom.plan.contracts import ProgramBrief
from loom.plan.program_run import FinalState, ProgramOutcome
from loom.workspace.git import GitError, run_git

_ROOT = Path(__file__).resolve().parents[1]
_FENCE_OPEN = "```eval-briefs"
_FENCE_CLOSE = "```"


class RoundProgram(BaseModel):
    """One program of the round: how it ended and when it ran."""

    program: str
    program_id: str
    final_state: FinalState
    reason: str
    started_at: str
    ended_at: str


class RoundManifest(BaseModel):
    """The record of one round, rewritten after each program."""

    round: str
    checkout: str
    repo: str
    programs: list[RoundProgram] = Field(default_factory=list)


def brief_refs(text: str) -> list[str]:
    """Return the brief paths listed in the single ``eval-briefs`` fenced block.

    The block is opened by a line whose ``.strip()`` equals the exact info-string
    fence and closed by a bare fence line. Absent or duplicated blocks raise
    ValueError. No regex.
    """
    refs: list[str] = []
    blocks = 0
    inside = False
    for line in text.splitlines():
        stripped = line.strip()
        if not inside:
            if stripped == _FENCE_OPEN:
                inside = True
                blocks += 1
            continue
        if stripped == _FENCE_CLOSE:
            inside = False
            continue
        if stripped:
            refs.append(stripped)
    if blocks == 0:
        raise ValueError(f"no {_FENCE_OPEN} block found")
    if blocks > 1:
        raise ValueError(f"{blocks} {_FENCE_OPEN} blocks found; exactly one is allowed")
    return refs


def _prepare_round(
    round_name: str, checkout: Path, user_id: str,
) -> tuple[RoundManifest, Path, list[tuple[str, Path]]]:
    """Check the sandbox and write the round copies of the briefs. Returns the empty
    manifest, its path and the ordered (program, copy path) list. Every refusal raises
    before the first write."""
    problems = seed_problems(checkout, round_name)
    if problems:
        raise ValueError(
            f"{checkout} does not carry the evaluation seed for {round_name}: "
            f"missing or different: {', '.join(problems)}")
    repo = run_git(["-C", str(checkout), "remote", "get-url", "origin"]).stdout.strip()

    copies: list[tuple[str, ProgramBrief]] = []
    for ref in brief_refs((_ROOT / "docs" / "EVALUATION.md").read_text(encoding="utf-8")):
        brief = ProgramBrief.model_validate_json((_ROOT / ref).read_text(encoding="utf-8"))
        original = brief.config_answers.get("program")
        if not original:
            raise ValueError(f"{ref} names no program in config_answers")
        program = f"{original}-{round_name}"
        copies.append((program, brief.model_copy(update={"config_answers": {
            **brief.config_answers, "program": program, "repo": repo,
            "checkout": str(checkout), "user_id": user_id,
        }})))

    round_dir = Path(config().graph_checkpoint_path).parent / "eval-rounds" / round_name
    if round_dir.exists():
        raise ValueError(f"round {round_name} was already run: {round_dir} exists")
    round_dir.mkdir(parents=True)

    paths: list[tuple[str, Path]] = []
    for program, brief in copies:
        path = round_dir / f"{program}.json"
        path.write_text(brief.model_dump_json(indent=2, exclude_unset=True), encoding="utf-8")
        paths.append((program, path))
    manifest = RoundManifest(round=round_name, checkout=str(checkout), repo=repo)
    return manifest, round_dir / "manifest.json", paths


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def main(argv: list[str] | None = None, **seams: Any) -> int:
    """Entry point. ``seams`` are passed unchanged to every `run-program` call."""
    parser = argparse.ArgumentParser(prog="python -m loom.eval_round")
    parser.add_argument("round", type=int, help="round number, e.g. 10 (round r10)")
    parser.add_argument("checkout", type=Path, help="sandbox checkout seeded for this round")
    parser.add_argument("--user", required=True, help="loom user id that owns the runs")
    args = parser.parse_args(argv)
    load_env()
    try:
        manifest, manifest_path, copies = _prepare_round(
            f"r{args.round}", args.checkout.resolve(), args.user)
    except (OSError, ValueError, GitError) as exc:
        parser.error(str(exc))

    for program, path in copies:
        outcomes: list[tuple[ProgramOutcome, str]] = []
        started_at = _now()
        code = plan_main(
            ["run-program", "--brief", str(path)],
            on_outcome=lambda o, pid, sink=outcomes: sink.append((o, pid)),
            **seams,
        )
        ended_at = _now()
        if not outcomes:
            print(f"round {manifest.round} stopped at {program}; "
                  f"finished programs are in {manifest_path}", file=sys.stderr)
            return code
        outcome, program_id = outcomes[-1]
        manifest.programs.append(RoundProgram(
            program=program, program_id=program_id, final_state=outcome.state,
            reason=outcome.reason, started_at=started_at, ended_at=ended_at))
        manifest_path.write_text(manifest.model_dump_json(indent=2), encoding="utf-8")
    print(manifest_path)
    return 0


if __name__ == "__main__":  # pragma: no cover - module execution wrapper
    raise SystemExit(main())
