# syntax=docker/dockerfile:1.7
# Plane 1: Immutable Control Plane OCI image (sourdough-server)
FROM python:3.14.2-slim AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /build

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

COPY requirements-dev.lock pyproject.toml README.md ./
COPY src ./src
COPY external ./external

RUN python -m pip install --require-hashes -r requirements-dev.lock \
    && python -m pip install --no-build-isolation --no-deps . \
    && python -m pip install --no-build-isolation --no-deps ./external

FROM python:3.14.2-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:$PATH" \
    SOURDOUGH_DATA_DIR="/data" \
    SOURDOUGH_HOOKS_PATH="/opt/sourdough-hooks"

RUN apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 1000 sourdough \
    && useradd --uid 1000 --gid 1000 --create-home --shell /bin/sh sourdough \
    && mkdir -p /data /run/secrets /opt/sourdough-hooks \
    && printf '#!/opt/venv/bin/python\nimport sys\nfrom sourdough.runtime.repos.pre_receive import run_hook_from_stdin\nsys.exit(run_hook_from_stdin())\n' > /opt/sourdough-hooks/pre-receive \
    && chmod 0755 /opt/sourdough-hooks/pre-receive \
    && chown -R 1000:1000 /data

COPY --from=builder /opt/venv /opt/venv
COPY templates /opt/templates

USER 1000:1000
WORKDIR /data

EXPOSE 8000 8080

HEALTHCHECK --interval=15s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import os, urllib.request; h = os.environ.get('SOURDOUGH_ADMIN_BIND_HOST', '127.0.0.1'); urllib.request.urlopen(f'http://{h}:8080/healthz', timeout=3)"

ENTRYPOINT ["python", "-m", "sourdough.server"]
