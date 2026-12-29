"""Tests for the wire-deploy-verify-rollback-dark wiring (DEPLOY_VERIFY_ROLLBACK).

SIMULATION R1 (server restart mid-run / bad deploy): a verified self-deploy records a
B33 pending-deploy entry, and the separate watchdog deploy-verify pass resolves it
(healthy -> cleared; unhealthy past deadline -> rollback to the pre-pull HEAD). With
the knob off, self_deploy_check is byte-identical and the pass only emits a typed skip.
Hermetic — tmp_path files, the existing FakeRun seam, injected http/clock, no network.
"""
import pytest

from loom import deploy_verify, liveness
from loom.config import config, reset_config
from loom.core.events import EventLedger
from tests.test_liveness import COUNT, FETCH, PULL, RESTART, FakeRun

pytestmark = pytest.mark.unit

REV_ORIGIN = ["git", "rev-parse", "origin/main"]
REV_HEAD = ["git", "rev-parse", "HEAD"]


def _ledger(tmp_path):
    return EventLedger(tmp_path / "events.jsonl")


def _kinds(ledger):
    return [r["kind"] for r in ledger.read()]


def _self_deploy(run, tmp_path, ledger, **kw):
    return liveness.self_deploy_check(
        run=run, enabled=True, active_runs=lambda: 0, http_ok=lambda: True,
        sleep=lambda d: None, monotonic=lambda: 0.0, state_dir=tmp_path,
        ledger=ledger, **kw)


def _record(tmp_path, ledger):
    deploy_verify.record_pending_deploy("shaNEW", "shaOLD", state_dir=tmp_path,
                                        now=lambda: 0.0, ledger=ledger)


def test_knob_defaults_on_and_off_tokens_honoured(monkeypatch):
    """SIMULATION R1: DEPLOY_VERIFY_ROLLBACK is a default-on Config knob; unset/blank = on, false/0/no/off = off."""
    monkeypatch.delenv("DEPLOY_VERIFY_ROLLBACK", raising=False)
    reset_config()
    assert config().deploy_verify_rollback is True
    for token in ("", "   "):
        monkeypatch.setenv("DEPLOY_VERIFY_ROLLBACK", token)
        reset_config()
        assert config().deploy_verify_rollback is True
    for token in ("0", "false", "no", "off", "OFF", " False "):
        monkeypatch.setenv("DEPLOY_VERIFY_ROLLBACK", token)
        reset_config()
        assert config().deploy_verify_rollback is False


def test_on_verified_deploy_records_pending(tmp_path):
    """SIMULATION R1: knob on -> pre-pull HEAD is read and a pending entry is recorded."""
    ledger = _ledger(tmp_path)
    run = FakeRun({tuple(COUNT): (0, "3\n"), tuple(REV_ORIGIN): (0, "shaNEW\n"),
                   tuple(REV_HEAD): (0, "shaOLD\n")})
    verdict = _self_deploy(run, tmp_path, ledger, verify_rollback=True, now=lambda: 1000.0)
    assert verdict == liveness.SELF_DEPLOY_DEPLOYED
    assert run.calls == [FETCH, COUNT, REV_ORIGIN, REV_HEAD, PULL, RESTART]
    record = deploy_verify.read_pending_deploy(tmp_path)
    assert record.deployed_sha == "shaNEW"
    assert record.predecessor_sha == "shaOLD"
    assert record.verify_by == 1000.0 + deploy_verify.DEPLOY_VERIFY_BY_SEC
    assert record.status == "pending"
    assert _kinds(ledger) == ["self_deploy_deployed", "deploy_verify_pending_recorded"]


def test_on_unhealthy_past_deadline_rolls_back(tmp_path):
    """SIMULATION R1: unhealthy past verify_by -> reset to predecessor, restart, bad-sha."""
    ledger = _ledger(tmp_path)
    _record(tmp_path, ledger)
    run = FakeRun({})
    verdict = liveness.deploy_verify_pass(enabled=True, http_ok=lambda: False, run=run,
                                          state_dir=tmp_path, now=lambda: 10_000.0,
                                          ledger=ledger)
    assert verdict == "rolled-back"
    assert run.calls == [["git", "reset", "--hard", "shaOLD"], RESTART]
    kinds = _kinds(ledger)
    assert "deploy_verify_rolled_back" in kinds
    assert "deploy_verify_pending_cleared" in kinds
    assert deploy_verify.read_pending_deploy(tmp_path) is None
    assert "shaNEW" in liveness.read_bad_shas(tmp_path)


