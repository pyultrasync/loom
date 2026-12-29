"""loom-program-execute-lease — single-flight program-execution lease.
Hermetic: injected now/pid/pid_alive + tmp lease_dir; no real clock, no network.
SIMULATION nearest matrix row: scenario 5 (wave/DAG composition); E13 (contention hold).
"""
from __future__ import annotations

import json
import os
import time

import pytest

from loom.plan.lease import (
    AlreadyExecuting,
    lease_path,
    program_lease,
    program_lease_dir,
)

pytestmark = pytest.mark.unit


def _write(path, pid, ts):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"pid": pid, "ts": ts}), encoding="utf-8")


def test_second_acquirer_refused_while_fresh_live_holder(tmp_path):
    p = lease_path(tmp_path, "prog")
    _write(p, pid=4321, ts=100.0)
    with pytest.raises(AlreadyExecuting) as ei, program_lease(
        "prog", lease_dir=tmp_path, now=lambda: 105.0, pid=9999,
        stale_after=3600, pid_alive=lambda pid: True,
    ):
        pass
    assert ei.value.holder_pid == 4321
    assert json.loads(p.read_text())["pid"] == 4321  # winner's file untouched


def test_stale_ts_expired_new_executor_proceeds(tmp_path):
    p = lease_path(tmp_path, "prog")
    _write(p, pid=4321, ts=100.0)
    entered = []
    with program_lease("prog", lease_dir=tmp_path, now=lambda: 100.0 + 4000, pid=9999,
                       stale_after=3600, pid_alive=lambda pid: True):
        entered.append(True)
        assert json.loads(p.read_text())["pid"] == 9999  # stole the stale slot
    assert entered == [True]
    assert not p.exists()  # released on normal exit


def test_dead_pid_expired_new_executor_proceeds(tmp_path):
    p = lease_path(tmp_path, "prog")
    _write(p, pid=4321, ts=100.0)
    with program_lease("prog", lease_dir=tmp_path, now=lambda: 101.0, pid=9999,
                       stale_after=3600, pid_alive=lambda pid: False):
        assert json.loads(p.read_text())["pid"] == 9999
    assert not p.exists()


def test_released_on_error_exit(tmp_path):
    p = lease_path(tmp_path, "prog")
    with pytest.raises(RuntimeError), program_lease(
        "prog", lease_dir=tmp_path, now=lambda: 1.0, pid=1,
        stale_after=10, pid_alive=lambda pid: True,
    ):
        raise RuntimeError("boom")
    assert not p.exists()  # released even on error exit


def test_fresh_slot_acquires_and_releases(tmp_path):
    p = lease_path(tmp_path, "prog")
    assert not p.exists()
    with program_lease("prog", lease_dir=tmp_path, now=lambda: 7.0, pid=55,
                       stale_after=10, pid_alive=lambda pid: True):
        assert json.loads(p.read_text()) == {"pid": 55, "ts": 7.0}
    assert not p.exists()


def test_env_override_lease_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("LOOM_PROGRAM_LEASE_DIR", str(tmp_path / "leases"))
    assert program_lease_dir() == tmp_path / "leases"


def test_execute_cli_refuses_when_lease_held(tmp_path, monkeypatch, capsys):
    """Both entry paths funnel through _execute; a held fresh lease refuses the second
    executor with the typed verdict and launches nothing (the 092fd644 duplicate-run
    incident: probe_refired raced a concurrent manual execute)."""
    from loom.plan.__main__ import main
    from loom.plan.contracts import ProgramBrief
    from loom.storage import init_db, make_engine
    from tests.fakes.plane import FakePlane

    lease_root = tmp_path / "leases"
    monkeypatch.setenv("LOOM_PROGRAM_LEASE_DIR", str(lease_root))
    _write(lease_path(lease_root, "P"), pid=os.getpid(), ts=time.time())  # fresh live holder

    brief = tmp_path / "brief.json"
    brief.write_text(
        ProgramBrief(goal="g", config_answers={"repo": "acme/w"}).model_dump_json()
    )
    engine = make_engine("sqlite:///:memory:")
    init_db(engine)
    launched = []
    code = main(
        ["execute", "--program", "P", "--brief", str(brief)],
        engine=engine, plane_client=FakePlane(), runner=object(), ledger=object(),
        launch=lambda *a, **k: launched.append(a),
    )
    assert code == 2
    assert "already executing" in capsys.readouterr().err
    assert launched == []  # duplicate run never launched
