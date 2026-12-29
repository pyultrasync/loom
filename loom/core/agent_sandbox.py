"""agent-sandbox-command-builder (DARK, AGENT_SANDBOX): the locked-down container command
run_agent hands its subprocess seam when the switch is on.

Flags are the docker/podman common subset; the runtime name is a setting
(AGENT_SANDBOX_RUNTIME) and the code never branches on it. One mount (the
checkout), plus, when the checkout is a linked worktree, ONE read-write mount of the run's
own per-user mirror at its identical path (derived from the worktree's .git pointer);
non-root user, cap-drop ALL, no-new-privileges, memory/cpu/pids limits and
proxy env. The OAuth token travels by NAME on argv (`--env CLAUDE_CODE_OAUTH_TOKEN`);
its value lives only in the returned child env.
build_check_command shares _run_prefix and never carries the token.
"""
from __future__ import annotations

import hashlib
import os
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from loom.config import Config
from loom.resources import ResourceUnavailableError

TOKEN_ENV = "CLAUDE_CODE_OAUTH_TOKEN"
_NAME_PREFIX = "loom-agent-"
_CHECK_NAME_PREFIX = "loom-check-"


class AgentSandboxConfigError(RuntimeError):
    """A required sandbox setting is unusable: an ENVIRONMENT-class refusal (§15),
    raised before any spawn. ``setting`` names the knob (or ``checkout_path``)."""

    def __init__(self, setting: str, detail: str) -> None:
        super().__init__(f"agent sandbox refused: {setting}: {detail}")
        self.setting = setting
        self.detail = detail


SANDBOX_UNAVAILABLE_HOLD_KIND = "agent_sandbox_unavailable"
SANDBOX_RUNTIME_MISSING = "runtime_missing"
SANDBOX_IMAGE_MISSING = "image_missing"


class AgentSandboxUnavailableError(ResourceUnavailableError):
    """sandbox-unavailable-environment-hold: the runtime or image is absent. ENVIRONMENT-class
    HOLD (§15): subclasses the substrate ResourceUnavailableError so graph_main's existing hold
    branch writes resource_paused with this pending_gate (no resume_after, so the operator
    provisions the missing piece and resumes). Never a FailureRecord, never a bare-host run."""

    def __init__(self, reason: str, detail: dict[str, Any]) -> None:
        super().__init__(f"agent-sandbox:{reason}")
        self.reason = reason
        self.detail = detail
        self.pending_gate = {"kind": SANDBOX_UNAVAILABLE_HOLD_KIND, "reason": reason,
                             "failure_class": "environment"}


@dataclass(frozen=True)
class SandboxCommand:
    argv: list[str]
    env: dict[str, str]
    name: str
    kill_argv: list[str]


def container_name(cmd: list[str], checkout: str, *, prefix: str = _NAME_PREFIX) -> str:
    """Deterministic per call inputs: sha256 over NUL-joined [checkout, *cmd], 16 hex."""
    return prefix + hashlib.sha256("\0".join([checkout, *cmd]).encode()).hexdigest()[:16]


def worktree_mirror(checkout: str) -> str | None:
    """The mirror a linked worktree's .git pointer resolves into (its common git dir), as the
    textual path git inside the container will follow; None for a clone (.git is a directory)
    or a non-git scratch dir (no .git). Reads the pointer files only, no subprocess. A .git FILE
    whose pointer cannot be resolved refuses typed: never a silent one-mount fallback."""
    dotgit = Path(checkout) / ".git"
    if not dotgit.is_file():
        return None
    try:
        text = dotgit.read_text(encoding="utf-8").strip()
        if not text.startswith("gitdir: "):
            raise AgentSandboxConfigError("mirror_path", f"unreadable .git pointer: {dotgit}")
        gitdir = Path(text.removeprefix("gitdir: "))
        if not gitdir.is_absolute():
            gitdir = Path(checkout) / gitdir
        rel = (gitdir / "commondir").read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise AgentSandboxConfigError(
            "mirror_path", f"worktree pointer unresolvable: {exc}"
        ) from exc
    common = os.path.normpath(gitdir / rel)
    if not (Path(common) / "HEAD").is_file():
        raise AgentSandboxConfigError("mirror_path", f"not a git dir: {common}")
    return common


def _require_settings(cfg: Config, *, token: bool) -> None:
    for setting, value in (
        *(((TOKEN_ENV, cfg.claude_code_oauth_token),) if token else ()),
        ("AGENT_SANDBOX_RUNTIME", cfg.agent_sandbox_runtime),
        ("AGENT_SANDBOX_IMAGE", cfg.agent_sandbox_image),
        ("AGENT_SANDBOX_PROXY", cfg.agent_sandbox_proxy),
    ):
        if not value:
            raise AgentSandboxConfigError(setting, "blank")


