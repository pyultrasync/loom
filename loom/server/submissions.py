"""Program-brief submissions: POST a whole ProgramBrief, plan it in the background, read it back.

Planning IS the command line's own `python -m loom.plan run` (loom.plan.__main__.main): same
validation, battery authoring, planner, reviewer and board save, so a program planned here meets
the same second gate. This module only checks the request, records the submission and its end.
"""

from __future__ import annotations

import contextlib
import sys
import tempfile
import threading
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy import update
from sqlmodel import Session as DBSession
from sqlmodel import select

from loom.config import config
from loom.core.events import EventLedger, event_brief_submission_settled
from loom.core.failures import classify_failure_with_rule
from loom.plan.contracts import ProgramBrief
from loom.server.sessions import SESSION_COOKIE, resolve_session
from loom.storage import BriefSubmission, SubmissionStatus
from loom.ui.render import render
from loom.ui.status_age import format_status_age

SUBMISSIONS_PATH = "/api/submissions"
SUBMISSIONS_PAGE_PATH = "/ui/submissions"
_LOGIN = "/auth/github"
INTERRUPTED_REASON = "planning was interrupted by a server restart; submit the brief again"

# One submission plans at a time: redirect_stderr swaps the process-wide sys.stderr.
_PLANNING_LOCK = threading.Lock()


def _start_thread(job: Callable[[], None]) -> None:
    threading.Thread(target=job, name="brief-submission", daemon=True).start()


def _checked_brief(body: bytes, user_id: str) -> ProgramBrief:
    """The submitted brief with the submitter stamped as config_answers['user_id'].
    ValueError (pydantic's ValidationError is one) == the request is refused."""
    from loom.plan.execute_bindings import resolve_repo

    brief = ProgramBrief.model_validate_json(body)
    if not brief.goal.strip():
        raise ValueError("goal is empty")
    resolve_repo(brief.config_answers)
    # Both become path segments under battery/, and here they arrive over HTTP.
    names = [("config_answers.program", brief.config_answers.get("program"))]
    names += [(f"use_cases[{i}].id", uc.id) for i, uc in enumerate(brief.use_cases)]
    for field, name in names:
        if (not isinstance(name, str) or not name.strip() or name in {".", ".."}
                or any(c in name for c in "/\\\0")):
            raise ValueError(f"{field} must be a non-empty plain name without path separators")
    if brief.config_answers.get("user_id") not in (None, "", user_id):
        raise ValueError("config_answers.user_id names another user")
    return brief.model_copy(
        update={"config_answers": {**brief.config_answers, "user_id": user_id}})


def _settle(engine, submission_id: str, status: SubmissionStatus, *, now: Callable[[], float],
            reason: str = "", program_id: str = "", **detail: Any) -> None:
    """Move a submission out of planning exactly once, with one typed event."""
    with DBSession(engine) as db:
        moved = db.exec(
            update(BriefSubmission)
            .where(BriefSubmission.submission_id == submission_id,
                   BriefSubmission.status == SubmissionStatus.planning)
            .values(status=status, reason=reason, program_id=program_id, updated_ts=now()))
        db.commit()
    if moved.rowcount == 1:
        EventLedger(Path(config().graph_checkpoint_path).parent / "events.jsonl", now=now).append(
            kind=event_brief_submission_settled, run_id=submission_id,
            detail={"status": status.value, "reason": reason, "program_id": program_id, **detail})


def _plan_submission(engine, submission_id: str, brief: ProgramBrief, *,
                     now: Callable[[], float], seams: Mapping[str, Any]) -> None:
    """Run the command line's `run` for one submission and record how it ended. A saved
    program == planned, a return without one == refused, an exception == failed."""
    saved: list[str] = []
    try:
        # Lazy: loom.plan.__main__ imports loom.server.approval (rerun_bindings pattern).
        from loom.plan.__main__ import main as plan_main
        from loom.plan.program_run import StderrTee

        with _PLANNING_LOCK, tempfile.TemporaryDirectory(prefix="loom-brief-") as tmp:
            path = Path(tmp) / "brief.json"
            path.write_text(brief.model_dump_json(exclude_unset=True), encoding="utf-8")
            tee = StderrTee(sys.stderr)
            with contextlib.redirect_stderr(tee):
                code = plan_main(["run", "--brief", str(path)], engine=engine,
                                 on_saved=saved.append, **seams)
    except Exception as exc:  # noqa: BLE001 - recorded on the submission and evented
        failure_class, rule = classify_failure_with_rule(exc)
        _settle(engine, submission_id, SubmissionStatus.failed, now=now,
                reason=f"{type(exc).__name__}: {exc}", program_id=saved[0] if saved else "",
                failure_class=failure_class, classifying_rule=rule)
        return
    if saved:
        _settle(engine, submission_id, SubmissionStatus.planned, now=now, program_id=saved[0])
    else:
        _settle(engine, submission_id, SubmissionStatus.refused, now=now,
                reason=tee.text or f"planning exited {code}")


def fail_interrupted_submissions(engine, *, now: Callable[[], float]) -> None:
    """Server start: no planning thread survives a restart, so a row still in planning is
    recorded as failed instead of waiting forever."""
    with DBSession(engine) as db:
        ids = db.exec(select(BriefSubmission.submission_id).where(
            BriefSubmission.status == SubmissionStatus.planning)).all()
    for submission_id in ids:
        _settle(engine, submission_id, SubmissionStatus.failed, now=now,
                reason=INTERRUPTED_REASON, failure_class="environment",
                classifying_rule="server_restart")


