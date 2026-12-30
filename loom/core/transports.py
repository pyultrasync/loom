"""Single seam through which loom spawns the Claude Code CLI.

DESIGN hard rule: one run_agent() wrapper, subscription billing, no API keys.
The child env is allowlist-built so no orchestrator secret leaks to agent processes.
cwd is the agent Workspace.path; --output-format json body is parsed into AgentResult.
"""
from __future__ import annotations

import json
import os
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from loom.config import Config
from loom.config import config as _config
from loom.core.agent_sandbox import (
    SANDBOX_IMAGE_MISSING,
    SANDBOX_RUNTIME_MISSING,
    AgentSandboxUnavailableError,
    SandboxCommand,
    build_sandbox_command,
)
from loom.resources import ResourceUnavailableError, is_substrate_limit, parse_reset_ts
from loom.workspace.isolation import Workspace

_ENV_ALLOWLIST = (
    "PATH",
    "HOME",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TERM",
    "USER",
    "SHELL",
    "TMPDIR",
    "XDG_CONFIG_HOME",
    "XDG_CACHE_HOME",
)
# everything else — including PLANE_API_TOKEN, GITHUB_CLIENT_SECRET, LOOM_SECRET_KEY — is withheld from child agents.

_RETRY_BACKOFF_SEC = 2.0  # fixed; retry policy tuning is out of scope.
_SANDBOX_KILL_TIMEOUT_SEC = 30.0  # fixed; bounds the container kill call
_SANDBOX_PROBE_TIMEOUT_SEC = 30.0  # fixed; bounds each runtime/image probe call


class AgentInvocationError(RuntimeError): ...


# cli-error-reply-text-classification (dark, CLI_ERROR_REPLY_CLASSIFICATION): captured CLI
# refusal text (run 57b3bccf). Matched by EXACT equality on the stripped `result` field;
# adding another shape needs a new captured sample.
_PROMPT_TOO_LONG_REPLY = "Prompt is too long"
PROMPT_TOO_LONG_REASON = "prompt_too_long"
ERROR_TEXT_REASON = "error_text"


class CliErrorReplyError(AgentInvocationError):
    """A failed CLI call whose JSON reply has is_error=true and a non-empty `result`,
    classified from that error text alone (never the raw-reply slice). reason is
    PROMPT_TOO_LONG_REASON or ERROR_TEXT_REASON."""

    def __init__(self, reason: str, returncode: int, result: str) -> None:
        super().__init__(f"claude CLI error reply (exit {returncode}): {result}")
        self.reason = reason
        self.returncode = returncode
        self.result = result


class TokenUsage(BaseModel):
    input_tokens: int = 0
    output_tokens: int = 0
    cache_creation_input_tokens: int | None = None  # None == the reply did not report it
    cache_read_input_tokens: int | None = None  # None == the reply did not report it


class AgentResult(BaseModel):
    text: str
    usage: TokenUsage
    session_id: str | None = None
    is_error: bool = False
    total_cost_usd: float | None = None
    raw: dict[str, Any] = Field(default_factory=dict)


def build_withheld_env() -> dict[str, str]:
    """The withheld child env: only the OS-basics _ENV_ALLOWLIST keys present in
    os.environ. Shared by agent processes and (check-commands-withheld-env) the
    target repo's check commands, so there is ONE allowlist."""
    return {k: v for k in _ENV_ALLOWLIST if (v := os.environ.get(k)) is not None}


def _build_agent_env() -> dict[str, str]:
    env = build_withheld_env()
    # Pipeline agents are exempt from the operator's interactive model-gate
    # SessionStart hook: role models (incl. deliberately-cheap reviewers) are
    # loom's own design. A live Haiku reviewer refused mid-run citing the rule
    # (2026-08-18, run dbc5d94f) — user-global session config reaches every
    # session on the account unless explicitly excluded.
    env["MODEL_GATE_EXEMPT"] = "1"
    return env


