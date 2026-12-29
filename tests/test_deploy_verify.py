"""loom.deploy_verify — B33 deploy verify/rollback outliving the deploy.

SIMULATION R1 (server restart/recovery family): a self-deploy that never comes up
healthy is rolled back to its predecessor by an OUT-OF-PROCESS resolver reading a
persisted pending-deploy record; a healthy deploy is marked verified. Hermetic —
real files in tmp_path, fake http_ok/run/clock seams, no network, no real waits.
"""
import pytest
from pydantic import ValidationError

from loom import deploy_verify as dv
from loom.core.events import EventLedger

pytestmark = pytest.mark.unit


class FakeRun:
    """Injectable subprocess seam: maps exact argv -> (code, output); records calls."""

    def __init__(self, results=None):
        self._results = {tuple(k): v for k, v in (results or {}).items()}
        self.calls = []

    def __call__(self, cmd):
        self.calls.append(list(cmd))
        return self._results.get(tuple(cmd), (0, ""))


def _ledger(tmp_path):
    return EventLedger(tmp_path / "events.jsonl")


def _kinds(ledger):
    return [r["kind"] for r in ledger.read()]


def test_record_round_trips_and_computes_deadline(tmp_path):
    """R1: record persists typed fields and an absolute verify-by = now + window."""
    rec = dv.record_pending_deploy("shaNEW", "shaOLD", verify_by_sec=300.0,
                                   state_dir=tmp_path, now=lambda: 1000.0,
                                   ledger=_ledger(tmp_path))
    assert rec.verify_by == 1300.0
    back = dv.read_pending_deploy(tmp_path)
    assert (back.deployed_sha, back.predecessor_sha, back.status) == (
        "shaNEW", "shaOLD", dv.STATUS_PENDING)


def test_healthy_deploy_marked_verified(tmp_path):
    """R1: a healthy deploy ends verified; never touches git/restart."""
    ledger = _ledger(tmp_path)
    dv.record_pending_deploy("shaNEW", "shaOLD", state_dir=tmp_path, now=lambda: 0.0, ledger=ledger)
    run = FakeRun()
    verdict = dv.resolve_pending_deploy(http_ok=lambda: True, run=run, state_dir=tmp_path,
                                        now=lambda: 10_000.0, ledger=ledger)
    assert verdict == dv.DEPLOY_VERIFY_VERIFIED
    assert dv.read_pending_deploy(tmp_path).status == dv.STATUS_VERIFIED
    assert run.calls == []
    assert "deploy_verify_verified" in _kinds(ledger)


def test_never_healthy_past_deadline_rolls_back_to_predecessor(tmp_path):
    """R1: a deploy that never becomes healthy, past its deadline, is rolled back to the
    predecessor sha, marked rolled-back, and the bad sha is refused thereafter."""
    ledger = _ledger(tmp_path)
    dv.record_pending_deploy("shaNEW", "shaOLD", verify_by_sec=300.0, state_dir=tmp_path,
                             now=lambda: 0.0, ledger=ledger)
    run = FakeRun()
    verdict = dv.resolve_pending_deploy(http_ok=lambda: False, run=run, state_dir=tmp_path,
                                        now=lambda: 999.0, ledger=ledger)
    assert verdict == dv.DEPLOY_VERIFY_ROLLED_BACK
    assert dv.read_pending_deploy(tmp_path).status == dv.STATUS_ROLLED_BACK
    assert ["git", "reset", "--hard", "shaOLD"] in run.calls
    assert ["make", "deploy-restart"] in run.calls
    from loom.liveness import read_bad_shas
    assert "shaNEW" in read_bad_shas(tmp_path)
    assert "deploy_verify_rolled_back" in _kinds(ledger)


def test_unhealthy_before_deadline_stays_pending(tmp_path):
    """R1: unhealthy but before the deadline -> stays pending, no rollback, loud event."""
    ledger = _ledger(tmp_path)
    dv.record_pending_deploy("shaNEW", "shaOLD", verify_by_sec=300.0, state_dir=tmp_path,
                             now=lambda: 0.0, ledger=ledger)
    run = FakeRun()
    verdict = dv.resolve_pending_deploy(http_ok=lambda: False, run=run, state_dir=tmp_path,
                                        now=lambda: 100.0, ledger=ledger)
    assert verdict == dv.DEPLOY_VERIFY_HEALTH_MISS
    assert dv.read_pending_deploy(tmp_path).status == dv.STATUS_PENDING
    assert run.calls == []
    assert "deploy_verify_health_miss" in _kinds(ledger)


def test_no_pending_record_is_a_loud_noop(tmp_path):
    """R1: no record -> no-pending verdict with a typed skip event."""
    ledger = _ledger(tmp_path)
    verdict = dv.resolve_pending_deploy(http_ok=lambda: True, run=FakeRun(),
                                        state_dir=tmp_path, now=lambda: 0.0, ledger=ledger)
    assert verdict == dv.DEPLOY_VERIFY_NO_PENDING
    assert _kinds(ledger) == ["deploy_verify_no_pending"]


def test_already_resolved_record_is_not_reacted(tmp_path):
    """R1: an already-verified record is never rolled back on a later tick."""
    ledger = _ledger(tmp_path)
    dv.record_pending_deploy("shaNEW", "shaOLD", state_dir=tmp_path, now=lambda: 0.0, ledger=ledger)
    dv.resolve_pending_deploy(http_ok=lambda: True, run=FakeRun(), state_dir=tmp_path,
                              now=lambda: 1.0, ledger=ledger)
    run = FakeRun()
    verdict = dv.resolve_pending_deploy(http_ok=lambda: False, run=run, state_dir=tmp_path,
                                        now=lambda: 10_000.0, ledger=ledger)
    assert verdict == dv.DEPLOY_VERIFY_ALREADY_RESOLVED
    assert run.calls == []


def test_rollback_command_failure_is_loud(tmp_path):
    """R1: a failing rollback command -> rollback-failed, record NOT marked rolled-back."""
    ledger = _ledger(tmp_path)
    dv.record_pending_deploy("shaNEW", "shaOLD", verify_by_sec=1.0, state_dir=tmp_path,
                             now=lambda: 0.0, ledger=ledger)
    run = FakeRun({("git", "reset", "--hard", "shaOLD"): (1, "boom")})
    verdict = dv.resolve_pending_deploy(http_ok=lambda: False, run=run, state_dir=tmp_path,
                                        now=lambda: 999.0, ledger=ledger)
    assert verdict == dv.DEPLOY_VERIFY_ROLLBACK_FAILED
    assert dv.read_pending_deploy(tmp_path).status == dv.STATUS_PENDING
    assert "deploy_verify_rollback_failed" in _kinds(ledger)


def test_malformed_record_fails_loud(tmp_path):
    """R1: a malformed record fails loud, never silently repaired."""
    dv.pending_deploy_path(tmp_path).write_text("{not json", encoding="utf-8")
    with pytest.raises(ValidationError):
        dv.read_pending_deploy(tmp_path)


def test_clear_removes_record(tmp_path):
    """R1: clear removes the record."""
    dv.record_pending_deploy("shaNEW", "shaOLD", state_dir=tmp_path, now=lambda: 0.0,
                             ledger=_ledger(tmp_path))
    dv.clear_pending_deploy(tmp_path)
    assert dv.read_pending_deploy(tmp_path) is None