def _program_view(engine, row: BriefSubmission, battery_root: Path | None) -> dict[str, Any]:
    from loom.plan.persist import program_issue_universe
    from loom.programs.program_evidence import default_battery_root

    slug = row.brief["config_answers"]["program"]
    with DBSession(engine) as db:
        issues = sorted(program_issue_universe(db, row.program_id))
    battery = (battery_root or default_battery_root()) / slug
    return {"program_id": row.program_id, "program": slug, "issues": issues,
            "battery": sorted(p.name for p in battery.glob("scenario_*.py"))}


def _submissions_page(engine, user_id: str, *, now: Callable[[], float], error: str = "",
                      draft: str = "") -> HTMLResponse:
    """The dashboard page: the brief form above this user's submissions, newest first. A
    refused form (``error``) answers 422 with the typed text kept in the form."""
    with DBSession(engine) as db:
        rows = db.exec(select(BriefSubmission).where(BriefSubmission.user_id == user_id)
                       .order_by(BriefSubmission.created_ts.desc())).all()
    now_ts = now()
    submissions = [
        {"submission_id": row.submission_id, "status": row.status.value, "reason": row.reason,
         "program_id": row.program_id, "goal": row.brief.get("goal", ""),
         "program": (row.brief.get("config_answers") or {}).get("program", ""),
         "age": format_status_age(row.updated_ts, now_ts)}
        for row in rows]
    return HTMLResponse(
        render("pages/submissions.html", {"action": SUBMISSIONS_PAGE_PATH, "error": error,
                                          "draft": draft, "submissions": submissions}),
        status_code=422 if error else 200)


def register_brief_submissions(app, *, engine, board, now: Callable[[], float],
                               plan_seams: Mapping[str, Any] | None = None,
                               start: Callable[[Callable[[], None]], None] | None = None) -> None:
    """Register POST /api/submissions, GET /api/submissions/{submission_id} and the dashboard page
    GET/POST /ui/submissions, whose form takes the same path as the API. ``plan_seams`` are extra
    loom.plan main() keyword seams (transport, battery_verify, battery_root); ``start`` runs the
    planning job (default: a daemon thread)."""
    seams = {"plane_client": board, **(plan_seams or {})}
    start = start or _start_thread

    def _record(brief: ProgramBrief, user_id: str) -> str:
        """Record one checked brief, start its planning and return the submission id."""
        row = BriefSubmission(user_id=user_id, brief=brief.model_dump(mode="json"),
                              created_ts=now(), updated_ts=now())
        submission_id = row.submission_id
        with DBSession(engine) as db:
            db.add(row)
            db.commit()
        start(lambda: _plan_submission(engine, submission_id, brief, now=now, seams=seams))
        return submission_id

    @app.post(SUBMISSIONS_PATH)
    async def submit_brief_ep(request: Request):
        user = resolve_session(engine, request.cookies.get(SESSION_COOKIE), now=now)
        if user is None:
            return JSONResponse({"error": "unauthenticated"}, status_code=401)
        try:
            brief = _checked_brief(await request.body(), user.id)
        except ValueError as exc:
            return JSONResponse({"error": f"invalid brief: {exc}"}, status_code=422)
        return JSONResponse({"submission_id": _record(brief, user.id),
                             "status": SubmissionStatus.planning.value}, status_code=202)

    @app.get(SUBMISSIONS_PATH + "/{submission_id}")
    def read_submission_ep(submission_id: str, request: Request):
        user = resolve_session(engine, request.cookies.get(SESSION_COOKIE), now=now)
        if user is None:
            return JSONResponse({"error": "unauthenticated"}, status_code=401)
        with DBSession(engine) as db:
            row = db.get(BriefSubmission, submission_id)
        if row is None or row.user_id != user.id:  # never cross a user boundary
            return JSONResponse({"error": "not found"}, status_code=404)
        planned = row.status == SubmissionStatus.planned
        return {"submission_id": row.submission_id, "status": row.status.value,
                "reason": row.reason,
                "program": (_program_view(engine, row, seams.get("battery_root"))
                            if planned else None)}

    @app.get(SUBMISSIONS_PAGE_PATH)
    def submissions_page_ep(request: Request):
        user = resolve_session(engine, request.cookies.get(SESSION_COOKIE), now=now)
        if user is None:
            return RedirectResponse(_LOGIN, status_code=303)
        return _submissions_page(engine, user.id, now=now)

    @app.post(SUBMISSIONS_PAGE_PATH)
    async def submit_brief_form_ep(request: Request):
        user = resolve_session(engine, request.cookies.get(SESSION_COOKIE), now=now)
        if user is None:
            return RedirectResponse(_LOGIN, status_code=303)
        draft = ""
        try:
            fields = parse_qs((await request.body()).decode("utf-8"))
            draft = (fields.get("brief") or [""])[0]
            brief = _checked_brief(draft.encode("utf-8"), user.id)
        except ValueError as exc:
            return _submissions_page(engine, user.id, now=now, error=f"invalid brief: {exc}",
                                     draft=draft)
        _record(brief, user.id)
        return RedirectResponse(SUBMISSIONS_PAGE_PATH, status_code=303)  # a reload never resubmits