def _parse_result(stdout: str) -> AgentResult:
    body = json.loads(stdout)
    usage_raw = body.get("usage") or {}
    usage = TokenUsage(
        input_tokens=usage_raw.get("input_tokens", 0),
        output_tokens=usage_raw.get("output_tokens", 0),
        cache_creation_input_tokens=usage_raw.get("cache_creation_input_tokens"),
        cache_read_input_tokens=usage_raw.get("cache_read_input_tokens"),
    )
    return AgentResult(
        text=body.get("result", ""),
        usage=usage,
        session_id=body.get("session_id"),
        is_error=bool(body.get("is_error", False)),
        total_cost_usd=body.get("total_cost_usd"),
        raw=body,
    )


def _default_reply_emit(cfg: Config) -> Callable[[str, dict[str, Any]], None]:
    """Knob-on only: the durable events.jsonl beside the checkpoints. run_agent holds
    no run id, so run_id is ''."""
    from loom.core.events import EventLedger  # deferred: knob-on path only

    ledger = EventLedger(Path(cfg.graph_checkpoint_path).parent / "events.jsonl")
    return lambda kind, detail: ledger.append(kind=kind, run_id="", detail=detail)


def _classify_error_reply(
    proc: subprocess.CompletedProcess[str], emit: Callable[[str, dict[str, Any]], None],
) -> CliErrorReplyError | None:
    """Classify a non-zero-exit reply from its own error text. Returns None after ONE
    typed cli_error_reply_fallback event (the caller then takes today's path), or the
    error to raise after ONE typed cli_error_reply_classified event."""
    from loom.core import events

    base: dict[str, Any] = {"returncode": proc.returncode}

    def _fallback(reason: str) -> None:
        emit(events.event_cli_error_reply_fallback, {**base, "reason": reason})

    try:
        body = json.loads(proc.stdout or "")
    except json.JSONDecodeError:
        return _fallback("not_json")
    if not isinstance(body, dict):
        return _fallback("not_object")
    if "is_error" not in body:
        return _fallback("is_error_missing")
    if body["is_error"] is not True:
        return _fallback("is_error_false")
    result = body.get("result")
    if result is None:
        return _fallback("result_missing")
    if not isinstance(result, str) or not result.strip():
        return _fallback("result_empty")
    reason = (PROMPT_TOO_LONG_REASON if result.strip() == _PROMPT_TOO_LONG_REPLY
              else ERROR_TEXT_REASON)
    emit(events.event_cli_error_reply_classified,
         {**base, "reason": reason, "result": result[:500]})
    return CliErrorReplyError(reason, proc.returncode, result)


def _kill_sandbox(
    sandbox: SandboxCommand, cfg: Config,
    run: Callable[..., subprocess.CompletedProcess[str]],
    emit: Callable[[str, dict[str, Any]], None],
) -> None:
    """agent-sandbox-command-builder: ONE bounded `<runtime> kill <container>` through the
    same run seam after a timed-out sandboxed call; outcome is one typed event, never raised."""
    from loom.core import events

    detail: dict[str, Any] = {"container": sandbox.name, "runtime": cfg.agent_sandbox_runtime}
    try:
        kp = run(sandbox.kill_argv, env=build_withheld_env(), capture_output=True, text=True,
                 timeout=_SANDBOX_KILL_TIMEOUT_SEC)
    except (subprocess.SubprocessError, OSError) as exc:
        emit(events.event_agent_sandbox_kill_failed,
             {**detail, "error": f"{type(exc).__name__}: {exc}"[:300]})
        return
    kind = (events.event_agent_sandbox_container_killed if kp.returncode == 0
            else events.event_agent_sandbox_kill_failed)
    emit(kind, {**detail, "returncode": kp.returncode})


