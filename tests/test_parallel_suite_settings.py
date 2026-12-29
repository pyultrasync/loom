"""Parallel-suite settings lock: pyproject's pytest addopts declare a bounded xdist
worker count and by-file distribution (loom-parallel-suite-by-file). SIM: test-infra."""

import shlex
import tomllib
from pathlib import Path

import pytest

_PYPROJECT = Path(__file__).resolve().parents[1] / "pyproject.toml"


def _addopts() -> list[str]:
    data = tomllib.loads(_PYPROJECT.read_text(encoding="utf-8"))
    return shlex.split(data["tool"]["pytest"]["ini_options"]["addopts"])


@pytest.mark.unit
def test_addopts_declare_bounded_workers_by_file():
    """SIM test-infra: exact declared worker count and loadfile distribution."""
    assert _addopts() == ["-n", "4", "--dist", "loadfile", "-m", "not slow"]


@pytest.mark.unit
def test_worker_count_is_fixed_integer_not_auto():
    """SIM test-infra: worker bound is a fixed integer, never machine-dependent."""
    opts = _addopts()
    count = opts[opts.index("-n") + 1]
    assert count.isdigit() and int(count) == 4


@pytest.mark.unit
def test_pytest_xdist_declared_dependency():
    """SIM test-infra: the parallel runner is a declared dependency."""
    data = tomllib.loads(_PYPROJECT.read_text(encoding="utf-8"))
    declared = data["project"]["dependencies"] + data["dependency-groups"]["dev"]
    names = [req.split(">")[0].split("=")[0].split("<")[0].strip() for req in declared]
    assert "pytest-xdist" in names
