# Signature Dashboard — Foundation Decision (B39) + v1 Spec Seed (B12)

Status: **foundation LOCKED** (B39 complete, 2026-08-02). This document is the
contract B12 builds against. Operator constraints of record: open-source only,
FastAPI+SSE fit, minimal build-step tax, signature (non-stock) look, permissive
licenses.

## 1. Locked stack

**Datastar 1.x (vendored, pinned) + Jinja2 partials + hand-rolled design-token
CSS + `datastar-py` (FastAPI helpers).** All MIT. Zero build step — the repo
stays uv-only; the entire client footprint is one ~12 KB vendored script and
two CSS files.

Why it wins each constraint:

| Constraint | Verdict |
|---|---|
| OSS/free | MIT end to end; nonprofit-backed; no pro tier anywhere |
| FastAPI+SSE | SSE is Datastar's *primary* channel: server patches DOM elements over one long-lived `text/event-stream`; ledger events map 1:1 onto patch events |
| Build tax | Zero. No Node, no bundler, no lockfile churn |
| Signature look | Datastar imposes no styling; look is 100% ours (kits — Tabler/daisyUI/NiceGUI — are where signature dies) |
| License | MIT (no AGPL/SSPL anywhere in the stack) |

**Runner-up (recorded tradeoff):** htmx 2.0.x + SSE extension (+ Alpine for
local widget state). Flips the choice only if "battle-tested mass" outweighs
"SSE-unified and minimal": htmx has ~10× the production mileage, but SSE is a
separately-versioned extension, and htmx 4 (~2026) reabsorbs it — one planned
migration. Datastar's youth (1.0 in 2025-07) is mitigated by design §4:
everything but the vendored script survives a framework swap unchanged.

Charts: server-rendered inline SVG sparklines first; vendored uPlot (MIT,
~48 KB, no build) only if interactivity graduates. No chart frameworks.
Icons: Tabler Icons (MIT, standalone SVGs) without Tabler's CSS.

Rejected classes (full survey in the B39 report, session 2026-08-02): React/
Solid/Svelte SPA (build tax unjustified at single-operator scale), admin kits
(stock look fights the signature criterion; react-admin has paid-EE gravity),
Python-native dashboards (NiceGUI/Reflex theming ceiling; FastUI parked by its
owners; Streamlit-class is the wrong species), Unpoly (no SSE), fixi
(experimental).

## 2. Skeleton (v1 layout)

```
loom/ui/
  __init__.py          # APIRouter, mounted by app_from_config
  routes.py            # GET pages + POST actions (approve/reject, retry, ack)
  feed.py              # GET /ui/feed -> DatastarResponse (long-lived SSE)
  bus.py               # in-process broker: run events -> per-connection queues
  render.py            # (template, ctx) -> html str partial helpers
  templates/
    base.html          # shell: tokens, vendored datastar.js, opens the feed
    pages/             # home (triage), run_detail, failures, quota, catalog
    partials/          # every live region is a partial with a STABLE element id
      run_card.html    #   id="run-{run_id}"
      wave_row.html    #   id="wave-{run_id}-{n}"
      gate_panel.html  #   id="gate-{run_id}"  (approval + evidence surface)
      needs_me.html    #   id="needs-me"
      failure_row.html #   id="fail-{sig}"
      quota_bar.html   #   id="quota-{envelope}"
  static/
    datastar.js        # vendored, pinned
    theme.css          # design tokens ONLY
    app.css            # components built from tokens
```

One global feed per page (`base.html` opens `@get('/ui/feed')`); `bus.py`
translates domain events into rendered-partial patches addressed by element id.

### 2.1 `bus.py` concrete contract (escalation loom-ui-bus-broker, 2026-08-03)

The broker is one asyncio-native class; the payload unit is a **rendered
partial**: `(element_id, html)` — the feed layer owns wrapping it into
Datastar SSE framing, the bus never speaks SSE.

