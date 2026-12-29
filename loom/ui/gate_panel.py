"""loom.ui.gate_panel — B12 slice 4: the approval-gate evidence panel
(DASHBOARD-SPEC §2 partials: id="gate-{run_id}").

When a run sits in ``awaiting_approval`` the operator decides in place: this
module reads the decision evidence OFF the event loop (the checkpoint reader
mirrors loom.core.reconciler._checkpoint_refs — thread_id == run_id) and renders
a stable, autoescaped partial addressed by element id ``gate-{run_id}`` using the
dashboard's own hue tokens. Read-only: it never writes the checkpoint, never
mutates run state, imports from loom.core the event ledger and, lazily, the
verdict parser. The reader is a module-level seam so
the hermetic suite fakes it; the route reads at request time via asyncio.to_thread
(the same off-loop discipline as the shared DB poll).
"""

from __future__ import annotations

import asyncio
import sqlite3
import tempfile
from pathlib import Path

from fastapi import APIRouter, Request
from jinja2 import Environment, FileSystemLoader, select_autoescape

from loom.config import config
from loom.core.events import EventLedger, event_approval_change_unreadable
from loom.ui.task_text import plain_text
from loom.workspace.git import GitError, run_git

_TEMPLATES = Path(__file__).parent / "templates"
_env = Environment(
    loader=FileSystemLoader(str(_TEMPLATES)),
    autoescape=select_autoescape(["html"]),
)

#: The exact literal mechcheck.render() prefixes its fragment with (SECOND-GATE-
#: SPEC §1 / graph.py _wave_review appends it into the drift report). A FIXED
#: string matched by equality-find — never a heuristic; absent -> mechcheck None.
MECHCHECK_MARKER = "<p><b>mechanical check:</b>"

router = APIRouter()


def _split_mechcheck(drift: str) -> tuple[str, str | None]:
    """Split a stored drift report into (body, mechcheck fragment | None) on the
    fixed MECHCHECK_MARKER literal loom.core appends (graph.py _wave_review)."""
    if not drift:
        return "", None
    idx = drift.find(MECHCHECK_MARKER)
    if idx == -1:
        return drift, None
    return drift[:idx], drift[idx:]


def _review_verdict(report: str) -> dict | None:
    """The reviewer's verdict when the whole report is that JSON object (a code
    fence around it is allowed), else None and the page shows the report as stored."""
    from loom.core.graph import _parse_verdict, _strip_fences  # lazy: heavy import

    body = _strip_fences(report)
    if not (body.startswith("{") and body.endswith("}")):
        return None
    verdict, ok = _parse_verdict(body)
    return verdict if ok else None


def read_gate_evidence(run_id: str, *, checkpoint_path=None) -> dict:
    """Read one run's approval evidence from the SqliteSaver checkpoint
    (thread_id == run_id), OFF the event loop. Tolerant like the reconciler's
    _checkpoint_refs: a missing DB / absent thread / absent key yields the empty
    ``{"run_id": run_id, "plans": []}`` and NEVER raises. Per plan it joins the
    contract (objective + allowed/forbidden files), the drift report (mechcheck
    fragment split off as plain text) with its parsed review verdict, and the
    base->head commit shas."""
    from langgraph.checkpoint.sqlite import SqliteSaver

    empty = {"run_id": run_id, "plans": []}
    path = Path(checkpoint_path or config().graph_checkpoint_path)
    if not path.exists():
        return empty
    conn = sqlite3.connect(str(path), check_same_thread=False)
    try:
        tup = SqliteSaver(conn).get_tuple({"configurable": {"thread_id": run_id}})
    finally:
        conn.close()
    if tup is None:
        return empty
    cv = tup.checkpoint.get("channel_values") or {}
    contracts = cv.get("plan_contracts") or {}
    drifts = cv.get("drift_reports") or {}
    heads = cv.get("commit_shas") or {}
    bases = cv.get("base_shas") or {}
    refs = cv.get("plane_refs") or {}
    paths = cv.get("worktree_paths") or {}
    plans = []
    for slug, contract in contracts.items():
        contract = contract or {}
        body, mech = _split_mechcheck(drifts.get(slug, ""))
        plans.append({
            "slug": slug,
            "objective": contract.get("objective", ""),
            "allowed_files": contract.get("allowed_files", []),
            "forbidden_files": contract.get("forbidden_files", []),
            "drift_report": body,
            "review": _review_verdict(body),
            "mechcheck": plain_text(mech) if mech else None,
            "base_sha": bases.get(slug, ""),
            "head_sha": heads.get(slug, ""),
            "issue_id": (refs.get(slug) or {}).get("issue_id", ""),
            "workspace": (paths.get(slug) or {}).get("path", ""),
        })
    return {"run_id": run_id, "plans": plans}


