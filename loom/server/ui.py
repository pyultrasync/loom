"""loom-server — minimal read-only UI (DESIGN §9, E3 surface).

Four GET routes registered via a single ``register_ui`` seam, mirroring
``register_plane_webhook``: a root redirect, the run list, a run detail page,
and an SSE tail of the global events ledger filtered by run_id. Everything is
read-only — the UI never writes DB rows, Plane state, or the ledger. HTML is
rendered through Jinja2 from inline template strings (no template files, no
JS, no CDN); the SSE wait rides an injected ``sleep=`` seam so no bare sleep
is reachable from tests.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from urllib.parse import parse_qs

from fastapi import Request
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse
from jinja2 import Environment
from sqlmodel import Session as DBSession
from sqlmodel import select

from loom import escalation_answer as _escalation_answer
from loom.config import config
from loom.core.events import EventLedger
from loom.server.approval import APPROVAL_PATH, CLAIMABLE, REJECT_PATH, _waiting_issue_ids
from loom.server.sessions import SESSION_COOKIE, resolve_session
from loom.storage import Run, RunStatus
from loom.ui import board_comments as _board_comments
from loom.ui import gate_panel as _gate
from loom.ui.task_text import plain_text

_LOGIN = "/auth/github"
_NEED_HEAD_LEN = 80
_LOG_TAIL = 50

# Exact-enum badge lookup (determinism rule: never substring-match status text).
_BADGE_CLASS: dict[RunStatus, str] = {
    RunStatus.queued: "waiting",
    RunStatus.running: "active",
    RunStatus.awaiting_approval: "gate",
    RunStatus.resuming: "active",
    RunStatus.quota_paused: "paused",
    RunStatus.resource_paused: "paused",
    RunStatus.done: "ok",
    RunStatus.failed: "err",
    RunStatus.cancelled: "err",
}

_BASE_CSS = (
    "body{font-family:system-ui,sans-serif;margin:2rem}"
    "td,th{padding:.3rem .8rem;border-bottom:1px solid #ddd;text-align:left}"
    "table{border-collapse:collapse}pre{background:#f6f6f6;padding:.8rem;overflow-x:auto}"
    ".badge{padding:.1rem .5rem;border-radius:.5rem;background:#eee}"
    ".badge.ok{background:#d7f5dd}.badge.err{background:#f8d7da}"
    ".badge.paused,.badge.gate{background:#fff3cd}.badge.active{background:#d6e9f8}"
)

_RUNS_TEMPLATE = """<!doctype html>
<html><head><title>loom — runs</title><style>{{ css }}</style></head>
<body>
<h1>Runs</h1>
{% if runs %}
<table>
<tr><th>run</th><th>need</th><th>status</th><th>updated</th></tr>
{% for r in runs %}
<tr>
  <td><a href="/runs/{{ r.run_id }}">{{ r.run_id }}</a></td>
  <td>{{ r.need_head }}</td>
  <td><span class="badge {{ r.badge }}">{{ r.status }}</span></td>
  <td>{{ r.updated_ts }}</td>
