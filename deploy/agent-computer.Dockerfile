# syntax=docker/dockerfile:1.7
# Hardened non-root agent computer image (`--read-only`, `--cap-drop=ALL`, `--shm-size=256m`).
# Adds headless/Xvfb Chromium + Playwright + desktop GUI utilities (`xdotool`, `scrot`) strictly
# inside the worker image so Sourdough's Python core stays browser-agnostic (`0 LOC` browser code).
FROM node:22-bookworm-slim AS node-base

FROM python:3.14-slim-bookworm

ARG CODEX_VERSION=0.144.5
ARG PLAYWRIGHT_VERSION=1.52.0

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    LANG=C.UTF-8 \
    TERM=dumb \
    TMPDIR=/tmp \
    HOME=/tmp \
    PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright \
    NPM_CONFIG_CACHE=/tmp/.npm

COPY --from=node-base /usr/local/bin/node /usr/local/bin/node
COPY --from=node-base /usr/local/lib/node_modules /usr/local/lib/node_modules

RUN ln -sf /usr/local/lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -sf /usr/local/lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
    && apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        curl \
        fonts-liberation \
        git \
        jq \
        scrot \
        xauth \
        xdotool \
        xvfb \
    && npm install -g --no-audit --no-fund "@openai/codex@${CODEX_VERSION}" \
    && pip install --no-cache-dir "playwright==${PLAYWRIGHT_VERSION}" \
    && mkdir -p /opt/ms-playwright \
    && playwright install --with-deps chromium \
    && chmod -R a+rX /opt/ms-playwright \
    && mkdir -p /etc/chromium/policies/managed /etc/opt/chrome/policies/managed \
    && printf '{"EncryptedClientHelloEnabled":false}\n' > /etc/chromium/policies/managed/sourdough-egress.json \
    && cp /etc/chromium/policies/managed/sourdough-egress.json /etc/opt/chrome/policies/managed/sourdough-egress.json \
    && rm -rf /var/lib/apt/lists/* /tmp/.npm /root/.cache /var/lib/xkb \
    && ln -s /tmp /var/lib/xkb \
    && useradd --create-home --home-dir /home/agent --shell /bin/sh --uid 65532 sandbox \
    && mkdir -p /workspace /home/agent /tmp /run/sourdough /run/sourdough-responses \
    && chown -R sandbox:sandbox /workspace /home/agent /tmp /run/sourdough /run/sourdough-responses

USER sandbox
WORKDIR /workspace

CMD ["/bin/sh"]
