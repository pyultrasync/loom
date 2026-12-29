"""Tests for loom.liveness — B32 watchdog beat writer + pure decision.

SIMULATION R1 (server restart mid-run): the watchdog stamps a liveness beat and
decides whether to kickstart the engine when that beat goes stale. Hermetic —
real files in tmp_path, fake sleep/clock seams, no network, no real waits.
"""
import pytest

from loom import liveness
from loom.core.events import EventLedger

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _no_settings_file(monkeypatch):
    """SIMULATION R1: liveness.main() now calls load_env(); neutralize the loader so the
    real repo .env never leaks into these tests (config() hermetic doctrine)."""
    import loom.config as config_mod

    monkeypatch.setattr(config_mod, "load_dotenv", lambda: None)


class StepClock:
    """Monotonic seam that advances by ``step`` on every call — drives the bounded
    verify wait to its deadline with no real time."""

    def __init__(self, step: float = 30.0, start: float = 0.0) -> None:
        self.t = start
        self.step = step

    def __call__(self) -> float:
        self.t += self.step
        return self.t


class FakeRun:
    """Injectable subprocess seam: maps an exact argv to a (code, output) result;
    unlisted commands succeed with empty output. Records every call."""

    def __init__(self, results):
        self._results = {tuple(k): v for k, v in results.items()}
        self.calls = []

    def __call__(self, cmd):
        self.calls.append(list(cmd))
        return self._results.get(tuple(cmd), (0, ""))


FETCH = ["git", "fetch", "origin", "main"]
COUNT = ["git", "rev-list", "--count", "HEAD..origin/main"]
PULL = ["git", "pull", "--ff-only", "origin", "main"]
RESTART = ["make", "deploy-restart"]


class FakeClock:
    """Injectable monotonic seam returning a fixed tick."""

    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def test_write_beat_stamps_monotonic_tick(tmp_path):
    """R1: a beat records the injected clock's tick as plain text."""
    path = liveness.write_beat("engine", base_dir=tmp_path, clock=FakeClock(1234.5))
    assert path == tmp_path / "engine"
    assert path.read_text().strip() == "1234.500000"


def test_write_beat_creates_liveness_dir_on_demand(tmp_path):
    """R1: the liveness dir is created if absent."""
    base = tmp_path / "state" / "liveness"
    liveness.write_beat("engine", base_dir=base, clock=FakeClock(1.0))
    assert (base / "engine").exists()


def test_read_beat_age_from_stamped_tick(tmp_path):
    """R1: age is now-minus-stamp under the injected clock."""
    liveness.write_beat("engine", base_dir=tmp_path, clock=FakeClock(100.0))
    age = liveness.read_beat_age("engine", base_dir=tmp_path, clock=FakeClock(160.0))
    assert age == pytest.approx(60.0)


def test_read_beat_age_missing_file_is_none(tmp_path):
    """R1 degenerate case: a missing beat file reads as None."""
    assert liveness.read_beat_age("absent", base_dir=tmp_path,
                                  clock=FakeClock(5.0)) is None

def test_beat_stamped_before_reboot_reads_negative_age_and_decides_stale(tmp_path):
    """B9 red-review (SIMULATION R1): a beat stamped at a large wall-clock value and
    read back under a smaller clock (a reboot / NTP step-back regression) yields a
    NEGATIVE age, which decide must treat as stale — never 'fresh' for a maybe-dead
    server."""
    liveness.write_beat("server", base_dir=tmp_path, clock=FakeClock(2000.0))
    age = liveness.read_beat_age("server", base_dir=tmp_path, clock=FakeClock(1000.0))
    assert age == pytest.approx(-1000.0)
    assert liveness.decide(age, 90.0, False) == liveness.KICKSTART
    assert liveness.decide(age, 90.0, True) == liveness.LOG_ONLY