def _run_prefix(src: str, name: str, cfg: Config) -> list[str]:
    """The shared ``<runtime> run`` prefix up to but not including the image (mounts, workdir,
    user, caps, limits, proxy env); never the token."""
    if "," in src:
        raise AgentSandboxConfigError("checkout_path", f"',' is unsafe in --mount: {src}")
    mirror = worktree_mirror(src)
    if mirror is not None and "," in mirror:
        raise AgentSandboxConfigError("mirror_path", f"',' is unsafe in --mount: {mirror}")
    runtime = cfg.agent_sandbox_runtime
    proxy = cfg.agent_sandbox_proxy
    return [
        runtime, "run", "--rm",
        "--name", name,
        "--mount", f"type=bind,src={src},dst={src}",
        *(["--mount", f"type=bind,src={mirror},dst={mirror}"] if mirror else []),
        "--workdir", src,
        "--user", cfg.agent_sandbox_user,
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--memory", cfg.agent_sandbox_memory,
        "--cpus", cfg.agent_sandbox_cpus,
        "--pids-limit", str(cfg.agent_sandbox_pids),
        "--env", f"HTTPS_PROXY={proxy}",
        "--env", f"HTTP_PROXY={proxy}",
    ]


def build_sandbox_command(cmd: list[str], checkout: Path | str, cfg: Config, *,
                          base_env: dict[str, str]) -> SandboxCommand:
    """Wrap the agent CLI ``cmd`` (argv[0] is the host binary, replaced by
    AGENT_SANDBOX_AGENT_BIN) in one container run. No subprocess; reads only the checkout's .git pointer files
    (worktree_mirror)."""
    _require_settings(cfg, token=True)
    src = str(checkout)
    name = container_name(cmd, src)
    argv = [
        *_run_prefix(src, name, cfg),
        "--env", TOKEN_ENV,
        cfg.agent_sandbox_image,
        cfg.agent_sandbox_agent_bin, *cmd[1:],
    ]
    return SandboxCommand(
        argv=argv,
        env={**base_env, TOKEN_ENV: cfg.claude_code_oauth_token},
        name=name,
        kill_argv=[cfg.agent_sandbox_runtime, "kill", name],
    )


def build_check_command(argv: list[str], checkout: Path | str, cfg: Config, *,
                        base_env: dict[str, str]) -> SandboxCommand:
    """Wrap a target-repo check ``argv`` in a per-call container with the agent call's mounts
    and limits but no sign-in token (neither ``--env CLAUDE_CODE_OAUTH_TOKEN`` on argv nor the
    variable in env); argv[0] is kept as-is."""
    _require_settings(cfg, token=False)
    src = str(checkout)
    name = container_name(argv, src, prefix=_CHECK_NAME_PREFIX)
    return SandboxCommand(
        argv=[*_run_prefix(src, name, cfg), cfg.agent_sandbox_image, *argv],
        env={k: v for k, v in base_env.items() if k != TOKEN_ENV},
        name=name,
        kill_argv=[cfg.agent_sandbox_runtime, "kill", name],
    )


_DOCTOR_PROBE_TIMEOUT_SEC = 10.0  # short fixed bound for the doctor's image-presence probe
DOCTOR_SANDBOX_IMAGE_NAME = "agent-sandbox-image"


def sandbox_image_line(
    cfg: Config, *, run: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> str:
    """Doctor line: is cfg.agent_sandbox_image present locally under cfg.agent_sandbox_runtime
    (the same two settings sandbox mode reads)? ONE `<runtime> image inspect <image>`, the argv
    run_agent's sandbox probe uses; exit 0 is the ONLY 'present'. Never raises: a missing runtime,
    a timeout or a non-zero exit reads 'absent' with a plain reason. Read-only: never builds or
    pulls the image."""
    runtime, image = cfg.agent_sandbox_runtime, cfg.agent_sandbox_image
    if not runtime or not image:
        return (f"  [WARN] {DOCTOR_SANDBOX_IMAGE_NAME}: absent "
                "(AGENT_SANDBOX_RUNTIME or AGENT_SANDBOX_IMAGE is blank)")
    run = run or subprocess.run
    try:
        p = run([runtime, "image", "inspect", image], capture_output=True, text=True,
                timeout=_DOCTOR_PROBE_TIMEOUT_SEC)
    except FileNotFoundError:
        reason = f"no container runtime found: {runtime}"
    except subprocess.TimeoutExpired:
        reason = f"{runtime} did not answer within {_DOCTOR_PROBE_TIMEOUT_SEC:g}s"
    except (subprocess.SubprocessError, OSError) as exc:
        reason = f"{runtime} could not be run: {type(exc).__name__}"
    else:
        if p.returncode == 0:
            return f"  [OK] {DOCTOR_SANDBOX_IMAGE_NAME}: present ({image})"
        reason = f"{image} not found locally ({runtime} image inspect exit {p.returncode})"
    return f"  [WARN] {DOCTOR_SANDBOX_IMAGE_NAME}: absent ({reason})"
