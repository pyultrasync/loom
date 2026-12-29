"""Write the record of one evaluation round from its manifest and loom's stored records.

`python -m loom.plan round-record MANIFEST` writes record.md beside the manifest that
loom.eval_round left. The criteria and the allowance are read from docs/EVALUATION.md. A
verdict is met or not met only when an event or a database row shows it, and cites it;
everything else reads "not determinable". The event ledger and the database are only read.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlmodel import Session, col, select

from loom.config import config
from loom.core.events import (
    EventLedger,
    event_escalation_answered,
    event_merge_policy_approval_recorded,
    event_planning_usage_record_failed,
    event_program_completion_battery_failed,
    event_program_completion_battery_no_battery,
    event_program_completion_battery_red,
    event_program_completion_proof_written,
    event_run_approval_board_recorded,
    event_run_owner_cancelled,
    event_run_owner_resumed,
    event_ship_zero_checks_grace_expired,
)
from loom.eval_round import _ROOT, RoundManifest, RoundProgram, brief_refs
from loom.ledger_summary import RUN_FAILURE_KIND
from loom.plan.contracts import ProgramBrief
from loom.plan.edges import ProgramHoldRelease, list_hold_releases, list_program_issue_ids
from loom.plan.program_run import FinalState, _latest_runs
from loom.storage import QuotaLedger, Run, RunStatus

MET, NOT_MET, UNKNOWN = "met", "not met", "not determinable"
_UNPROVEN_KINDS = (
    event_program_completion_battery_red, event_program_completion_battery_failed,
    event_program_completion_battery_no_battery)
_HAND_TOUCH_KINDS = (
    event_escalation_answered, event_merge_policy_approval_recorded,
    event_run_approval_board_recorded, event_run_owner_cancelled, event_run_owner_resumed)


@dataclass(frozen=True)
class _Evidence:
    """Everything stored about one program of the round."""

    program: RoundProgram
    use_cases: int
    events: list[dict[str, Any]]  # this program's events, in ledger order
    issues: list[str]
    latest: dict[str, Run]  # issue id -> its newest run
    releases: list[ProgramHoldRelease]
    usage: list[QuotaLedger]

    def last(self, *kinds: str) -> dict[str, Any] | None:
        return next((e for e in reversed(self.events) if e["kind"] in kinds), None)


def _cite(event: dict[str, Any]) -> str:
    at = datetime.fromtimestamp(event["ts"], UTC).isoformat(timespec="seconds")
    return f"event {event['kind']} run_id={event['run_id']} at {at}"


def _cite_run(run: Run) -> str:
    return (f"row runs run_id={run.run_id} status={run.status.value} "
            f"delivery_ref={run.delivery_ref or '(empty)'}")


def _proof(ev: _Evidence) -> tuple[str, str]:
    event = ev.last(event_program_completion_proof_written, *_UNPROVEN_KINDS)
    if event is None:
        return UNKNOWN, "no completion event is recorded"
    met = event["kind"] == event_program_completion_proof_written
    return MET if met else NOT_MET, _cite(event)


def _scenarios(ev: _Evidence) -> tuple[str, str]:
    event = ev.last(event_program_completion_proof_written, event_program_completion_battery_red)
    if event is None:
        return UNKNOWN, "no battery result event is recorded"
    detail = event["detail"]
    if event["kind"] == event_program_completion_battery_red:
        return NOT_MET, f"{_cite(event)}: red {', '.join(detail['red'])}"
    counts = f"{detail['green']} of {detail['total']} scenarios green"
    if detail["total"] < ev.use_cases:
        return UNKNOWN, f"{counts}, but the brief has {ev.use_cases} use cases"
    return MET, f"{_cite(event)}: {counts}"


def _merged(ev: _Evidence) -> tuple[str, str]:
    """runs.delivery_ref is written only after the CI wait passed and the PR merged; a wait
    that passed because no check ever registered leaves the grace-expired event."""
    run_ids = {run.run_id for run in ev.latest.values()}
    unchecked = [e for e in ev.events if e["run_id"] in run_ids
                 and e["kind"] == event_ship_zero_checks_grace_expired]
    if unchecked:
        return NOT_MET, f"{_cite(unchecked[-1])}: no CI check registered"
    ended = [run for run in ev.latest.values() if not run.delivery_ref
             and run.status in (RunStatus.failed, RunStatus.cancelled)]
    if ended:
        return NOT_MET, "; ".join(map(_cite_run, ended))
    merged = [run for run in ev.latest.values() if run.delivery_ref]
    if ev.issues and {run.plane_issue_id for run in merged} >= set(ev.issues):
        return MET, "; ".join(map(_cite_run, merged))
    return UNKNOWN, f"{len(merged)} of {len(ev.issues)} issues have a recorded merged PR"


def _hand_touches(ev: _Evidence) -> tuple[str, str]:
    touches = [_cite(e) for e in ev.events if e["kind"] in _HAND_TOUCH_KINDS]
    touches += [f"row program_hold_releases id={r.id} program_id={r.program_id}"
                for r in ev.releases]
    if touches:
        return NOT_MET, "; ".join(touches)
    return UNKNOWN, "no hand touch is recorded, and no record shows there was none"


# Every pass criterion of docs/EVALUATION.md, word for word.
JUDGES: dict[str, Callable[[_Evidence], tuple[str, str]]] = {
    "The program reaches its completion proof.": _proof,
    "Every use-case scenario from the brief is green in the battery.": _scenarios,
    "The PR merges with CI green.": _merged,
    "Zero hand touches after planning.": _hand_touches,
}


def doc_bullets(text: str, heading: str) -> list[str]:
    """The `- ` lines between the exact heading line and the next heading."""
    lines = text.splitlines()
    bullets = []
    for line in lines[lines.index(heading) + 1:]:
        if line.startswith("#"):
            break
        if line.startswith("- "):
            bullets.append(line[2:])
    return bullets


def allowance(text: str) -> tuple[int | None, int | None, int | None]:
    """(tokens per program, tokens per round, seconds per round); None = not stated."""
    found: dict[str, int] = {}
    for bullet in doc_bullets(text, "## 4. Allowance per round"):
        for unit in (" CLI tokens per program", " CLI tokens per round", "h per round"):
            head, matched, _ = bullet.partition(unit)
            number = head.removeprefix("a wall-clock cap of ").replace(",", "")
            if matched and number.isdecimal():
                found[unit] = int(number)
    hours = found.get("h per round")
    return (found.get(" CLI tokens per program"), found.get(" CLI tokens per round"),
            None if hours is None else hours * 3600)


def _seconds(started_at: str, ended_at: str) -> int | None:
    try:
        return int((datetime.fromisoformat(ended_at)
                    - datetime.fromisoformat(started_at)).total_seconds())
    except ValueError:
        return None


def _tokens(evidence: Iterable[_Evidence]) -> tuple[int | None, bool]:
    """(recorded input + output tokens, total is partial); None = no usage row at all."""
    evidence = list(evidence)
    rows = [row for ev in evidence for row in ev.usage]
    partial = any(not ev.usage or ev.last(event_planning_usage_record_failed)
                  for ev in evidence)
    return (sum(r.input_tokens + r.output_tokens for r in rows) if rows else None), partial


def _against(value: int | None, allowed: int | None, scope: str, partial: bool,
             show: Callable[[int], str]) -> str:
    if value is None:
        return UNKNOWN
    text = show(value) + (" (partial: not everything was recorded)" if partial else "")
    if allowed is None:
        return f"{text}; allowance {UNKNOWN}"
    result = "exceeded" if value > allowed else UNKNOWN if partial else "within"
    return f"{text} of {show(allowed)} allowed per {scope}: {result}"


def _duration(seconds: int) -> str:
    return str(timedelta(seconds=seconds))


def _count(tokens: int) -> str:
    return f"{tokens:,}"


def _cache_line(rows: list[QuotaLedger]) -> str:
    """Cache figures are None on a row whose reply did not report them, never zero."""
    parts = []
    for label, name in (("read", "cache_read_input_tokens"),
                        ("written", "cache_creation_input_tokens")):
        known = [v for row in rows if (v := getattr(row, name)) is not None]
        parts.append(f"{label} {UNKNOWN}" if not known else f"{label} {sum(known):,}" + (
            "" if len(known) == len(rows)
            else f" (partial: {len(known)} of {len(rows)} calls reported it)"))
    return ", ".join(parts)


def _stop_lines(ev: _Evidence) -> list[str]:
    if ev.program.final_state is FinalState.finished:
        return []
    failure = ev.last(RUN_FAILURE_KIND)
    if not ev.program.program_id:
        stage = "planning (manifest: no program was saved)"
    elif failure is not None:
        stage = f"{failure['detail']['stage']} [{_cite(failure)}]"
    else:
        stage = UNKNOWN
    return [f"- stopped at: {stage}",
            f"- recorded reason: {' '.join(ev.program.reason.split()) or UNKNOWN}"]


def _load(session: Session, program: RoundProgram, round_dir: Path,
          events: list[dict[str, Any]]) -> _Evidence:
    pid = program.program_id
    runs = session.exec(select(Run).where(Run.program_id == pid)).all() if pid else []
    # Planning rows and events are keyed by the program name, build ones by run or program id.
    keys = {program.program, pid, *(run.run_id for run in runs)} - {""}
    brief = ProgramBrief.model_validate_json(
        (round_dir / f"{program.program}.json").read_text(encoding="utf-8"))
    return _Evidence(
        program=program, use_cases=len(brief.use_cases),
        events=[e for e in events if e["run_id"] in keys],
        issues=list_program_issue_ids(session, pid) if pid else [],
        latest=_latest_runs(session, pid) if pid else {},
        releases=list_hold_releases(session, pid) if pid else [],
        usage=list(session.exec(select(QuotaLedger).where(col(QuotaLedger.run_id).in_(keys)))))


def write_round_record(engine: Any, manifest_path: Path) -> Path:
    """Write record.md beside the manifest and return its path."""
    manifest = RoundManifest.model_validate_json(manifest_path.read_text(encoding="utf-8"))
    doc = (_ROOT / "docs" / "EVALUATION.md").read_text(encoding="utf-8")
    per_program, per_round, round_seconds = allowance(doc)
    ledger = Path(config().graph_checkpoint_path).parent / "events.jsonl"
    # Older events are moved to the archive by loom.core.gc.
    events = [e for path in (ledger.with_name("events-archive.jsonl"), ledger)
              for e in EventLedger(path).read()]
    with Session(engine) as session:
        evidence = [_load(session, p, manifest_path.parent, events) for p in manifest.programs]

        recorded = {p.program for p in manifest.programs}
        missing = [Path(ref).stem for ref in brief_refs(doc)
                   if f"{Path(ref).stem}-{manifest.round}" not in recorded]
        total, partial = _tokens(evidence)
        wall = _seconds(manifest.programs[0].started_at, manifest.programs[-1].ended_at
                        ) if manifest.programs else None
        lines = [
            f"# Evaluation round {manifest.round}: record", "",
            f"- manifest: {manifest_path}",
            f"- repo: {manifest.repo}",
            f"- event ledger: {ledger}{'' if ledger.exists() else ' (absent: no events read)'}",
            "- wall clock: " + _against(wall, round_seconds, "round", bool(missing), _duration),
            "- recorded tokens: " + _against(
                total, per_round, "round", partial or bool(missing), _count),
        ]
        if missing:
            lines.append(f"- briefs with no entry in the manifest: {', '.join(missing)}")
        for ev in evidence:
            p = ev.program
            wall = _seconds(p.started_at, p.ended_at)
            tokens, partial = _tokens([ev])
            lines += [
                "", f"## {p.program}", "",
                f"- program id: {p.program_id or 'none saved'}",
                f"- final state: {p.final_state.value}", *_stop_lines(ev),
                "- wall clock: " + (UNKNOWN if wall is None else _duration(wall))
                + " (the allowance is per round, see above)",
                "- recorded tokens: " + _against(tokens, per_program, "program", partial, _count),
                f"- cache input, not in the total: {_cache_line(ev.usage)}", "",
                "Pass criteria:", ""]
            stem = p.program.removesuffix(f"-{manifest.round}")
            for criterion in doc_bullets(doc, f"### {stem}"):
                verdict, why = JUDGES[criterion](ev)
                lines.append(f"- {criterion} **{verdict}** [{why}]")
            lines += ["", "Not a pass criterion:", "",
                      f"- Red-first. **{UNKNOWN}** [no event or database row records it]"]
    path = manifest_path.with_name("record.md")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path