</tr>
{% endfor %}
</table>
{% else %}
<p>No runs yet.</p>
{% endif %}
</body></html>
"""

_DETAIL_TEMPLATE = """<!doctype html>
<html><head><title>loom — run {{ run_id }}</title><style>{{ css }}</style></head>
<body>
<h1>Run {{ run_id }}</h1>
<p><span class="badge {{ badge }}">{{ status }}</span></p>{% if approve_url %}
<form method="post" action="{{ approve_url }}">{% for issue_id, commit in shown_commits.items() %}<input type="hidden" name="{{ issue_id }}" value="{{ commit }}">{% endfor %}<button type="submit" name="from_run_page" value="1">Approve</button></form>
<details><summary>Reject</summary><form method="post" action="{{ reject_url }}"><p>Rejecting ends this run. It cannot be reopened.</p><label>Reason (optional) <textarea name="reason"></textarea></label><button type="submit">Confirm rejection</button></form></details>
{{ approval_evidence | safe }}{% endif %}{% if answer_url %}
<form method="post" action="{{ answer_url }}"><textarea name="answer" required></textarea><button type="submit">Answer escalation</button></form>{% endif %}
<p>repo: {{ repo_url }}</p>
<p>need:</p>
<pre>{{ need }}</pre>{% if board_comments %}
<h2>Board comments</h2>
<ul>{% for c in board_comments %}<li>{{ c }}</li>{% endfor %}</ul>{% endif %}
{% if not events %}
<p>No events recorded for this run.</p>
{% endif %}
{% if pause_state or pending_gate or events %}
<details><summary>Technical details</summary>
{% if pause_state %}
<h2>Pause state</h2>
<pre>{{ pause_state }}</pre>
{% endif %}
{% if pending_gate %}
<h2>Pending gate</h2>
<pre>{{ pending_gate }}</pre>
{% endif %}
{% if events %}
<h2>Log tail</h2>
<pre>{% for line in events %}{{ line }}
{% endfor %}</pre>
{% endif %}
</details>
{% endif %}
<p><a href="/runs">back to runs</a> · live: <a href="/runs/{{ run_id }}/events">/runs/{{ run_id }}/events</a></p>
</body></html>
"""


def _need_head(need: str) -> str:
    head = need.splitlines()[0] if need else ""
    return head[:_NEED_HEAD_LEN] + ("…" if len(head) > _NEED_HEAD_LEN else "")


def _read_run_events(path: Path, run_id: str, limit: int = _LOG_TAIL) -> list[str]:
    """Last ``limit`` ledger lines whose exact run_id matches (read-only)."""
    if not path.exists():
        return []
    matched: list[str] = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except ValueError:
                continue  # display is best-effort; the ledger writer owns validity
            if record.get("run_id") == run_id:
                matched.append(line)
    return matched[-limit:]


def register_ui(
    app,
    *,
    engine,
    now=None,
    sleep=None,
    heartbeat_sec: int = 15,
    events_path: Path | None = None,
    runner=None,
    board=None,
) -> None:
    """Mount the read-only UI routes on ``app``.

    ``now``/``sleep`` are the injectable seams (defaults ``time.time`` /
    ``asyncio.sleep``); ``events_path`` overrides the global events ledger
    location (default derived from config at request time)."""
    now_fn = now or time.time
    sleep_fn = sleep or asyncio.sleep

    env = Environment(autoescape=True)
    runs_tpl = env.from_string(_RUNS_TEMPLATE)
    detail_tpl = env.from_string(_DETAIL_TEMPLATE)

    def _user(request: Request):
        return resolve_session(engine, request.cookies.get(SESSION_COOKIE), now=now_fn)

    def _events_file() -> Path:
        if events_path is not None:
            return Path(events_path)
        return Path(config().graph_checkpoint_path).parent / "events.jsonl"

    def _get_run(db: DBSession, run_id: str, user) -> Run | None:
        """Tenancy gate: missing and foreign runs are indistinguishable (404)."""
        run = db.get(Run, run_id)
        if run is None or run.user_id != user.id:  # never cross a user boundary
            return None
        return run

    @app.get("/")
    def root(request: Request):
        if _user(request) is None:
            return RedirectResponse(_LOGIN, status_code=303)
        return RedirectResponse("/ui/", status_code=303)

    @app.get("/runs")
    def runs_list(request: Request):
        user = _user(request)
        if user is None:
            return RedirectResponse(_LOGIN, status_code=303)
        with DBSession(engine) as db:
            rows = db.exec(
                select(Run).where(Run.user_id == user.id).order_by(Run.updated_ts.desc())
            ).all()
        runs = [
            {
                "run_id": r.run_id,
                "need_head": _need_head(r.need),
                "status": r.status.value,
                "badge": _BADGE_CLASS[r.status],
                "updated_ts": r.updated_ts,
            }
            for r in rows
        ]
        return HTMLResponse(runs_tpl.render(css=_BASE_CSS, runs=runs))

    @app.get("/runs/{run_id}")
    def run_detail(run_id: str, request: Request):
        user = _user(request)
        if user is None:
            return RedirectResponse(_LOGIN, status_code=303)
        with DBSession(engine) as db:
            run = _get_run(db, run_id, user)
        if run is None:
            return HTMLResponse("not found", status_code=404)
        # run-page-approve-button: typed waiting rule as the endpoint;
        # ownership is already enforced by _get_run (run.user_id == user.id).
        approve_url = ""
        if run.status in CLAIMABLE and _waiting_issue_ids(run):
            approve_url = APPROVAL_PATH.format(run_id=run.run_id)
        shown_commits: dict[str, str] = {}
        approval_evidence = ""
        if approve_url:
            evidence = _gate.read_approval_evidence(
                run.run_id, _waiting_issue_ids(run), ledger=EventLedger(_events_file()))
            approval_evidence = _gate.render_gate_panel(evidence)
            shown_commits = {p["issue_id"]: p["head_sha"]
                             for p in evidence["plans"] if not p["change"]["error"]}
        answer_url = ""
        if (config().escalation_answer and run.status in CLAIMABLE
                and (run.pending_gate or {}).get("kind") == _escalation_answer.ESCALATION_GATE_KIND):
            answer_url = _escalation_answer.ANSWER_PATH.format(run_id=run.run_id)
        board_comments: list[str] = []
        if config().board_comments_on_pages:
            board_comments = _board_comments.read_run_board_comments(
                engine, run, ledger=EventLedger(_events_file()))
        return HTMLResponse(
            detail_tpl.render(
                css=_BASE_CSS,
                run_id=run.run_id,
                status=run.status.value,
                badge=_BADGE_CLASS[run.status],
                repo_url=run.repo_url,
                # Runs stored before needs became literal text still hold the issue's markup.
                need=plain_text(run.need) if "</p>" in run.need else run.need,
                pause_state=json.dumps(run.pause_state, indent=2) if run.pause_state else "",
                pending_gate=json.dumps(run.pending_gate, indent=2) if run.pending_gate else "",
                events=_read_run_events(_events_file(), run.run_id),
                approve_url=approve_url,
                reject_url=REJECT_PATH.format(run_id=run.run_id),
                approval_evidence=approval_evidence,
                shown_commits=shown_commits,
                answer_url=answer_url,
                board_comments=board_comments,
            )
        )

    @app.post(_escalation_answer.ANSWER_PATH)
    async def answer_escalation_ep(run_id: str, request: Request):
        user = _user(request)
        if user is None:
            return RedirectResponse(_LOGIN, status_code=303)
        fields = parse_qs((await request.body()).decode("utf-8"))
        result = _escalation_answer.answer_escalation(
            engine, runner, board, run_id, actor=user.id,
            answer=(fields.get("answer") or [""])[0], source=_escalation_answer.SOURCE_PAGE,
            now=now_fn, ledger=EventLedger(_events_file()))
        if result.outcome is _escalation_answer.AnswerOutcome.ANSWERED:
            return RedirectResponse(f"/runs/{run_id}", status_code=303)
        if result.reason in (_escalation_answer.REFUSE_RUN_NOT_FOUND,
                             _escalation_answer.REFUSE_NOT_OWNER):
            return HTMLResponse("not found", status_code=404)  # no cross-tenant existence leak
        return HTMLResponse(f"refused: {result.reason}", status_code=409)

    @app.get("/runs/{run_id}/events")
    def run_events(run_id: str, request: Request):
        user = _user(request)
        if user is None:
            return RedirectResponse(_LOGIN, status_code=303)
        with DBSession(engine) as db:
            run = _get_run(db, run_id, user)
        if run is None:
            return HTMLResponse("not found", status_code=404)
        path = _events_file()

        async def tail():
            pos = 0
            buf = b""
            while True:
                if path.exists():
                    with path.open("rb") as fh:
                        fh.seek(pos)
                        chunk = fh.read()
                    pos += len(chunk)
                    buf += chunk
                    lines = buf.split(b"\n")
                    buf = lines.pop()  # trailing partial line waits for its newline
                    for raw in lines:
                        raw = raw.strip()
                        if not raw:
                            continue
                        try:
                            record = json.loads(raw)
                        except ValueError:
                            continue
                        if record.get("run_id") == run_id:
                            yield f"data: {raw.decode()}\n\n"
                yield ": ping\n\n"
                if await request.is_disconnected():
                    return
                await sleep_fn(heartbeat_sec)

        return StreamingResponse(tail(), media_type="text/event-stream")