def test_run_beat_loop_uses_injected_sleep_no_real_wait(tmp_path):
    """R1: the loop cadence goes through the injected sleep — no real wait."""
    calls = []

    def fake_sleep(d):
        calls.append(d)

    n = liveness.run_beat_loop("engine", interval_sec=30.0, base_dir=tmp_path,
                               sleep=fake_sleep, clock=FakeClock(7.0),
                               iterations=3)
    assert n == 3
    assert calls == [30.0, 30.0, 30.0]
    assert (tmp_path / "engine").read_text().strip() == "7.000000"


@pytest.mark.parametrize("age, active, expected", [
    (10.0, False, liveness.FRESH),      # fresh beat -> no action
    (10.0, True, liveness.FRESH),       # fresh regardless of active runs
    (90.0, False, liveness.FRESH),      # exactly at threshold is still fresh
    (91.0, False, liveness.KICKSTART),  # stale + no active runs -> kickstart
    (91.0, True, liveness.LOG_ONLY),    # stale + active runs -> log-only, never kill
    (None, False, liveness.KICKSTART),  # missing beat + idle -> kickstart
    (None, True, liveness.LOG_ONLY),    # missing beat + active -> log-only
    (-5.0, False, liveness.KICKSTART),  # negative age (clock step-back) + idle -> kickstart
    (-5.0, True, liveness.LOG_ONLY),    # negative age + active runs -> log-only
])
def test_decide_matrix(age, active, expected):
    """R1: full stale/active/fresh matrix incl. the missing-beat degenerate case."""
    assert liveness.decide(age, 90.0, active) == expected


def test_should_rotate_predicate():
    """R1 rotation: strictly-greater-than the cap rotates; at/below does not."""
    assert liveness.should_rotate(51, 50) is True
    assert liveness.should_rotate(50, 50) is False
    assert liveness.should_rotate(0, 50) is False


def test_rotate_log_rotates_oversize_keeping_one_copy(tmp_path):
    """R1: an over-cap log is copied to a single .1 and truncated in place."""
    log = tmp_path / "loom-server.log"
    log.write_bytes(b"X" * 100)
    assert liveness.rotate_log(log, max_bytes=50) is True
    assert (tmp_path / "loom-server.log.1").read_bytes() == b"X" * 100
    assert log.exists()
    assert log.read_bytes() == b""


def test_rotate_log_replaces_prior_backup(tmp_path):
    """R1: exactly one .1 kept — a second rotation overwrites the first copy."""
    log = tmp_path / "loom-server.log"
    (tmp_path / "loom-server.log.1").write_bytes(b"old")
    log.write_bytes(b"Y" * 100)
    assert liveness.rotate_log(log, max_bytes=50) is True
    assert (tmp_path / "loom-server.log.1").read_bytes() == b"Y" * 100


def test_rotate_log_under_cap_and_missing_are_noops(tmp_path):
    """R1: under-cap and missing files never rotate."""
    log = tmp_path / "loom-server.log"
    log.write_bytes(b"Z" * 10)
    assert liveness.rotate_log(log, max_bytes=50) is False
    assert not (tmp_path / "loom-server.log.1").exists()
    assert liveness.rotate_log(tmp_path / "absent.log", max_bytes=50) is False


def test_main_decide_fresh_beat_prints_fresh(tmp_path, capsys):
    """R1: a just-written beat under a large threshold -> 'fresh' token."""
    liveness.write_beat("server", base_dir=tmp_path)
    rc = liveness.main(["decide", "--name", "server", "--base-dir", str(tmp_path),
                        "--stale-sec", "100000", "--idle"])
    assert rc == 0
    assert capsys.readouterr().out.strip() == liveness.FRESH


def test_main_decide_missing_beat_idle_kickstarts(tmp_path, capsys):
    """R1: a missing beat (age None) with --idle -> 'kickstart'."""
    liveness.main(["decide", "--name", "absent", "--base-dir", str(tmp_path), "--idle"])
    assert capsys.readouterr().out.strip() == liveness.KICKSTART


def test_main_decide_missing_beat_active_logs_only(tmp_path, capsys):
    """R1 safe-restart: missing beat with --active -> 'log-only', never kickstart."""
    liveness.main(["decide", "--name", "absent", "--base-dir", str(tmp_path), "--active"])
    assert capsys.readouterr().out.strip() == liveness.LOG_ONLY


