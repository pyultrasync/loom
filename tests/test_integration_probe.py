"""Tests for loom.integration_probe — typed integration-probe declaration.

SIMULATION: integration-probe declaration substrate (new; probe EXECUTION is
out of scope). Hermetic — pure pydantic validation, no network, no waits.
"""
import pytest
from pydantic import ValidationError

from loom.integration_probe import RUN_END_TO_END_PROBE, IntegrationProbe
from loom.storage import RunStatus

pytestmark = pytest.mark.unit


def _kwargs(**over):
    base = {"name": "x", "feature": "f", "command": "run it", "target": "svc",
            "expected_terminal_state": RunStatus.done}
    base.update(over)
    return base


def test_wellformed_probe_accepted():
    p = IntegrationProbe(**_kwargs())
    assert p.expected_terminal_state is RunStatus.done
    assert p.target == "svc"


def test_missing_target_rejected():
    kw = _kwargs()
    del kw["target"]
    with pytest.raises(ValidationError):
        IntegrationProbe(**kw)


def test_missing_expected_terminal_state_rejected():
    kw = _kwargs()
    del kw["expected_terminal_state"]
    with pytest.raises(ValidationError):
        IntegrationProbe(**kw)


def test_nonterminal_state_rejected():
    with pytest.raises(ValidationError):
        IntegrationProbe(**_kwargs(expected_terminal_state=RunStatus.running))


def test_extra_field_rejected():
    with pytest.raises(ValidationError):
        IntegrationProbe(**_kwargs(bogus=1))


def test_concrete_instance_declared_for_real_feature():
    assert RUN_END_TO_END_PROBE.expected_terminal_state is RunStatus.done
    assert RUN_END_TO_END_PROBE.command
    assert RUN_END_TO_END_PROBE.target
    assert "graph_main" in RUN_END_TO_END_PROBE.feature
