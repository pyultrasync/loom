"""Hermetic unit tests for the watchdog false-healthy loop-wedge kickstart path.

SIMULATION R1: covers decide_heartbeat (pure decision matrix), heartbeat_check
(event emission and verdict routing), and the shell heartbeat_kickstart wiring
in scripts/loom-watchdog.sh.
"""
import os
import subprocess
from pathlib import Path

import pytest

from loom.core.events import EventLedger, event_watchdog_heartbeat_stale_kickstart
from loom.liveness import (
    ENDPOINT_DOWN,
    FRESH,
    KICKSTART,
    LOG_ONLY,
    decide_heartbeat,
    heartbeat_check,
    write_beat,
)

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Python layer: pure decide_heartbeat matrix
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("beat_age_sec,threshold,healthz_ok,has_active_runs,expected", [
    (60.0,   900.0, True,  False, FRESH),
    (1000.0, 900.0, True,  False, KICKSTART),
    (1000.0, 900.0, True,  True,  LOG_ONLY),
    (1000.0, 900.0, False, False, ENDPOINT_DOWN),
    (None,   900.0, True,  False, KICKSTART),
    (-1.0,   900.0, True,  False, KICKSTART),
])
def test_decide_heartbeat_matrix(beat_age_sec, threshold, healthz_ok, has_active_runs, expected):
    assert decide_heartbeat(beat_age_sec, threshold, healthz_ok, has_active_runs) == expected


# ---------------------------------------------------------------------------
# Python layer: heartbeat_check integration (all seams injected)
# ---------------------------------------------------------------------------

def test_heartbeat_check_stale_healthy_idle_kickstarts_and_emits_once(tmp_path):
    """SC5: stale beat + /healthz 200 + idle -> KICKSTART + exactly one typed event."""
    write_beat("reconciler", base_dir=tmp_path, clock=lambda: 0.0)
    ledger = EventLedger(tmp_path / "events.jsonl")
    v = heartbeat_check(
        stale_threshold_sec=90.0,
        has_active_runs=False,
        base_dir=tmp_path,
        http_ok=lambda: True,
        ledger=ledger,
        clock=lambda: 10000.0,
    )
    assert v == KICKSTART
    events = [e for e in ledger.read() if e["kind"] == event_watchdog_heartbeat_stale_kickstart]
    assert len(events) == 1
    assert events[0]["detail"]["verdict"] == "kickstart"
    assert events[0]["detail"]["healthz_ok"] is True


def test_heartbeat_check_fresh_no_event(tmp_path):
    """SC6 regression-lock: fresh beat -> FRESH, zero watchdog events emitted."""
    write_beat("reconciler", base_dir=tmp_path, clock=lambda: 100.0)
    ledger = EventLedger(tmp_path / "events.jsonl")
    v = heartbeat_check(
        stale_threshold_sec=900.0,
        has_active_runs=False,
        base_dir=tmp_path,
        http_ok=lambda: True,
        ledger=ledger,
        clock=lambda: 101.0,
    )
    assert v == FRESH
    events = [e for e in ledger.read() if e["kind"] == event_watchdog_heartbeat_stale_kickstart]
    assert len(events) == 0


def test_heartbeat_check_active_runs_holds_but_emits(tmp_path):
    """Stale + /healthz 200 + active runs -> LOG_ONLY + exactly one event (safe-hold is observable)."""
    write_beat("reconciler", base_dir=tmp_path, clock=lambda: 0.0)
    ledger = EventLedger(tmp_path / "events.jsonl")
    v = heartbeat_check(
        stale_threshold_sec=90.0,
        has_active_runs=True,
        base_dir=tmp_path,
        http_ok=lambda: True,
        ledger=ledger,
        clock=lambda: 10000.0,
    )
    assert v == LOG_ONLY
    events = [e for e in ledger.read() if e["kind"] == event_watchdog_heartbeat_stale_kickstart]
    assert len(events) == 1


def test_heartbeat_check_endpoint_down_defers_no_event(tmp_path):
    """/healthz down -> ENDPOINT_DOWN, zero events (server-beat path owns a full outage)."""
    write_beat("reconciler", base_dir=tmp_path, clock=lambda: 0.0)
    ledger = EventLedger(tmp_path / "events.jsonl")
    v = heartbeat_check(
        stale_threshold_sec=90.0,
        has_active_runs=False,
        base_dir=tmp_path,
        http_ok=lambda: False,
        ledger=ledger,
        clock=lambda: 10000.0,
    )
    assert v == ENDPOINT_DOWN
    events = [e for e in ledger.read() if e["kind"] == event_watchdog_heartbeat_stale_kickstart]
    assert len(events) == 0


