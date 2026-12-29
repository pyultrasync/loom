"""Battery scenario: uc-degenerate-honesty (behavior-based, self-constructing).

Shipped-surface scenario (#294 app-factory exemption): builds the real /ui app
in-process and asserts the /ui/programs surface stays HONEST under degenerate inputs
— every missing source renders an explicit labeled placeholder (never a 500, never
silently blank) and a PRESENT source renders its real value (absence distinguishable
from presence). All state lives under the injected home path; no source is grepped.
seed_break (#295) hands the check an EMPTY home where the present-source signal
disappears, driving RED.

Observables (all HTTP 200 — never 500):
  - Plane unreachable  -> PlaneSentinel label on a node.
  - Battery dir absent -> BatterySentinel label (the previously-crashing absent-dir
    case, now an explicit placeholder assertion, not a FileNotFoundError).
  - Zero nodes         -> "No nodes yet." label.
  - Battery present     -> real "N battery result(s)" count (present != absent).
"""
from __future__ import annotations

from pathlib import Path

from loom.battery.scenario import Scenario

PROGRAM_ID = "loom-web"
_NODE_PROG = "loom-web"
_FULL_PROG = "full-prog"


class _UnreachablePlane:
    """Fake Plane client whose every call raises — get_plane_issue degrades it to
    PlaneSentinel (no network, no live Plane)."""

    def get_issue(self, *_a, **_k):
        raise ConnectionError("plane unreachable")


def _build_client(home: Path, *, plane_client=None):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import loom.ui.programs_router as PR
    from loom.storage import init_db, make_engine
    from loom.ui.bus import EventBus
    from loom.ui.routes import configure_ui

    saved = (PR._proof_dir, PR._battery_root, PR.resolve_session, PR._plane_client)

    def restore() -> None:
        PR._proof_dir, PR._battery_root, PR.resolve_session, PR._plane_client = saved

    PR._proof_dir = lambda: Path(home) / "proofs"
    PR._battery_root = lambda: Path(home) / "batteries"
    PR.resolve_session = lambda *a, **k: object()
    PR._plane_client = plane_client
    engine = make_engine(f"sqlite:///{Path(home) / 'loom.db'}")
    init_db(engine)
    app = FastAPI()
    configure_ui(app, bus=EventBus(), engine=engine)
    return TestClient(app, raise_server_exceptions=False), engine, restore


def _seed(engine) -> None:
    from sqlmodel import Session as DBSession

    from loom.plan.edges import upsert_program_node
    from loom.storage import Run, RunStatus

    with DBSession(engine) as db:
        db.add(Run(user_id="u", need="n", status=RunStatus.running, program_id=_NODE_PROG))
        db.add(Run(user_id="u", need="n", status=RunStatus.running, program_id=_FULL_PROG))
        db.commit()
        upsert_program_node(
            db, program_id=_NODE_PROG, issue_id="I1", need="node", status="running", pr_url=""
        )


def _write_present_state(root: Path) -> None:
    """Write the present-state battery fixture (a green row for _FULL_PROG) into the
    per-check tmp root, in the exact red_status.jsonl format read_battery_results
    consumes. _NODE_PROG's battery is left ABSENT so its node page keeps rendering the
    BatterySentinel placeholder (presence stays distinguishable from absence)."""
    from loom.battery.scenario import ScenarioResult, record_red_status

    record_red_status(
        ScenarioResult(
            program_id=_FULL_PROG, scenario_id="s", theme="t", status="green"
        ),
        battery_dir=Path(root) / "batteries" / _FULL_PROG,
    )


def _check(home: Path) -> bool:
    import tempfile

    provision = Path(home).is_dir() and any(Path(home).iterdir())
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        if provision:
            _write_present_state(tmp)
        client, engine, restore = _build_client(tmp, plane_client=_UnreachablePlane())
        try:
            _seed(engine)
            node_page = client.get(f"/ui/programs/{_NODE_PROG}")
            full_page = client.get(f"/ui/programs/{_FULL_PROG}")
        finally:
            restore()
    if node_page.status_code != 200 or full_page.status_code != 200:
        return False
    return (
        "PlaneSentinel" in node_page.text
        and "BatterySentinel" in node_page.text
        and "No nodes yet." in full_page.text
        and "battery result(s)" in full_page.text
        and "data-scenario='s'" in full_page.text
        and "data-status='green'" in full_page.text
    )


SCENARIO = Scenario(
    program_id=PROGRAM_ID,
    scenario_id="uc-degenerate-honesty",
    theme="degenerate-honesty",
    check=_check,
    shipped=True,
)
