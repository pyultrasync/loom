"""Pure brief-resolved battery binding (battery-binding-from-brief).

Derives the battery binding from the program brief
(config_answers['program'] + config_answers['repo']) rather than reading the
BATTERY_PROGRAM_ID/BATTERY_REPO_PATH env knobs and silently defaulting to "no
battery". Returns a typed result: BOUND (resolved program id + repo path) or
UNBOUND carrying explicit missing-config evidence (which source was consulted,
which field was absent). Env values remain a fallback but arrive as EXPLICIT
parameters — this module never reads os.environ or config(). Absence is a
first-class, evidenced value, never a silent default.

Consumer (later wiring plan): loom.rerun_bindings.build_bindings resolves the
run_battery/prior_battery program id + repo through resolve_battery_binding
instead of the silent config().battery_program_id/battery_repo_path default.
"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

Source = Literal["brief", "env_fallback"]


def _present(value: str | None) -> bool:
    """A config value counts as present iff it is a non-whitespace str. None,
    empty, and whitespace-only are all ABSENT (exact rule, no substring heuristic)."""
    return isinstance(value, str) and value.strip() != ""


class MissingConfig(BaseModel):
    """One consulted source that lacked a needed field."""

    model_config = ConfigDict(extra="forbid")

    source: Source
    field: Literal["program", "repo"]


class BatteryBinding(BaseModel):
    """Typed BOUND/UNBOUND resolution. `status` is an enum-equality flag, never a
    free string. `sources_consulted` and `missing` are the structured evidence a
    test asserts by exact equality."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["bound", "unbound"]
    program_id: str = ""
    repo_path: str = ""
    sources_consulted: list[Source] = Field(default_factory=list)
    missing: list[MissingConfig] = Field(default_factory=list)


def resolve_battery_binding(
    *,
    brief_program: str | None,
    brief_repo: str | None,
    env_program: str = "",
    env_repo: str = "",
) -> BatteryBinding:
    """Resolve the battery binding. Brief values are preferred; an absent brief
    field falls back to the explicit env_* parameter. Both program AND repo must
    resolve for a BOUND result; otherwise UNBOUND with per-(source, field)
    evidence. Never raises and never returns a silent default binding."""
    missing: list[MissingConfig] = []

    def _pick(field: Literal["program", "repo"], brief_val: str | None, env_val: str) -> str:
        if _present(brief_val):
            return brief_val.strip()  # type: ignore[union-attr]
        missing.append(MissingConfig(source="brief", field=field))
        if _present(env_val):
            return env_val.strip()
        missing.append(MissingConfig(source="env_fallback", field=field))
        return ""

    program = _pick("program", brief_program, env_program)
    repo = _pick("repo", brief_repo, env_repo)

    consulted: list[Source] = ["brief"]
    if any(m.source == "brief" for m in missing):
        consulted.append("env_fallback")

    if program and repo:
        return BatteryBinding(
            status="bound",
            program_id=program,
            repo_path=repo,
            sources_consulted=consulted,
        )
    return BatteryBinding(status="unbound", sources_consulted=consulted, missing=missing)
