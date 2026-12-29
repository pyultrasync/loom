"""loom.integration_probe — typed integration-probe DECLARATION.

A change author declares, alongside a shipped feature, what to run, the target
it runs against, and the terminal state expected, as a pydantic-validated
artifact so the running system can later prove the feature works end to end.
Declaration only: executing/selecting/recording probes is out of scope (a later
slice imports this). Terminal-state vocabulary REUSES loom.storage.RunStatus
(GRAPH-SPEC §5.1) — never a parallel enum.
"""
from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, model_validator

from loom.storage import RunStatus

# GRAPH-SPEC §5.1 terminal subset. Defined locally (exact enum values) to avoid
# importing the heavy loom.core.graph_main module just for its _TERMINAL_STATUSES.
_TERMINAL_STATES = frozenset({RunStatus.done, RunStatus.failed, RunStatus.cancelled})


class IntegrationProbe(BaseModel):
    """One declared integration probe. extra='forbid' keeps the payload exact;
    a payload missing target/command/expected_terminal_state (or carrying an
    unknown field) fails loud, never repaired."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    feature: str = Field(min_length=1, description="the shipped feature this probe exercises")
    command: str = Field(min_length=1, description="what to run")
    target: str = Field(min_length=1, description="the target it runs against")
    expected_terminal_state: RunStatus

    @model_validator(mode="after")
    def _terminal_only(self) -> IntegrationProbe:
        if self.expected_terminal_state not in _TERMINAL_STATES:
            raise ValueError(
                f"expected_terminal_state must be terminal (done|failed|cancelled), "
                f"got {self.expected_terminal_state.value}"
            )
        return self


# One concrete instance for a real shipped loom feature that spans model calls
# AND an external service: the full run pipeline (loom.core.graph_main.main)
# drives Claude Code CLI agents and the Plane work-state backbone end to end.
RUN_END_TO_END_PROBE = IntegrationProbe(
    name="run-end-to-end",
    feature="loom.core.graph_main.main — full run pipeline (Claude Code CLI agents + Plane work-state)",
    command="python -m loom.core.graph_main",
    target="loom substrate: Claude Code CLI agents and the local Plane instance",
    expected_terminal_state=RunStatus.done,
)