def test_on_healthy_clears_without_rollback(tmp_path):
    """SIMULATION R1: healthy -> verified and cleared, no git/restart."""
    ledger = _ledger(tmp_path)
    _record(tmp_path, ledger)
    run = FakeRun({})
    verdict = liveness.deploy_verify_pass(enabled=True, http_ok=lambda: True, run=run,
                                          state_dir=tmp_path, now=lambda: 10_000.0,
                                          ledger=ledger)
    assert verdict == "verified"
    assert run.calls == []
    kinds = _kinds(ledger)
    assert "deploy_verify_verified" in kinds
    assert "deploy_verify_pending_cleared" in kinds
    assert "deploy_verify_rolled_back" not in kinds
    assert deploy_verify.read_pending_deploy(tmp_path) is None


def test_on_unhealthy_inside_deadline_stays_pending(tmp_path):
    """SIMULATION R1: unhealthy before verify_by -> record stays pending, nothing cleared."""
    ledger = _ledger(tmp_path)
    _record(tmp_path, ledger)
    run = FakeRun({})
    verdict = liveness.deploy_verify_pass(enabled=True, http_ok=lambda: False, run=run,
                                          state_dir=tmp_path, now=lambda: 10.0,
                                          ledger=ledger)
    assert verdict == "pending"
    assert run.calls == []
    assert deploy_verify.read_pending_deploy(tmp_path).status == "pending"
    assert "deploy_verify_pending_cleared" not in _kinds(ledger)


def test_off_self_deploy_sequence_identical(tmp_path, monkeypatch):
    """SIMULATION R1: knob explicitly off -> today's exact run() calls and events."""
    monkeypatch.setenv("DEPLOY_VERIFY_ROLLBACK", "false")
    reset_config()
    ledger = _ledger(tmp_path)
    run = FakeRun({tuple(COUNT): (0, "3\n"), tuple(REV_ORIGIN): (0, "shaNEW\n"),
                   tuple(REV_HEAD): (0, "shaOLD\n")})
    verdict = _self_deploy(run, tmp_path, ledger, now=lambda: 1000.0)
    assert verdict == liveness.SELF_DEPLOY_DEPLOYED
    assert run.calls == [FETCH, COUNT, REV_ORIGIN, PULL, RESTART]
    assert _kinds(ledger) == ["self_deploy_deployed"]
    assert not (tmp_path / deploy_verify.PENDING_DEPLOY_FILE).exists()


def test_off_pass_is_noop(tmp_path, monkeypatch):
    """SIMULATION R1: knob explicitly off -> the pass emits only a typed disabled skip."""
    monkeypatch.setenv("DEPLOY_VERIFY_ROLLBACK", "off")
    reset_config()
    ledger = _ledger(tmp_path)
    _record(tmp_path, ledger)
    run = FakeRun({})
    verdict = liveness.deploy_verify_pass(http_ok=lambda: False, run=run,
                                          state_dir=tmp_path, now=lambda: 10_000.0,
                                          ledger=ledger)
    assert verdict == liveness.DEPLOY_VERIFY_PASS_DISABLED
    assert run.calls == []
    assert deploy_verify.read_pending_deploy(tmp_path).status == "pending"
    events = ledger.read()
    assert events[-1]["kind"] == "deploy_verify_pass_skipped"
    assert events[-1]["detail"]["reason"] == "disabled"
    assert "deploy_verify_rolled_back" not in _kinds(ledger)


def test_on_record_skipped_predecessor_unresolved(tmp_path):
    """SIMULATION R1: a failed HEAD read -> typed record skip, no pending file."""
    ledger = _ledger(tmp_path)
    run = FakeRun({tuple(COUNT): (0, "3\n"), tuple(REV_ORIGIN): (0, "shaNEW\n"),
                   tuple(REV_HEAD): (1, "")})
    verdict = _self_deploy(run, tmp_path, ledger, verify_rollback=True)
    assert verdict == liveness.SELF_DEPLOY_DEPLOYED
    assert not (tmp_path / deploy_verify.PENDING_DEPLOY_FILE).exists()
    last = ledger.read()[-1]
    assert last["kind"] == "deploy_verify_record_skipped"
    assert last["detail"]["reason"] == "predecessor_unresolved"