def test_main_rotate_reports_rotated_then_kept(tmp_path, capsys):
    """R1: rotate prints 'rotated' when it acts, 'kept' when the log is under cap."""
    log = tmp_path / "loom-server.log"
    log.write_bytes(b"X" * 100)
    liveness.main(["rotate", str(log), "--max-bytes", "50"])
    assert capsys.readouterr().out.strip() == "rotated"
    liveness.main(["rotate", str(log), "--max-bytes", "50"])
    assert capsys.readouterr().out.strip() == "kept"


def test_self_deploy_behind_and_idle_pulls_restarts_verifies(tmp_path):
    """B51: behind origin/main + no active runs -> ff pull, guarded restart, HTTP
    verify -> 'deployed' with a single loud deploy event."""
    ledger = EventLedger(tmp_path / "events.jsonl", now=lambda: 0.0)
    run = FakeRun({tuple(COUNT): (0, "3\n")})
    verdict = liveness.self_deploy_check(
        run=run, active_runs=lambda: 0, http_ok=lambda: True, ledger=ledger,
        enabled=True, sleep=lambda d: None, monotonic=FakeClock(0.0), verify_rollback=False)
    assert verdict == liveness.SELF_DEPLOY_DEPLOYED
    assert PULL in run.calls and RESTART in run.calls
    assert [r["kind"] for r in ledger.read()] == ["self_deploy_deployed"]


def test_self_deploy_behind_but_active_waits(tmp_path):
    """B51: behind + a running/resuming run -> 'active-runs': no pull, no restart, no event."""
    ledger = EventLedger(tmp_path / "events.jsonl", now=lambda: 0.0)
    run = FakeRun({tuple(COUNT): (0, "2\n")})
    verdict = liveness.self_deploy_check(
        run=run, active_runs=lambda: 1, http_ok=lambda: True, ledger=ledger, enabled=True)
    assert verdict == liveness.SELF_DEPLOY_ACTIVE
    assert PULL not in run.calls and RESTART not in run.calls
    assert ledger.read() == []


def test_self_deploy_current_is_a_noop(tmp_path):
    """B51: local main == origin/main (0 behind) -> 'current': no active-runs query, no pull."""
    ledger = EventLedger(tmp_path / "events.jsonl", now=lambda: 0.0)
    run = FakeRun({tuple(COUNT): (0, "0\n")})
    consulted = []
    verdict = liveness.self_deploy_check(
        run=run, active_runs=lambda: consulted.append(1), http_ok=lambda: True,
        ledger=ledger, enabled=True)
    assert verdict == liveness.SELF_DEPLOY_CURRENT
    assert consulted == [] and PULL not in run.calls
    assert ledger.read() == []


def test_self_deploy_pull_failure_is_loud_and_does_not_restart(tmp_path):
    """B51: a non-ff/diverged pull fails loudly -> 'pull-failed' event; restart never runs."""
    ledger = EventLedger(tmp_path / "events.jsonl", now=lambda: 0.0)
    run = FakeRun({tuple(COUNT): (0, "1\n"),
                   tuple(PULL): (1, "fatal: Not possible to fast-forward")})
    verdict = liveness.self_deploy_check(
        run=run, active_runs=lambda: 0, http_ok=lambda: True, ledger=ledger, enabled=True)
    assert verdict == liveness.SELF_DEPLOY_PULL_FAILED
    assert RESTART not in run.calls
    assert [r["kind"] for r in ledger.read()] == ["self_deploy_pull_failed"]


def test_self_deploy_fetch_failure_is_loud_noop(tmp_path):
    """B51: no network / absent origin -> fetch fails -> 'fetch-failed'; nothing else runs."""
    ledger = EventLedger(tmp_path / "events.jsonl", now=lambda: 0.0)
    run = FakeRun({tuple(FETCH): (128, "fatal: unable to access")})
    verdict = liveness.self_deploy_check(
        run=run, active_runs=lambda: 0, http_ok=lambda: True, ledger=ledger, enabled=True)
    assert verdict == liveness.SELF_DEPLOY_FETCH_FAILED
    assert run.calls == [FETCH]
    assert [r["kind"] for r in ledger.read()] == ["self_deploy_fetch_failed"]


