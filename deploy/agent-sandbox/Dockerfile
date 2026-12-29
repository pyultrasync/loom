# loom agent sandbox image: the image AGENT_SANDBOX runs the agent CLI in
# (loom/config.py Config.agent_sandbox_image, default loom-agent-sandbox:latest).
# Build from the repo root:
#   docker build -t loom-agent-sandbox:latest -f deploy/agent-sandbox/Dockerfile deploy/agent-sandbox
# Base digest: multi-arch index digest of node:22-bookworm-slim, resolved 2026-12-17 from
# registry-1.docker.io (HEAD /v2/library/node/manifests/22-bookworm-slim, header
# docker-content-digest). Refresh: `docker buildx imagetools inspect node:22-bookworm-slim`,
# replace the digest below; bump CLAUDE_CODE_VERSION from `npm view @anthropic-ai/claude-code version`.
FROM node:22-bookworm-slim@sha256:bb1bfa8eeb0ecbb463fc52f1b689d147b73f53cc57ab6cf0d22eb27504e27070

ARG CLAUDE_CODE_VERSION=2.1.352

LABEL org.opencontainers.image.ref.name="loom-agent-sandbox:latest"

# Claude Code's documented settings: no self-update, no telemetry/error reporting.
ENV DISABLE_AUTOUPDATER=1 \
    DISABLE_TELEMETRY=1 \
    DISABLE_ERROR_REPORTING=1 \
    CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1

RUN apt-get update \
 && apt-get install -y --no-install-recommends git ca-certificates \
 && rm -rf /var/lib/apt/lists/* \
 && npm install -g --no-fund --no-audit "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" \
 && npm cache clean --force

USER node
