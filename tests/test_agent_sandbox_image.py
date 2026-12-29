"""sandbox-image-pinned-build: the agent sandbox image build definition + catalog entry, read as text (no container runtime). Matrix: S1-4 (run_agent spawn image), E14 (environment-class image_missing remedy)."""

import re
import shlex
from pathlib import Path

import pytest

from loom.catalogd.schema import load_catalog
from loom.config import Config

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[1]
_DOCKERFILE = _ROOT / "deploy/agent-sandbox/Dockerfile"


def _instructions(text: str) -> list[tuple[str, str]]:
    logical: list[str] = []
    pending = ""
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.endswith("\\"):
            pending += stripped[:-1].rstrip() + " "
            continue
        logical.append(pending + stripped)
        pending = ""
    if pending.strip():
        logical.append(pending.strip())
    out: list[tuple[str, str]] = []
    for item in logical:
        parts = item.split(None, 1)
        out.append((parts[0].upper(), parts[1] if len(parts) > 1 else ""))
    return out


def _kv(rest: str) -> dict:
    return {k: v for k, _, v in (t.partition("=") for t in shlex.split(rest))}


def _dockerfile_instructions() -> list[tuple[str, str]]:
    return _instructions(_DOCKERFILE.read_text())


def test_base_image_digest_pinned():
    """The single FROM pins its base by sha256 digest. Matrix: S1-4."""
    instrs = _dockerfile_instructions()
    froms = [r for k, r in instrs if k == "FROM"]
    assert len(froms) == 1
    ref = froms[0].split()[0]
    name, sep, digest = ref.partition("@")
    assert sep == "@" and name
    assert re.fullmatch(r"sha256:[0-9a-f]{64}", digest)


def test_agent_tool_exact_version():
    """Claude Code is installed at an exact x.y.z version. Matrix: S1-4."""
    instrs = _dockerfile_instructions()
    args = [_kv(r) for k, r in instrs if k == "ARG"]
    ver = next(a["CLAUDE_CODE_VERSION"] for a in args if "CLAUDE_CODE_VERSION" in a)
    assert re.fullmatch(r"\d+\.\d+\.\d+", ver)
    run_tokens = [t for k, r in instrs if k == "RUN" for t in shlex.split(r)]
    assert "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" in run_tokens
    assert "latest" not in ver


def test_autoupdate_and_telemetry_off():
    """Auto-update and telemetry are switched off in the image. Matrix: S1-4."""
    instrs = _dockerfile_instructions()
    env: dict = {}
    for k, rest in instrs:
        if k == "ENV":
            env.update(_kv(rest))
    assert env["DISABLE_AUTOUPDATER"] == "1"
    assert env["DISABLE_TELEMETRY"] == "1"


def test_image_name_equals_sandbox_setting():
    """The image ref-name label equals Config().agent_sandbox_image. Matrix: S1-4."""
    instrs = _dockerfile_instructions()
    labels: dict = {}
    for k, rest in instrs:
        if k == "LABEL":
            labels.update(_kv(rest))
    assert labels["org.opencontainers.image.ref.name"] == Config().agent_sandbox_image


def test_catalog_entry_matches_sandbox_setting():
    """The catalog artifacts entry names the sandbox image, its build definition
    and a build command tagging that image. Matrix: S1-4, E14."""
    res = load_catalog(_ROOT / "catalog.yaml")
    assert res.clean, res.warnings
    entry = res.catalog.artifacts["agent-sandbox-image"]
    image = Config().agent_sandbox_image
    assert entry["image"] == image
    assert (_ROOT / entry["build_definition"]).is_file()
    assert entry["build_definition"] == "deploy/agent-sandbox/Dockerfile"
    toks = shlex.split(entry["build"])
    assert toks[toks.index("-t") + 1] == image
    assert toks[toks.index("-f") + 1] == entry["build_definition"]
