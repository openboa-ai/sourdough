# syntax=docker/dockerfile:1.7
# Hardened non-root agent compute sandbox image (`--read-only`, `--cap-drop=ALL`, internal net).
# Includes Python 3.14 (trigger prechecks), Node.js 22 LTS + pinned @openai/codex CLI, git, jq, CA certs.
FROM node:22-bookworm-slim AS node-base

FROM python:3.14-slim-bookworm

ARG CODEX_VERSION=0.144.5

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    LANG=C.UTF-8 \
    TERM=dumb \
    TMPDIR=/tmp \
    HOME=/tmp \
    NPM_CONFIG_CACHE=/tmp/.npm

COPY --from=node-base /usr/local/bin/node /usr/local/bin/node
COPY --from=node-base /usr/local/lib/node_modules /usr/local/lib/node_modules

RUN ln -sf /usr/local/lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -sf /usr/local/lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
    && apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates git jq \
    && npm install -g --no-audit --no-fund "@openai/codex@${CODEX_VERSION}" \
    && rm -rf /var/lib/apt/lists/* /tmp/.npm \
    && useradd --create-home --home-dir /home/agent --shell /bin/sh --uid 65532 sandbox \
    && mkdir -p /workspace /home/agent /tmp /run/sourdough /run/sourdough-responses \
    && chown -R sandbox:sandbox /workspace /home/agent /tmp /run/sourdough /run/sourdough-responses

USER sandbox
WORKDIR /workspace

CMD ["/bin/sh"]
