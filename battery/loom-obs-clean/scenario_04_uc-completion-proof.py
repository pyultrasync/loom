"""Battery scenario: uc-completion-proof (behavior-based, self-constructing).

Shipped-surface scenario (#294 app-factory exemption): builds the real /ui app
in-process and asserts GET /ui/programs/<id> renders the completion proof as the
done-record (proof filename) plus the battery-result count, both sourced from tmp
state the TEST constructs under the injected home path. No source is grepped; every
file read flows through the shipped read_model against the injected home. seed_break
(#295) hands the check an EMPTY home, where proof + battery degrade to labeled
sentinels and the check goes RED.
"""
from __future__ import annotations

from pathlib import Path

from loom.battery.scenario import Scenario

PROGRAM_ID = "loom"


def _build_client(home: Path, *, plane_client=None):
    """Build the shipped /ui app with proof+battery seams pointed at ``home``. Auth is
    overridden (the session gate is not under test here). Returns (client, restore);
    restore() undoes every module-seam override."""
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


def _write_present_state(root: Path) -> None:
    """Write the present-state proof + battery fixtures for PROGRAM_ID into the per-check
    tmp root: a valid PROOF-<id>-<date>.md (read_proof_artifacts discovers it) and a
    red_status.jsonl battery row (read_battery_results consumes it). Uses the shipped
    write_proof / record_red_status writers verbatim — no source is read."""
    from loom.battery.scenario import ScenarioResult, record_red_status
    from loom.plan.proof import (
        AttemptRecord,
        CompletionProof,
        ProofScenarioRow,
        write_proof,
    )

    write_proof(
        CompletionProof(
            program_id=PROGRAM_ID,
            date="20260819",
            probe_id="probe-1",
            sha="deadbeef",
            timestamp="2026-08-19T00:00:00Z",
            outcome_ref="pass",
            attempts=[AttemptRecord(attempt=1, sha="deadbeef", outcome="green")],
            declared_use_cases=["uc-completion-proof"],
            scenario_rows=[
                ProofScenarioRow(
                    scenario_id="uc-completion-proof", status="green", detail="ok"
                )
            ],
        ),
        Path(root) / "proofs",
    )
    record_red_status(
        ScenarioResult(
            program_id=PROGRAM_ID, scenario_id="s", theme="t", status="green"
        ),
        battery_dir=Path(root) / "batteries" / PROGRAM_ID,
    )


def _check(home: Path) -> bool:
    import tempfile

    provision = Path(home).is_dir() and any(Path(home).iterdir())
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        if provision:
            _write_present_state(tmp)
        client, _engine, restore = _build_client(tmp)
        try:
            resp = client.get(f"/ui/programs/{PROGRAM_ID}")
        finally:
            restore()
    if resp.status_code != 200:
        return False
    body = resp.text
    return (
        "proof artifact(s)" in body
        and "battery result(s)" in body
        and "data-scenario='s'" in body
        and "data-status='green'" in body
    )


SCENARIO = Scenario(
    program_id=PROGRAM_ID,
    scenario_id="uc-completion-proof",
    theme="completion-proof-rendered",
    check=_check,
    shipped=True,
)
