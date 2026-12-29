"""B2 pure budget-cap core — the side-effect-free slice every other B2 plan consumes.

Resolve the effective per-run token cap (env default + per-project override, unset =
unlimited) and, given an injected ledger spend value, return a typed within/exceeded
verdict plus a RESOURCE-class pause signal. No I/O, no ledger reads, no config reads:
callers pass spend and caps in. RunBudgetExceeded subclasses the b48 substrate-pause
hierarchy (loom.resources.ResourceUnavailableError) so the single failure classifier
(loom.core.failures.classify_failure) routes it to 'resource' — a pause, never a WORK
failure. The >= boundary matches db_ledger.soft_limited (spend >= budget).
"""
from __future__ import annotations

from dataclasses import dataclass

from loom.resources import ResourceUnavailableError


class RunBudgetExceeded(ResourceUnavailableError):
    """Per-run token budget spent — a RESOURCE-class pause (raise the cap and resume),
    never a WORK failure. resume_after_ts stays None: resume is an operator raising the
    cap, not a wall-clock time."""

    def __init__(self, spend_tokens: int, cap: int) -> None:
        super().__init__("run_budget")
        self.spend_tokens = spend_tokens
        self.cap = cap


@dataclass(frozen=True)
class BudgetVerdict:
    """Typed check result: exceeded is True iff a cap is set and spend >= cap."""

    spend_tokens: int
    cap: int | None
    exceeded: bool


def resolve_cap(env_cap: int | None, project_cap: int | None) -> int | None:
    """Effective per-run token cap. Per-project override beats the env default; both
    unset -> None (unlimited). Pure: caps are passed in, never read here."""
    return project_cap if project_cap is not None else env_cap


def check_budget(spend_tokens: int, cap: int | None) -> BudgetVerdict:
    """Within-budget vs exceeded verdict. cap None -> never exceeds (unlimited);
    otherwise exceeded iff spend_tokens >= cap (the ledger soft-limit convention)."""
    exceeded = cap is not None and spend_tokens >= cap
    return BudgetVerdict(spend_tokens=spend_tokens, cap=cap, exceeded=exceeded)
