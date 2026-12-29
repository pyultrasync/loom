"""The watchdog entrypoints (liveness.main, findings.main) load the settings file
through the shared load_env() helper, with process env winning and nothing leaking
past the test. SIMULATION nearest matrix row: R1."""
import os

import dotenv
import pytest

import loom.config as config_mod
from loom import findings, liveness
from loom.config import reset_config

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _fresh_config():
    reset_config()
    yield
    reset_config()


def _settings_file(m, tmp_path, line):
    env_file = tmp_path / ".env"
    env_file.write_text(line + "\n")
    m.setattr(config_mod, "load_dotenv", lambda: dotenv.load_dotenv(env_file))


def _clear(m, key):
    m.setenv(key, "placeholder")
    m.delenv(key)


def test_liveness_main_loads_env(monkeypatch):
    """SIMULATION R1: liveness.main() calls load_env() once."""
    calls = []
    monkeypatch.setattr(config_mod, "load_env", lambda: calls.append(True))
    monkeypatch.setattr(liveness, "self_deploy_check", lambda **_kw: "x")
    assert liveness.main(["self-deploy"]) == 0
    assert calls == [True]


def test_liveness_self_deploy_reads_verify_window_from_settings_file(monkeypatch, tmp_path):
    """SIMULATION R1: a settings-file-only WATCHDOG_VERIFY_SEC reaches self_deploy_check."""
    seen = []
    _clear(monkeypatch, "WATCHDOG_VERIFY_SEC")
    _settings_file(monkeypatch, tmp_path, "WATCHDOG_VERIFY_SEC=900")
    monkeypatch.setattr(liveness, "self_deploy_check",
                        lambda **kw: seen.append(kw["verify_timeout_sec"]) or "ok")
    liveness.main(["self-deploy"])
    assert seen == [900.0]


def test_liveness_env_verify_window_beats_settings_file(monkeypatch, tmp_path):
    """SIMULATION R1: process env WATCHDOG_VERIFY_SEC wins over the settings file."""
    seen = []
    monkeypatch.setenv("WATCHDOG_VERIFY_SEC", "120")
    _settings_file(monkeypatch, tmp_path, "WATCHDOG_VERIFY_SEC=900")
    monkeypatch.setattr(liveness, "self_deploy_check",
                        lambda **kw: seen.append(kw["verify_timeout_sec"]) or "ok")
    liveness.main(["self-deploy"])
    assert seen == [120.0]


def test_liveness_loaded_values_do_not_leak(monkeypatch, tmp_path):
    """SIMULATION R1: values loaded from the settings file do not outlive the test."""
    with monkeypatch.context() as m:
        _clear(m, "WATCHDOG_VERIFY_SEC")
        _settings_file(m, tmp_path, "WATCHDOG_VERIFY_SEC=900")
        m.setattr(liveness, "self_deploy_check", lambda **_kw: "ok")
        liveness.main(["self-deploy"])
    assert "WATCHDOG_VERIFY_SEC" not in os.environ


def test_findings_main_loads_env(monkeypatch, tmp_path):
    """SIMULATION R1: findings.main() calls load_env() once."""
    calls = []
    monkeypatch.setattr(config_mod, "load_env", lambda: calls.append(True))
    assert findings.main(ledger_path=tmp_path / "f.jsonl") == 0
    assert calls == [True]


def test_findings_main_reads_ledger_path_from_settings_file(monkeypatch, tmp_path):
    """SIMULATION R1: a settings-file-only GRAPH_CHECKPOINT_PATH moves the ledger path."""
    seen = []
    _clear(monkeypatch, "GRAPH_CHECKPOINT_PATH")
    _settings_file(monkeypatch, tmp_path, f"GRAPH_CHECKPOINT_PATH={tmp_path}/sf/checkpoints.sqlite")
    monkeypatch.setattr(findings, "recurrence_tick", lambda path, **_kw: seen.append(path)
                        or findings.RecurrenceResult(proposals=[], skipped_malformed=0))
    assert findings.main() == 0
    assert seen == [tmp_path / "sf" / "findings.jsonl"]


def test_findings_env_ledger_path_beats_settings_file(monkeypatch, tmp_path):
    """SIMULATION R1: process env GRAPH_CHECKPOINT_PATH wins over the settings file."""
    seen = []
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "env" / "checkpoints.sqlite"))
    _settings_file(monkeypatch, tmp_path, f"GRAPH_CHECKPOINT_PATH={tmp_path}/sf/checkpoints.sqlite")
    monkeypatch.setattr(findings, "recurrence_tick", lambda path, **_kw: seen.append(path)
                        or findings.RecurrenceResult(proposals=[], skipped_malformed=0))
    assert findings.main() == 0
    assert seen == [tmp_path / "env" / "findings.jsonl"]


def test_findings_loaded_values_do_not_leak(monkeypatch, tmp_path):
    """SIMULATION R1: values loaded from the settings file do not outlive the test."""
    before = os.environ.get("GRAPH_CHECKPOINT_PATH")
    with monkeypatch.context() as m:
        _clear(m, "GRAPH_CHECKPOINT_PATH")
        _settings_file(m, tmp_path, f"GRAPH_CHECKPOINT_PATH={tmp_path}/sf/checkpoints.sqlite")
        m.setattr(findings, "recurrence_tick", lambda _path, **_kw:
                  findings.RecurrenceResult(proposals=[], skipped_malformed=0))
        assert findings.main() == 0
    assert os.environ.get("GRAPH_CHECKPOINT_PATH") == before