def test_self_deploy_db_unreadable_fails_safe(tmp_path):
    """B51: behind but loom.db unreadable (active_runs -> None) -> 'db-unreadable', no deploy."""
    ledger = EventLedger(tmp_path / "events.jsonl", now=lambda: 0.0)
    run = FakeRun({tuple(COUNT): (0, "1\n")})
    verdict = liveness.self_deploy_check(
        run=run, active_runs=lambda: None, http_ok=lambda: True, ledger=ledger, enabled=True)
    assert verdict == liveness.SELF_DEPLOY_DB_UNREADABLE
    assert PULL not in run.calls and RESTART not in run.calls
    assert [r["kind"] for r in ledger.read()] == ["self_deploy_db_unreadable"]


def test_self_deploy_restart_failure_is_loud(tmp_path):
    """B51: the guarded make deploy-restart refusing -> 'restart-failed' event."""
    ledger = EventLedger(tmp_path / "events.jsonl", now=lambda: 0.0)
    run = FakeRun({tuple(COUNT): (0, "1\n"),
                   tuple(RESTART): (1, "deploy-restart REFUSED: 1 run(s) running")})
    verdict = liveness.self_deploy_check(
        run=run, active_runs=lambda: 0, http_ok=lambda: True, ledger=ledger,
        enabled=True, state_dir=tmp_path)
    assert verdict == liveness.SELF_DEPLOY_RESTART_FAILED
    assert [r["kind"] for r in ledger.read()] == ["self_deploy_restart_failed"]


def test_self_deploy_verify_timeout_uses_injected_sleep_no_real_wait(tmp_path):
    """B51: the server never answering -> bounded wait expires -> 'verify-timeout' via
    the injected sleep/clock, with no real wait."""
    ledger = EventLedger(tmp_path / "events.jsonl", now=lambda: 0.0)
    run = FakeRun({tuple(COUNT): (0, "1\n"), tuple(REVPARSE): (0, "shaX\n")})
    slept = []
    verdict = liveness.self_deploy_check(
        run=run, active_runs=lambda: 0, http_ok=lambda: False, ledger=ledger,
        enabled=True, sleep=lambda d: slept.append(d), monotonic=StepClock(step=30.0),
        verify_timeout_sec=60.0, state_dir=tmp_path)
    assert verdict == f"{liveness.SELF_DEPLOY_VERIFY_TIMEOUT} (server still down after 60s)"
    assert slept == [1.0]
    assert [r["kind"] for r in ledger.read()] == ["self_deploy_verify_timeout"]


def test_self_deploy_verify_healthy_mid_window(tmp_path):
    """B51: server down on the first poll but healthy a few fake seconds into the
    window -> 'verified' via the injected sleep/clock, no timeout, single deploy event."""
    ledger = EventLedger(tmp_path / "events.jsonl", now=lambda: 0.0)
    run = FakeRun({tuple(COUNT): (0, "1\n")})
    checks = iter([False, True])
    slept = []
    verdict = liveness.self_deploy_check(
        run=run, active_runs=lambda: 0, http_ok=lambda: next(checks), ledger=ledger,
        enabled=True, sleep=lambda d: slept.append(d), monotonic=StepClock(step=10.0),
        verify_timeout_sec=60.0, verify_rollback=False)
    assert verdict == liveness.SELF_DEPLOY_DEPLOYED
    assert slept == [1.0]
    assert [r["kind"] for r in ledger.read()] == ["self_deploy_deployed"]


def test_self_deploy_compare_failure_is_loud(tmp_path):
    """B51: an unparseable rev-list count -> 'compare-failed', no deploy."""
    ledger = EventLedger(tmp_path / "events.jsonl", now=lambda: 0.0)
    run = FakeRun({tuple(COUNT): (0, "garbage")})
    verdict = liveness.self_deploy_check(
        run=run, active_runs=lambda: 0, http_ok=lambda: True, ledger=ledger, enabled=True)
    assert verdict == liveness.SELF_DEPLOY_COMPARE_FAILED
    assert PULL not in run.calls
    assert [r["kind"] for r in ledger.read()] == ["self_deploy_compare_failed"]


