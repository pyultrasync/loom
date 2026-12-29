"""The B59 probe loop must arm from the repo alone (transferability doctrine).

A fresh clone could not arm the loop: its settings, brief, and inputs lived only
in untracked machine-local files. This locks both halves — every setting the loop
reads is declared in .env.example, and no committed loop input carries an absolute
path — and is fail-forward: a newly committed brief of the same shape is scanned
too. No direct SIMULATION row (config-portability guard around B59 / E13-E14).
"""

import json
import re
import subprocess
from pathlib import Path

import pytest
from dotenv import dotenv_values

pytestmark = pytest.mark.unit

_REPO_ROOT = Path(__file__).resolve().parent.parent
_ENV_EXAMPLE = _REPO_ROOT / ".env.example"

# Exactly the env knobs loom/rerun_bindings.build_bindings reads via config()
# (loom/config.py B59/B60 blocks). A newly required knob added here that is
# missing from .env.example fails test_setting_declared_in_example.
PROBE_LOOP_SETTINGS = (
    "PROBE_PROGRAM_ID",
    "PROBE_BRIEF_PATH",
    "PROBE_DAILY_ATTEMPT_BOUND",
    "BATTERY_PROGRAM_ID",
    "BATTERY_REPO_PATH",
)

# Absolute-path roots that must never appear in a committed input.
_ABS_ROOT = re.compile(r"/(Users|home|root)/")


def _tracked_briefs():
    out = subprocess.run(
        ["git", "-C", str(_REPO_ROOT), "ls-files", "briefs"],
        capture_output=True, text=True, check=True,
    ).stdout.split()
    return [_REPO_ROOT / p for p in out]


def _brief_inputs():
    """Loop-input briefs: tracked briefs/*.json carrying a config_answers block
    (the shape config().probe_brief_path points the loop at). Enumerated
    generically so a newly committed brief of the same kind is covered."""
    found = []
    for p in _tracked_briefs():
        if p.suffix != ".json":
            continue
        try:
            data = json.loads(p.read_text())
        except (ValueError, OSError):
            continue
        if isinstance(data, dict) and "config_answers" in data:
            found.append(p)
    return found


@pytest.mark.parametrize("key", PROBE_LOOP_SETTINGS)
def test_setting_declared_in_example(key):
    values = dotenv_values(_ENV_EXAMPLE)
    assert key in values, (
        f"{key} is read by the probe loop but absent from .env.example"
    )


def test_probe_brief_is_tracked():
    names = {p.name for p in _brief_inputs()}
    assert "loom-obs-clean.json" in names, (
        "the probe loop's brief (PROBE_BRIEF_PATH) must be a committed file so a "
        "fresh clone can arm the loop"
    )


def test_no_committed_input_carries_an_absolute_path():
    offenders = {
        p.name: _ABS_ROOT.findall(p.read_text())
        for p in _brief_inputs()
        if _ABS_ROOT.search(p.read_text())
    }
    assert not offenders, (
        f"committed probe-loop inputs carry machine-specific absolute paths: {offenders}"
    )
