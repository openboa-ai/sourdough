# syntax=docker/dockerfile:1.7
# Plane 2: Portable Isolated Execution Plane OCI image (sourdough-agent)
# Bundles acpx + official ACP adapters/CLIs + stdlib sd CLI & sourdough_client (zero Plane 1 code).
FROM python:3.14.2-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    NODE_ENV=production \
    PYTHONPATH="/opt/sourdough-sdk" \
    GIT_TERMINAL_PROMPT=0 \
    CLAUDE_CODE_DISABLE_AUTO_MEMORY=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        bash \
        ca-certificates \
        curl \
        git \
        gnupg \
        ripgrep \
        tini \
    && mkdir -p /etc/apt/keyrings \
    && curl -fsSL https://deb.nodesource.com/gpgkey/nodesource-repo.gpg.key \
        | gpg --dearmor -o /etc/apt/keyrings/nodesource.gpg \
    && echo "deb [signed-by=/etc/apt/keyrings/nodesource.gpg] https://deb.nodesource.com/node_24.x nodistro main" \
        > /etc/apt/sources.list.d/nodesource.list \
    && apt-get update \
    && apt-get install -y --no-install-recommends nodejs \
    && npm install -g --no-audit --no-fund \
        acpx \
        @agentclientprotocol/codex-acp \
        @agentclientprotocol/claude-agent-acp \
        @openai/codex \
        @anthropic-ai/claude-code \
        @google/gemini-cli \
    && npm cache clean --force \
    && apt-get purge -y --auto-remove gnupg curl \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 1000 agent \
    && useradd --uid 1000 --gid 1000 --create-home --shell /bin/bash agent \
    && mkdir -p /repo /opt/sourdough-sdk/sourdough/sdk \
    && chown -R 1000:1000 /repo

COPY src/sourdough/sdk/__init__.py src/sourdough/sdk/client.py src/sourdough/sdk/cli.py src/sourdough/sdk/verify.py \
    /opt/sourdough-sdk/sourdough/sdk/

RUN printf '"""Plane 2 namespace for stdlib Sourdough SDK."""\n' > /opt/sourdough-sdk/sourdough/__init__.py \
    && ln -s /opt/sourdough-sdk/sourdough/sdk/client.py /opt/sourdough-sdk/sourdough_client.py \
    && printf '#!/bin/sh\nexec python3 -m sourdough.sdk.cli "$@"\n' > /usr/local/bin/sd \
    && chmod 0755 /usr/local/bin/sd

USER 1000:1000
WORKDIR /repo

ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["sleep", "infinity"]
