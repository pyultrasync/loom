"""loom signature dashboard — Jinja partial rendering layer (DASHBOARD-SPEC §2/§3).

Pure, deterministic partial helpers: each turns plain run-row inputs into the
HTML string for a single live region addressed by its STABLE element id
(§2: run-{run_id}, needs-me). No FastAPI, no SSE, no DB — the feed/bus layers
(sibling slices) own transport; this layer only renders. Status membership and
ordering use an exact RunStatus-enum lookup, never a substring match on status
text (mirrors loom/server/ui.py _BADGE_CLASS).
"""

from __future__ import annotations

from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape

from loom.core.attention import AttentionReason, aggregate_attention
from loom.core.run_light import run_light
from loom.storage import RunStatus
from loom.ui.task_text import short_task_text

_TEMPLATES = Path(__file__).parent / "templates"

_env = Environment(
    loader=FileSystemLoader(str(_TEMPLATES)),
    autoescape=select_autoescape(["html"]),
)
_env.filters["short_task"] = short_task_text


def _status(run) -> RunStatus:
    """Normalize a run row's status to RunStatus — accepts the enum or its
    string value; an unknown status raises ValueError (loud, never guessed)."""
    return RunStatus(run["status"])


def render(template: str, ctx: dict) -> str:
    """(template, ctx) -> html str — the base partial helper (§2)."""
    return _env.get_template(template).render(**ctx)


def render_nav() -> str:
    """Render the shared UI navigation partial (partials/nav.html) — the one nav
    definition, included by base.html and prepended by the programs pages."""
    return render("partials/nav.html", {})


def render_run_card(run) -> str:
    """Render one run's status card partial — element id ``run-{run_id}``."""
    status = _status(run)
    light = run_light(status)
    return render(
        "partials/run_card.html",
        {
            "run_id": run["run_id"],
            "status": status.value,
            "light": light.value,
            "light_id": light.name,
            "need": run.get("need", ""),
        },
    )


def render_runs_list(runs) -> str:
    """Render the ``#runs-list`` container — the ALL-RUNS list as ONE live
    region (element id ``runs-list``), one run card per run in the order given.
    The home page's initial render and every bus patch of the list go through
    THIS same partial, so the server render and the live morph are byte-
    identical (Datastar morphs the container by its stable id)."""
    return render(
        "partials/runs_list.html",
        {"cards": [render_run_card(r) for r in runs]},
    )


def render_needs_me(runs) -> str:
    """Render the ``#needs-me`` triage block from run rows: only operator-
    actionable runs, awaiting_approval + paused surfaced first, stable within
    a tier. Zero actionable runs renders the empty-state markup (§3)."""
    items = aggregate_attention(runs)
    ctx_runs = [
        {
            "run_id": it.run_id,
            "status": it.reason.value,
            "light": run_light(it.reason.value).value,
            "light_id": run_light(it.reason.value).name,
            "need": it.detail,
        }
        for it in items
        if it.reason is not AttentionReason.failed
    ]
    return render("partials/needs_me.html", {"runs": ctx_runs})


def render_failure_ledger(entries, *, malformed: int = 0) -> str:
    """Render the ``#failure-ledger`` live region (DASHBOARD-SPEC B12 slice 3):
    one escaped row per failure event {ts, run_id link, plan_slug, failure_class
    chip, detail excerpt}, in the order given (the reader sorts newest-first).
    Each of the four taxonomy classes {transient, resource, environment, work}
    colours its chip via theme.css's existing ``--status-<class>`` hue token;
    the tolerated-but-malformed line count is surfaced. Autoescape makes every
    value injection-safe."""
    return render(
        "partials/failure_ledger.html",
        {"entries": entries, "malformed": malformed},
    )
