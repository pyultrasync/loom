"""B2 pure budget-cap core (loom.budget). Hermetic: injected spend/caps, no ledger.

SIMULATION E10: per-run token budget cap — resolution + within/exceeded verdict +
RESOURCE-class pause classification.
"""
from __future__ import annotations

import pytest

from loom.budget import BudgetVerdict, RunBudgetExceeded, check_budget, resolve_cap
from loom.core.failures import classify_failure
from loom.resources import ResourceUnavailableError

pytestmark = pytest.mark.unit


def test_resolve_cap_both_unset_is_unlimited():
    assert resolve_cap(None, None) is None


def test_resolve_cap_env_only():
    assert resolve_cap(100_000, None) == 100_000


def test_resolve_cap_project_override_beats_env():
    assert resolve_cap(100_000, 50_000) == 50_000


def test_resolve_cap_project_zero_beats_env():
    # 0 is a real cap (always-exceeded), not "unset" — resolution keys on None only.
    assert resolve_cap(100_000, 0) == 0


def test_check_budget_no_cap_never_exceeds():
    v = check_budget(10_000_000, None)
    assert v == BudgetVerdict(spend_tokens=10_000_000, cap=None, exceeded=False)


def test_check_budget_under_cap():
    assert check_budget(40_000, 50_000).exceeded is False


def test_check_budget_boundary_spend_equals_cap_is_exceeded():
    assert check_budget(50_000, 50_000).exceeded is True


def test_check_budget_over_cap():
    v = check_budget(60_000, 50_000)
    assert v.exceeded is True
    assert v.spend_tokens == 60_000 and v.cap == 50_000


def test_run_budget_exceeded_is_resource_pause_subclass():
    err = RunBudgetExceeded(60_000, 50_000)
    assert isinstance(err, ResourceUnavailableError)
    assert err.spend_tokens == 60_000 and err.cap == 50_000
    assert err.resume_after_ts is None
    assert err.resource == "run_budget"


def test_classify_failure_routes_budget_to_resource():
    assert classify_failure(RunBudgetExceeded(60_000, 50_000)) == "resource"
