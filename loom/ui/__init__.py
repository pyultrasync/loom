"""loom.ui — server-rendered dashboard package (DASHBOARD-SPEC §2).

v1 exposes the in-process EventBus broker (``bus.py``) and the pure Jinja
partial-rendering layer (``render.py`` + ``templates/partials/``); the
APIRouter, feed SSE endpoint, and page routes land in sibling B12 slices.
"""
