"""Slow-tier mechanism lock (loom-slow-tier-mechanism). SIM: test-infra."""

import shlex
import tomllib
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[1]


def _pyproject() -> dict:
    return tomllib.loads((_ROOT / "pyproject.toml").read_text(encoding="utf-8"))


def _ci() -> dict:
    return yaml.safe_load((_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))


def _steps() -> list[dict]:
    return _ci()["jobs"]["unit"]["steps"]


def _step(name: str) -> dict:
    return next(s for s in _steps() if s.get("name") == name)


def test_slow_marker_registered():
    """SIM test-infra: the `slow` marker is declared in the pytest marker registry."""
    markers = _pyproject()["tool"]["pytest"]["ini_options"]["markers"]
    assert any(m.split(":")[0].strip() == "slow" for m in markers)


def test_default_addopts_exclude_slow():
    """SIM test-infra: default addopts deselect the slow tier."""
    opts = shlex.split(_pyproject()["tool"]["pytest"]["ini_options"]["addopts"])
    i = opts.index("-m")
    assert opts[i + 1] == "not slow"


def test_ci_default_step_excludes_slow():
    """SIM test-infra: CI's default unit step excludes slow tests explicitly."""
    assert _step("Hermetic unit suite")["run"] == 'uv run pytest -q -m "unit and not slow"'


def test_ci_slow_step_after_default_and_tolerates_exit_5():
    """SIM test-infra: the slow-tier step follows the default step and treats exit 5 as ok."""
    names = [s.get("name") for s in _steps()]
    assert names.index("Slow tier") == names.index("Hermetic unit suite") + 1
    lines = [line.strip() for line in _step("Slow tier")["run"].splitlines()]
    assert 'uv run pytest -q -m "unit and slow"' in lines
    assert "set +e" in lines
    assert (
        'if [ "$rc" -eq 5 ]; then echo "slow tier: no tests marked slow yet"; exit 0; fi' in lines
    )
