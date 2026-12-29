"""B60 loom-obs-clean behavior scenarios — uc-program-glance / uc-cli-twin.

Use-case battery. Both scenarios are behavior-based:
they execute the real target surface (render_programs_list HTML / `loom.plan
status` CLI) against the repo checkout and go GREEN, pass the deterministic
authoring gate (no source-as-text), and go RED with detail under a seeded break
(a checkout whose loom package lacks the surface).
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from loom.battery.authoring_gate import scan_scenario_source
from loom.battery.scenario import verify_can_fail

pytestmark = pytest.mark.slow

_REPO_ROOT = Path(__file__).resolve().parents[1]
_BATTERY_DIR = _REPO_ROOT / "battery" / "loom-obs-clean"
_MODULES = ["scenario_01_uc-program-glance.py", "scenario_02_uc-cli-twin.py"]
_IDS = {
    "scenario_01_uc-program-glance.py": "uc-program-glance",
    "scenario_02_uc-cli-twin.py": "uc-cli-twin",
}


def _load(filename: str):
    path = _BATTERY_DIR / filename
    spec = importlib.util.spec_from_file_location(f"obsclean_{path.stem}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def broken_checkout(tmp_path: Path) -> Path:
    """A checkout whose loom package lacks the observability surface: importing
    the renderer / running the CLI fails, so a live scenario goes RED."""
    (tmp_path / "loom").mkdir()
    (tmp_path / "loom" / "__init__.py").write_text("", encoding="utf-8")
    return tmp_path


@pytest.mark.unit
@pytest.mark.parametrize("filename", _MODULES)
def test_authoring_gate_clean_and_id_preserved(filename: str) -> None:
    """SIMULATION B60: authoring gate passes; original scenario id + shipped kept."""
    module = _load(filename)
    source = (_BATTERY_DIR / filename).read_text(encoding="utf-8")
    assert scan_scenario_source(source).ok
    assert module.SCENARIO.scenario_id == _IDS[filename]
    assert module.SCENARIO.shipped is True


@pytest.mark.unit
@pytest.mark.parametrize("filename", _MODULES)
def test_scenario_green_against_repo(filename: str) -> None:
    """B60: each scenario executes the real surface and is GREEN on the repo."""
    scenario = _load(filename).SCENARIO
    assert scenario.check(_REPO_ROOT) is True


@pytest.mark.unit
@pytest.mark.parametrize("filename", _MODULES)
def test_scenario_red_under_seeded_break(filename: str, broken_checkout: Path) -> None:
    """B60 battery-seeded-failure-verification: RED with detail under a seeded
    break (a checkout lacking the surface)."""
    scenario = _load(filename).SCENARIO
    result = verify_can_fail(
        scenario, checkout_path=_REPO_ROOT, seed_break=lambda _c: broken_checkout
    )
    assert result.status == "red"
    assert result.detail.strip()