# ---------------------------------------------------------------------------
# Bash layer: shell heartbeat_kickstart wiring
# ---------------------------------------------------------------------------

_WATCHDOG = Path(__file__).resolve().parents[1] / "scripts" / "loom-watchdog.sh"

# deploy-lock preamble: exec the -- tail (skipping the real fcntl lock)
_DEPLOY_LOCK_PREAMBLE = (
    "for a in \"$@\"; do\n"
    "  if [ \"$a\" = deploy-lock ]; then\n"
    "    while [ \"$#\" -gt 0 ] && [ \"$1\" != -- ]; do shift; done\n"
    "    shift || true\n"
    "    exec \"$@\"\n"
    "  fi\n"
    "done\n"
)


def _make_tree(tmp_path, hb_verdict="kickstart", decide_verdict="fresh"):
    """Build a self-contained harness under tmp_path with stub binaries."""
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    script = scripts / "loom-watchdog.sh"
    script.write_text(_WATCHDOG.read_text())

    logs = tmp_path / "logs"
    logs.mkdir()

    bindir = tmp_path / "bin"
    bindir.mkdir()

    uv_body = (
        "#!/bin/bash\n"
        + _DEPLOY_LOCK_PREAMBLE
        + "for a in \"$@\"; do\n"
        + "  case \"$a\" in\n"
        + f"    decide) echo '{decide_verdict}'; exit 0;;\n"
        + f"    heartbeat-check) echo '{hb_verdict}'; exit 0;;\n"
        + "    kickstart-guard) echo 'ok'; exit 0;;\n"
        + "    self-deploy) exit 0;;\n"
        + "    rotate) exit 0;;\n"
        + "  esac\n"
        + "done\n"
        # rerun_watchdog and findings are invoked as modules
        + "case \"$*\" in\n"
        + "  *rerun_watchdog*) exit 0;;\n"
        + "  *findings*) exit 0;;\n"
        + "esac\n"
        + "exit 0\n"
    )
    uv = bindir / "uv"
    uv.write_text(uv_body)
    uv.chmod(0o755)

    launchctl = bindir / "launchctl"
    launchctl.write_text('#!/bin/bash\nif [ "${1:-}" = "kickstart" ]; then touch "$KICKSTART_MARKER"; fi\n')
    launchctl.chmod(0o755)

    sqlite3_stub = bindir / "sqlite3"
    sqlite3_stub.write_text("#!/bin/bash\necho 0\n")
    sqlite3_stub.chmod(0o755)

    env = dict(os.environ)
    env["PATH"] = f"{bindir}:{env['PATH']}"
    env["WATCHDOG_STALE_SEC"] = "900"
    env["WATCHDOG_HEARTBEAT_STALE_SEC"] = "90"
    env["KICKSTART_MARKER"] = str(tmp_path / "kickstart_fired")

    return env, script


def test_shell_heartbeat_kickstart_calls_launchctl(tmp_path):
    """heartbeat-check->kickstart, decide->fresh: the guarded launchctl kickstart path fires."""
    env, script = _make_tree(tmp_path, hb_verdict="kickstart", decide_verdict="fresh")
    result = subprocess.run(
        ["bash", str(script)], env=env, capture_output=True, cwd=str(tmp_path), timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr.decode()
    assert (tmp_path / "kickstart_fired").exists(), (
        f"KICKSTART_MARKER not created\nstdout={result.stdout.decode()}\nstderr={result.stderr.decode()}"
    )


def test_shell_heartbeat_fresh_no_kickstart(tmp_path):
    """SC6 regression-lock: heartbeat-check->fresh, decide->fresh: no kickstart fires."""
    env, script = _make_tree(tmp_path, hb_verdict="fresh", decide_verdict="fresh")
    result = subprocess.run(
        ["bash", str(script)], env=env, capture_output=True, cwd=str(tmp_path), timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr.decode()
    assert not (tmp_path / "kickstart_fired").exists(), (
        f"KICKSTART_MARKER must not exist on fresh verdict\nstdout={result.stdout.decode()}"
    )