def test_self_deploy_disabled_gate_is_a_clean_noop(tmp_path):
    """B51: LOOM_SELF_DEPLOY off -> 'disabled': not a single git/DB call, no event."""
    ledger = EventLedger(tmp_path / "events.jsonl", now=lambda: 0.0)
    run = FakeRun({})
    verdict = liveness.self_deploy_check(run=run, ledger=ledger, enabled=False)
    assert verdict == liveness.SELF_DEPLOY_DISABLED
    assert run.calls == [] and ledger.read() == []


def test_self_deploy_main_subcommand_prints_verdict(monkeypatch, capsys):
    """B51: the CLI 'self-deploy' subcommand prints the verdict token; a disabled gate
    keeps it a clean no-op token for the shell watchdog to log."""
    monkeypatch.setenv("LOOM_SELF_DEPLOY", "0")
    rc = liveness.main(["self-deploy"])
    assert rc == 0
    assert capsys.readouterr().out.strip() == liveness.SELF_DEPLOY_DISABLED


# --- Failure-aware self-deploy: bad-sha memory + restart-pending retry ---
REVPARSE = ["git", "rev-parse", "origin/main"]
HEAD = ["git", "rev-parse", "HEAD"]


def test_verify_timeout_records_bad_sha_and_restart_pending(tmp_path):
    """R1: a verify-timeout appends the deployed sha (with a timestamp) to loom-bad-shas
    and sets the restart-pending flag."""
    ledger = EventLedger(tmp_path / "events.jsonl", now=lambda: 0.0)
    run = FakeRun({tuple(COUNT): (0, "1\n"), tuple(REVPARSE): (0, "shaX\n")})
    verdict = liveness.self_deploy_check(
        run=run, active_runs=lambda: 0, http_ok=lambda: False, ledger=ledger,
        enabled=True, sleep=lambda d: None, monotonic=StepClock(step=30.0),
        verify_timeout_sec=60.0, state_dir=tmp_path, now=lambda: 111.0)
    assert verdict.startswith(liveness.SELF_DEPLOY_VERIFY_TIMEOUT)
    assert liveness.read_bad_shas(tmp_path) == {"shaX"}
    assert (tmp_path / liveness.BAD_SHAS_FILE).read_text() == "shaX\t111.0\n"
    assert liveness.is_restart_pending(tmp_path) is True


def test_subsequent_tick_refuses_restart_onto_bad_sha(tmp_path):
    """R1: with origin/main still at the bad sha (behind==0 but a restart owed), the
    guarded restart is refused — no make deploy-restart runs."""
    ledger = EventLedger(tmp_path / "events.jsonl", now=lambda: 0.0)
    liveness.append_bad_sha(tmp_path, "shaX", now=lambda: 1.0)
    liveness.set_restart_pending(tmp_path)
    run = FakeRun({tuple(COUNT): (0, "0\n"), tuple(REVPARSE): (0, "shaX\n")})
    verdict = liveness.self_deploy_check(
        run=run, active_runs=lambda: 0, http_ok=lambda: True, ledger=ledger,
        enabled=True, state_dir=tmp_path)
    assert verdict == liveness.SELF_DEPLOY_BAD_SHA
    assert RESTART not in run.calls and PULL not in run.calls
    assert [r["kind"] for r in ledger.read()] == ["self_deploy_bad_sha_refused"]


def test_fix_forward_release_proceeds_onto_new_sha(tmp_path):
    """R1: once origin/main advances to a new sha beyond the bad one, self-deploy
    proceeds (pull + restart + verify) and clears restart-pending."""
    ledger = EventLedger(tmp_path / "events.jsonl", now=lambda: 0.0)
    liveness.append_bad_sha(tmp_path, "shaX", now=lambda: 1.0)
    liveness.set_restart_pending(tmp_path)
    run = FakeRun({tuple(COUNT): (0, "1\n"), tuple(REVPARSE): (0, "shaY\n")})
    verdict = liveness.self_deploy_check(
        run=run, active_runs=lambda: 0, http_ok=lambda: True, ledger=ledger,
        enabled=True, state_dir=tmp_path)
    assert verdict == liveness.SELF_DEPLOY_DEPLOYED
    assert PULL in run.calls and RESTART in run.calls
    assert liveness.is_restart_pending(tmp_path) is False