```python
class EventBus:
    def __init__(self, *, debounce_ms: int = 100, max_queue: int = 256,
                 sleep=None, monotonic=None): ...      # injectable-waits doctrine

    def register_view(self, element_id: str,
                      render: Callable[[], str]) -> None:
        """Routes/render layer registers each live region's renderer once at
        composition time. The registry drives snapshot() and publish()."""

    def subscribe(self) -> tuple[str, asyncio.Queue[tuple[str, str]]]:
        """One BOUNDED queue (max_queue) per open feed connection → (sub_id,
        queue of (element_id, html)). Overflow drops the OLDEST payload: every
        payload is a full render addressed by element id, so newest supersedes
        and a stalled SSE client cannot grow memory unbounded. Feed generator:
        drain queue, frame, yield."""

    def unsubscribe(self, sub_id: str) -> None: ...    # feed teardown, idempotent

    async def publish(self, element_id: str) -> None:
        """Mark the region dirty and RETURN IMMEDIATELY — the first publish in
        a quiet window starts one internal debounce task (STORED by the bus, so
        it cannot be GC'd mid-window); later publishes in the window are no-ops.
        After the window (via the injected sleep) the task calls render() ONCE
        (trailing edge — latest state) and fans out. Sequential awaited
        publishes therefore coalesce and never stall the caller's poll loop.
        Unregistered element_id → no-op (never raises). A raising render() is
        contained: the region is skipped and logged, never propagated."""

    def snapshot(self) -> list[tuple[str, str]]:
        """Render EVERY registered view now — the state-carrying reconnect
        payload (§4.1): the feed pushes all of these before any delta. A
        raising renderer is skipped (logged) so one bad region cannot blank
        the other N-1 on reconnect."""
```

Event source for slice 1: a DB-poll task in the feed/app layer calls
`publish("run-<id>")` / `publish("needs-me")` on observed status changes —
the bus itself never reads the DB (pure fan-out, hermetically testable with
fake sleep + manual publishes).
Patches for absent elements are no-ops — one feed serves every page (v1,
single operator). Approval gate: evidence rendered server-side from the ledger;
buttons `@post('/ui/runs/{id}/approve')`; handler answers over the same SSE
stream (gate panel → resolved, `#needs-me` re-render, toast).

## 3. Theming (the signature layer)

`theme.css` = custom properties only: dark-first palette (bg/surface/text,
3 elevation steps), **one accent** reserved for "needs me" + primary actions,
and a fixed hue per failure class ({transient, resource, environment, work})
used consistently across chips, ledger rows, and run cards so the taxonomy is
legible at a glance. Mono-forward type for evidence/ledger surfaces.
`prefers-color-scheme` default + `data-theme` override. The default view
answers "what needs me?" in one glance (B36 aggregation feeds `#needs-me`).

## 4. Hard requirements the build must honor (from B39 risk analysis)

1. **State-carrying reconnect** — SSE deltas are lossy across disconnects; on
   every feed (re)open, first push full current renders of all live regions,
   then deltas. Spec-level requirement, not an afterthought.
2. **One feed per page** — HTTP/1.1 caps ~6 connections/origin; never
   per-widget feeds.
3. **Append + coalesce for high-churn regions** — ledger tails use append-mode
   patches with per-element-id debounce (~100 ms) in `bus.py`; morph is for
   state cards, not logs.
4. **Portability as a design rule** — Jinja partials, bus, tokens, and CSS must
   not depend on Datastar specifics; a swap to htmx/Turbo touches only
   `base.html` attributes and the vendored script.
5. **Bus source decision** — the clean event source is the orchestrator's
   existing event ingestion point; tailing per-run JSONL files from the web
   process is the fallback (rotation + poll care). B12's plan must lock this
   first.
6. **Testable by doctrine** — partials unit-tested by render+assert; the SSE
   generator and debounce behind the injectable-waits seam (`sleep=None`);
   browser-level tests optional and out of CI for v1.