def test_on_record_skipped_predecessor_equals_target(tmp_path):
    """SIMULATION R1: a restart-pending retry at behind==0 (HEAD == target) -> typed skip."""
    ledger = _ledger(tmp_path)
    liveness.set_restart_pending(tmp_path)
    run = FakeRun({tuple(COUNT): (0, "0\n"), tuple(REV_ORIGIN): (0, "shaX\n"),
                   tuple(REV_HEAD): (0, "shaX\n")})
    verdict = _self_deploy(run, tmp_path, ledger, verify_rollback=True)
    assert verdict == liveness.SELF_DEPLOY_DEPLOYED
    assert not (tmp_path / deploy_verify.PENDING_DEPLOY_FILE).exists()
    last = ledger.read()[-1]
    assert last["kind"] == "deploy_verify_record_skipped"
    assert last["detail"]["reason"] == "predecessor_equals_target"


def test_on_pass_resolve_error_is_typed(tmp_path):
    """SIMULATION R1: a malformed record -> typed resolve_error skip, record left in place."""
    ledger = _ledger(tmp_path)
    path = tmp_path / deploy_verify.PENDING_DEPLOY_FILE
    path.write_text("not json")
    run = FakeRun({})
    verdict = liveness.deploy_verify_pass(enabled=True, http_ok=lambda: False, run=run,
                                          state_dir=tmp_path, now=lambda: 10_000.0,
                                          ledger=ledger)
    assert verdict == liveness.DEPLOY_VERIFY_PASS_ERROR
    last = ledger.read()[-1]
    assert last["kind"] == "deploy_verify_pass_skipped"
    assert last["detail"]["reason"] == "resolve_error"
    assert path.exists()


def test_on_pass_no_pending(tmp_path):
    """SIMULATION R1: no record -> typed no-pending verdict."""
    ledger = _ledger(tmp_path)
    verdict = liveness.deploy_verify_pass(enabled=True, http_ok=lambda: True,
                                          run=FakeRun({}), state_dir=tmp_path,
                                          now=lambda: 10_000.0, ledger=ledger)
    assert verdict == "no-pending"
    assert "deploy_verify_no_pending" in _kinds(ledger)


def test_cli_deploy_verify_prints_token(monkeypatch, capsys):
    """SIMULATION R1: `python -m loom.liveness deploy-verify` prints the pass token."""
    import loom.config as config_mod

    monkeypatch.setattr(config_mod, "load_dotenv", lambda: None)
    monkeypatch.setattr(liveness, "deploy_verify_pass", lambda: "disabled")
    assert liveness.main(["deploy-verify"]) == 0
    assert capsys.readouterr().out.strip() == "disabled"


def test_default_on_self_deploy_records_pending(tmp_path, monkeypatch):
    """SIMULATION R1: knob unset (default-on) -> a verified self-deploy records a pending entry."""
    monkeypatch.delenv("DEPLOY_VERIFY_ROLLBACK", raising=False)
    reset_config()
    ledger = _ledger(tmp_path)
    run = FakeRun({tuple(COUNT): (0, "3\n"), tuple(REV_ORIGIN): (0, "shaNEW\n"),
                   tuple(REV_HEAD): (0, "shaOLD\n")})
    verdict = _self_deploy(run, tmp_path, ledger, now=lambda: 1000.0)
    assert verdict == liveness.SELF_DEPLOY_DEPLOYED
    assert run.calls == [FETCH, COUNT, REV_ORIGIN, REV_HEAD, PULL, RESTART]
    assert deploy_verify.read_pending_deploy(tmp_path).predecessor_sha == "shaOLD"
    assert "deploy_verify_pending_recorded" in _kinds(ledger)


def test_default_on_pass_rolls_back_unhealthy_past_deadline(tmp_path, monkeypatch):
    """SIMULATION R1: knob unset (default-on) -> unhealthy past verify_by rolls back."""
    monkeypatch.delenv("DEPLOY_VERIFY_ROLLBACK", raising=False)
    reset_config()
    ledger = _ledger(tmp_path)
    _record(tmp_path, ledger)
    run = FakeRun({})
    verdict = liveness.deploy_verify_pass(http_ok=lambda: False, run=run,
                                          state_dir=tmp_path, now=lambda: 10_000.0,
                                          ledger=ledger)
    assert verdict == "rolled-back"
    assert run.calls == [["git", "reset", "--hard", "shaOLD"], RESTART]
    assert "deploy_verify_rolled_back" in _kinds(ledger)
