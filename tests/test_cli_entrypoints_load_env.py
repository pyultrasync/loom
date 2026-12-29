"""The quota-calibration and battery-runner entrypoints load the settings file.

SIMULATION nearest matrix row: scenario 5.

Regression: ``python -m loom.quota_calibration`` and ``python -m loom.battery``
skipped ``load_env``, so config() ignored the settings file (RUN_BUDGET_TOKENS,
GRAPH_CHECKPOINT_PATH) when run by hand. These tests lock the call and the
precedence (process env beats the settings file). load_dotenv is redirected to a
tmp_path file (or load_env is patched) so the real repo .env is never read.
"""

import json
from pathlib import Path

import dotenv
import pytest

import loom.config as config_mod
import loom.quota_calibration as Q
from loom.battery import __main__ as runner
from loom.battery.fixture import build_fixture_repo
from loom.config import reset_config
from loom.core.events import event_battery_expected_fail_excluded

pytestmark = pytest.mark.unit

_GREEN = (
    "from loom.battery.scenario import Scenario\n"
    "SCENARIO = Scenario(program_id='p', scenario_id='green-one', theme='t',\n"
    "                    check=lambda path: (path / 'ai_sema' / 'track.py').exists())\n"
)
_MARKED_RED = (
    "from loom.battery.scenario import Scenario\n"
    "SCENARIO = Scenario(program_id='p', scenario_id='red-marked', theme='t',\n"
    "                    check=lambda path: (path / 'ai_sema' / 'nope.py').exists(),\n"
    "                    expected_fail_reason='feature not built yet (B60)')\n"
)


@pytest.fixture(autouse=True)
def _fresh_config():
    reset_config()
    yield
    reset_config()


def _settings_file(monkeypatch, tmp_path, body):
    env_file = tmp_path / ".env"
    env_file.write_text(body)
    monkeypatch.setattr(config_mod, "load_dotenv", lambda: dotenv.load_dotenv(env_file))


def _track(monkeypatch, *keys):
    # setenv first so monkeypatch records the original and teardown removes the
    # key dotenv writes.
    for k in keys:
        monkeypatch.setenv(k, "placeholder")
        monkeypatch.delenv(k)


def _quota_env(monkeypatch, tmp_path):
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "q" / "checkpoints.sqlite"))
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/q.db")


def _battery_root(tmp_path: Path, files: dict[str, str]) -> Path:
    root = tmp_path / "battery"
    prog = root / "p"
    prog.mkdir(parents=True, exist_ok=True)
    for name, src in files.items():
        (prog / name).write_text(src, encoding="utf-8")
    return root


def _run_marked_red(tmp_path: Path) -> int:
    root = _battery_root(tmp_path, {"scenario_01_a.py": _MARKED_RED})
    checkout = build_fixture_repo(tmp_path / "plumtrack")
    return runner.main(["run", "--program", "p", "--repo", str(checkout)], battery_root=root)


def test_quota_main_calls_load_env(monkeypatch, tmp_path):
    """SIMULATION nearest matrix row: scenario 5 — quota main() calls load_env once."""
    _quota_env(monkeypatch, tmp_path)
    _track(monkeypatch, "RUN_BUDGET_TOKENS")
    calls = []
    monkeypatch.setattr(Q, "load_env", lambda: calls.append(True))
    assert Q.main([]) == 0
    assert calls == [True]


def test_quota_main_reads_cap_from_settings_file(monkeypatch, tmp_path, capsys):
    """SIMULATION nearest matrix row: scenario 5 — the settings-file
    RUN_BUDGET_TOKENS reaches the reported in-force cap."""
    _quota_env(monkeypatch, tmp_path)
    _track(monkeypatch, "RUN_BUDGET_TOKENS")
    _settings_file(monkeypatch, tmp_path, "RUN_BUDGET_TOKENS=1234\n")
    assert Q.main([]) == 0
    assert "in_force_cap=1234" in capsys.readouterr().out


def test_quota_env_cap_beats_settings_file(monkeypatch, tmp_path, capsys):
    """SIMULATION nearest matrix row: scenario 5 — process env wins over the
    settings file (load_dotenv without override)."""
    _quota_env(monkeypatch, tmp_path)
    monkeypatch.setenv("RUN_BUDGET_TOKENS", "999")
    _settings_file(monkeypatch, tmp_path, "RUN_BUDGET_TOKENS=1234\n")
    Q.main([])
    assert "in_force_cap=999" in capsys.readouterr().out


def test_battery_main_calls_load_env(monkeypatch, tmp_path):
    """SIMULATION nearest matrix row: scenario 5 — battery main() calls load_env once."""
    calls = []
    monkeypatch.setattr(runner, "load_env", lambda: calls.append(True))
    root = _battery_root(tmp_path, {"scenario_01_a.py": _GREEN})
    checkout = build_fixture_repo(tmp_path / "plumtrack")
    assert runner.main(["run", "--program", "p", "--repo", str(checkout)], battery_root=root) == 0
    assert calls == [True]


def test_battery_main_reads_checkpoint_path_from_settings_file(monkeypatch, tmp_path):
    """SIMULATION nearest matrix row: scenario 5 — the settings-file
    GRAPH_CHECKPOINT_PATH places the default events ledger."""
    _track(monkeypatch, "GRAPH_CHECKPOINT_PATH")
    ck = tmp_path / "from-file" / "checkpoints.sqlite"
    _settings_file(monkeypatch, tmp_path, f"GRAPH_CHECKPOINT_PATH={ck}\n")
    assert _run_marked_red(tmp_path) == 0
    ledger = tmp_path / "from-file" / "events.jsonl"
    assert ledger.exists()
    rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 1
    assert rows[0]["kind"] == event_battery_expected_fail_excluded


def test_battery_env_checkpoint_path_beats_settings_file(monkeypatch, tmp_path):
    """SIMULATION nearest matrix row: scenario 5 — process env wins over the
    settings file (load_dotenv without override)."""
    monkeypatch.setenv("GRAPH_CHECKPOINT_PATH", str(tmp_path / "from-env" / "checkpoints.sqlite"))
    ck = tmp_path / "from-file" / "checkpoints.sqlite"
    _settings_file(monkeypatch, tmp_path, f"GRAPH_CHECKPOINT_PATH={ck}\n")
    assert _run_marked_red(tmp_path) == 0
    assert (tmp_path / "from-env" / "events.jsonl").exists()
    assert not (tmp_path / "from-file" / "events.jsonl").exists()