def _probe_sandbox(
    cfg: Config, run: Callable[..., subprocess.CompletedProcess[str]],
    emit: Callable[[str, dict[str, Any]], None],
) -> None:
    """sandbox-unavailable-environment-hold: before a sandboxed call, ONE `<runtime> version` then
    ONE `<runtime> image inspect <image>` through the same run seam. Exit 0 is the ONLY 'present';
    any other exit (including an empty reply or permission denied) or a raise emits one typed event
    and raises AgentSandboxUnavailableError. There is no retry and no wait, and the agent never runs bare."""
    from loom.core import events

    runtime, image = cfg.agent_sandbox_runtime, cfg.agent_sandbox_image
    for reason, argv in ((SANDBOX_RUNTIME_MISSING, [runtime, "version"]),
                         (SANDBOX_IMAGE_MISSING, [runtime, "image", "inspect", image])):
        detail: dict[str, Any] = {"failure_class": "environment", "reason": reason,
                                  "runtime": runtime, "image": image, "probe": argv}
        try:
            p = run(argv, env=build_withheld_env(), capture_output=True, text=True,
                    timeout=_SANDBOX_PROBE_TIMEOUT_SEC)
        except (subprocess.SubprocessError, OSError) as exc:
            detail["error"] = f"{type(exc).__name__}: {exc}"[:300]
        else:
            if p.returncode == 0:
                continue
            detail["returncode"] = p.returncode
            detail["stderr"] = (p.stderr or "")[:300]
        emit(events.event_agent_sandbox_unavailable, detail)
        raise AgentSandboxUnavailableError(reason, detail)


def run_agent(
    workspace: Workspace,
    prompt: str,
    *,
    model: str,
    cfg: Config | None = None,
    run: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    sleep: Callable[[float], None] | None = None,
    max_attempts: int = 2,
    emit: Callable[[str, dict[str, Any]], None] | None = None,
) -> AgentResult:
    cfg = cfg or _config()
    run = run or subprocess.run
    sleep = sleep or time.sleep
    env = _build_agent_env()
    cmd = [cfg.claude_bin, "-p", prompt, "--output-format", "json", "--model", model]
    if cfg.agent_permission_mode:
        cmd += ["--permission-mode", cfg.agent_permission_mode]
    sandbox: SandboxCommand | None = None
    if cfg.agent_sandbox:
        from loom.core import events

        sandbox = build_sandbox_command(cmd, workspace.path, cfg, base_env=env)
        cmd, env = sandbox.argv, sandbox.env
        emit = emit or _default_reply_emit(cfg)
        _probe_sandbox(cfg, run, emit)
        emit(events.event_agent_sandbox_call_built, {
            "container": sandbox.name, "runtime": cfg.agent_sandbox_runtime,
            "image": cfg.agent_sandbox_image})
    last: subprocess.CompletedProcess[str] | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            proc = run(
                cmd,
                cwd=str(workspace.path),
                env=env,
                capture_output=True,
                text=True,
                timeout=cfg.cli_call_timeout_sec,
            )
        except subprocess.TimeoutExpired:
            if sandbox is not None:
                _kill_sandbox(sandbox, cfg, run, emit)
            raise
        limit_text = f"{proc.stderr or ''}\n{proc.stdout or ''}"
        if is_substrate_limit(limit_text):
            raise ResourceUnavailableError("claude-cli", parse_reset_ts(limit_text))
        if proc.returncode == 0:
            return _parse_result(proc.stdout)
        if cfg.cli_error_reply_classification:
            emit = emit or _default_reply_emit(cfg)
            reply_exc = _classify_error_reply(proc, emit)
            if reply_exc is not None:
                raise reply_exc
        last = proc
        if attempt < max_attempts:
            sleep(_RETRY_BACKOFF_SEC)
    raise AgentInvocationError(
        f"claude CLI exited {last.returncode if last else '?'} after {max_attempts} attempt(s): "
        f"{(last.stderr or last.stdout)[:500] if last else ''}"
    )