def test_restart_failed_sets_pending_then_retries_at_behind_zero(tmp_path):
    """R1: pull-succeeded-but-restart-refused persists restart-pending; a later tick at
    behind==0 retries the guarded restart and, on a verified restart, clears the flag."""
    ledger = EventLedger(tmp_path / "events.jsonl", now=lambda: 0.0)
    run1 = FakeRun({tuple(COUNT): (0, "1\n"), tuple(REVPARSE): (0, "shaY\n"),
                    tuple(RESTART): (1, "deploy-restart REFUSED: 1 run(s) running")})
    v1 = liveness.self_deploy_check(
        run=run1, active_runs=lambda: 0, http_ok=lambda: True, ledger=ledger,
        enabled=True, state_dir=tmp_path)
    assert v1 == liveness.SELF_DEPLOY_RESTART_FAILED
    assert PULL in run1.calls
    assert liveness.is_restart_pending(tmp_path) is True

    run2 = FakeRun({tuple(COUNT): (0, "0\n"), tuple(REVPARSE): (0, "shaY\n")})
    v2 = liveness.self_deploy_check(
        run=run2, active_runs=lambda: 0, http_ok=lambda: True, ledger=ledger,
        enabled=True, state_dir=tmp_path)
    assert v2 == liveness.SELF_DEPLOY_DEPLOYED
    assert RESTART in run2.calls and PULL not in run2.calls
    assert liveness.is_restart_pending(tmp_path) is False


def test_restart_pending_survives_a_second_failed_verify(tmp_path):
    """R1: restart-pending clears ONLY on a verified restart — a retry that again times
    out verification leaves the flag set and records the sha."""
    ledger = EventLedger(tmp_path / "events.jsonl", now=lambda: 0.0)
    liveness.set_restart_pending(tmp_path)
    run = FakeRun({tuple(COUNT): (0, "1\n"), tuple(REVPARSE): (0, "shaY\n")})
    verdict = liveness.self_deploy_check(
        run=run, active_runs=lambda: 0, http_ok=lambda: False, ledger=ledger,
        enabled=True, sleep=lambda d: None, monotonic=StepClock(step=30.0),
        verify_timeout_sec=60.0, state_dir=tmp_path, now=lambda: 5.0)
    assert verdict.startswith(liveness.SELF_DEPLOY_VERIFY_TIMEOUT)
    assert liveness.is_restart_pending(tmp_path) is True
    assert liveness.read_bad_shas(tmp_path) == {"shaY"}


def test_head_is_bad_guards_kickstart_onto_recorded_sha(tmp_path):
    """R1: head_is_bad is True only when current HEAD is a recorded bad sha; an
    unresolvable HEAD fails open (False) so real outages still recover."""
    liveness.append_bad_sha(tmp_path, "shaZ", now=lambda: 0.0)
    bad = FakeRun({tuple(HEAD): (0, "shaZ\n")})
    clean = FakeRun({tuple(HEAD): (0, "shaClean\n")})
    broken = FakeRun({tuple(HEAD): (128, "fatal: not a git repository")})
    assert liveness.head_is_bad(run=bad, state_dir=tmp_path) is True
    assert liveness.head_is_bad(run=clean, state_dir=tmp_path) is False
    assert liveness.head_is_bad(run=broken, state_dir=tmp_path) is False