#: Longest diff shown per plan, in characters; the page says when it cuts.
_DIFF_MAX_CHARS = 200_000


def _read_change(path: str, base: str) -> dict:
    """One plan's change: base to the current working tree (committed, uncommitted
    and untracked), read through a throwaway index so the live run's own index is
    untouched. Same exclusions as graph._default_commit_workspace. A failed read is
    returned in ``error``; files already read are kept."""
    out = {"files": [], "diff": "", "diff_total": 0, "error": ""}
    if not path or not base:
        # An empty path would make git run in the server's own directory.
        out["error"] = "no workspace or base commit is recorded"
        return out
    try:
        out["head"] = run_git(["-C", path, "rev-parse", "HEAD"]).stdout.strip()
        with tempfile.TemporaryDirectory() as tmp:
            env = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
            run_git(["-C", path, "read-tree", "HEAD"], extra_env=env)
            run_git(["-C", path, "add", "-N", "--", ".",
                     ":(exclude,glob)**/__pycache__/**", ":(exclude,glob)**/*.pyc",
                     ":(exclude).env"], extra_env=env)
            names = run_git(["-C", path, "diff", "--no-renames", "--name-only", "-z",
                             base, "--"], extra_env=env).stdout
            out["files"] = [name for name in names.split("\0") if name]
            diff = run_git(["-C", path, "diff", "--no-color", "--no-ext-diff",
                            "--no-textconv", "--no-renames", base, "--"],
                           extra_env=env).stdout
            out["diff"] = diff[:_DIFF_MAX_CHARS]
            out["diff_total"] = len(diff)
    except (GitError, UnicodeDecodeError) as exc:
        out["error"] = str(exc)
    return out


def read_approval_evidence(run_id: str, issue_ids: list[str], *, ledger: EventLedger) -> dict:
    """The run page's evidence for one approval: the gate evidence of the plans whose
    issue is being approved, each with its ``change`` read now. A change that cannot be
    read, or no matching plan, is stated in ``error`` and recorded as an event."""
    plans = [p for p in read_gate_evidence(run_id)["plans"] if p["issue_id"] in issue_ids]
    for plan in plans:
        plan["change"] = _read_change(plan["workspace"], plan["base_sha"])
        if plan["change"]["error"]:
            ledger.append(kind=event_approval_change_unreadable, run_id=run_id,
                          plan_slug=plan["slug"], detail={"reason": plan["change"]["error"]})
        else:  # the recorded head is older when a repair before the push was held
            plan["head_sha"] = plan["change"]["head"]
    error = ""
    if not plans:
        error = "no recorded plan matches this approval"
        ledger.append(kind=event_approval_change_unreadable, run_id=run_id,
                      detail={"reason": error})
    return {"run_id": run_id, "plans": plans, "error": error}


def render_gate_panel(evidence: dict) -> str:
    """Render the ``gate-{run_id}`` live region from evidence (pure, autoescaped).
    No plans -> the retracted/empty panel (same stable id, so Datastar morphs it
    back out when a run leaves awaiting_approval)."""
    return _env.get_template("partials/gate_panel.html").render(
        run_id=evidence.get("run_id", ""),
        plans=evidence.get("plans", []),
        error=evidence.get("error", ""),
    )


@router.get("/ui/gate/{run_id}")
async def gate(run_id: str, request: Request):
    """GET /ui/gate/{run_id} — the evidence panel on demand, session-gated
    identically to /ui/ and /ui/feed (anonymous -> 303). The checkpoint read runs
    off the event loop via asyncio.to_thread; read-only."""
    from fastapi.responses import HTMLResponse, RedirectResponse

    from loom.server.sessions import SESSION_COOKIE, resolve_session

    state = request.app.state
    if resolve_session(state.ui_engine, request.cookies.get(SESSION_COOKIE)) is None:
        return RedirectResponse("/auth/github", status_code=303)
    evidence = await asyncio.to_thread(read_gate_evidence, run_id)
    return HTMLResponse(render_gate_panel(evidence))