def test_kickstart_guard_cli_prints_refuse_or_ok(monkeypatch, capsys):
    """R1: the kickstart-guard CLI prints 'refuse' when HEAD is a bad sha and 'ok'
    otherwise — the exact tokens the shell watchdog branches on."""
    monkeypatch.setattr(liveness, "head_is_bad", lambda **kw: True)
    assert liveness.main(["kickstart-guard"]) == 0
    assert capsys.readouterr().out.strip() == "refuse"
    monkeypatch.setattr(liveness, "head_is_bad", lambda **kw: False)
    liveness.main(["kickstart-guard"])
    assert capsys.readouterr().out.strip() == "ok"


def test_running_sha_drift_pulled_not_restarted_restarts(tmp_path):
    """R1: running-sha=old, on-disk HEAD=new (already pulled, behind==0) -> drift ->
    typed drift event carrying both shas -> guarded restart -> 'deployed'; no pull."""
    ledger = EventLedger(tmp_path / "events.jsonl", now=lambda: 0.0)
    liveness.write_running_sha(tmp_path, "old")
    run = FakeRun({tuple(COUNT): (0, "0\n"), tuple(HEAD): (0, "new\n"),
                   tuple(REVPARSE): (0, "new\n")})
    verdict = liveness.self_deploy_check(
        run=run, active_runs=lambda: 0, http_ok=lambda: True, ledger=ledger,
        enabled=True, sleep=lambda d: None, monotonic=FakeClock(0.0), state_dir=tmp_path,
        verify_rollback=False)
    assert verdict == liveness.SELF_DEPLOY_DEPLOYED
    assert PULL not in run.calls and RESTART in run.calls
    kinds = [r["kind"] for r in ledger.read()]
    assert kinds == ["self_deploy_running_sha_drift", "self_deploy_deployed"]
    drift = ledger.read()[0]["detail"]
    assert drift == {"running_sha": "old", "head_sha": "new"}


def test_running_sha_matches_head_is_current_no_event_no_restart(tmp_path):
    """R1 inertness regression-lock: running-sha == on-disk HEAD (behind==0) -> 'current'
    with NO event and NO restart; active-runs never consulted."""
    ledger = EventLedger(tmp_path / "events.jsonl", now=lambda: 0.0)
    liveness.write_running_sha(tmp_path, "same")
    run = FakeRun({tuple(COUNT): (0, "0\n"), tuple(HEAD): (0, "same\n")})
    consulted = []
    verdict = liveness.self_deploy_check(
        run=run, active_runs=lambda: consulted.append(1), http_ok=lambda: True,
        ledger=ledger, enabled=True, state_dir=tmp_path)
    assert verdict == liveness.SELF_DEPLOY_CURRENT
    assert consulted == [] and RESTART not in run.calls and PULL not in run.calls
    assert ledger.read() == []


def test_running_sha_drift_but_active_run_refuses_restart(tmp_path):
    """R1: drift detected but a run is active -> drift event fires yet the existing guard
    refuses -> 'active-runs', no restart."""
    ledger = EventLedger(tmp_path / "events.jsonl", now=lambda: 0.0)
    liveness.write_running_sha(tmp_path, "old")
    run = FakeRun({tuple(COUNT): (0, "0\n"), tuple(HEAD): (0, "new\n"),
                   tuple(REVPARSE): (0, "new\n")})
    verdict = liveness.self_deploy_check(
        run=run, active_runs=lambda: 1, http_ok=lambda: True, ledger=ledger,
        enabled=True, state_dir=tmp_path)
    assert verdict == liveness.SELF_DEPLOY_ACTIVE
    assert RESTART not in run.calls
    assert [r["kind"] for r in ledger.read()] == ["self_deploy_running_sha_drift"]


def test_record_startup_sha_freezes_boot_head(tmp_path):
    """R1: record_startup_sha stamps the boot HEAD; a failed rev-parse writes nothing."""
    ok = liveness.record_startup_sha(run=FakeRun({tuple(HEAD): (0, "boot1\n")}),
                                     state_dir=tmp_path)
    assert ok == "boot1" and liveness.read_running_sha(tmp_path) == "boot1"
    none = liveness.record_startup_sha(run=FakeRun({tuple(HEAD): (128, "")}),
                                       state_dir=tmp_path / "empty")
    assert none is None and liveness.read_running_sha(tmp_path / "empty") is None
