# syntax=docker/dockerfile:1.7
FROM python:3.14-slim-bookworm AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    SOURDOUGH_DATA_DIR=/var/lib/sourdough

RUN useradd --create-home --shell /usr/sbin/nologin --uid 10001 sourdough \
    && mkdir -p /var/lib/sourdough \
    && chown -R sourdough:sourdough /var/lib/sourdough

WORKDIR /app

COPY requirements-dev.lock pyproject.toml README.md ./
COPY src ./src
COPY external ./external

RUN pip install --no-cache-dir --require-hashes -r requirements-dev.lock \
    && pip install --no-cache-dir --no-build-isolation --no-deps . ./external

USER sourdough

EXPOSE 4310

HEALTHCHECK --interval=15s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:4310/healthz', timeout=3)"

ENTRYPOINT ["sourdough-server"]
CMD ["--host", "0.0.0.0", "--port", "4310", "--data-dir", "/var/lib/sourdough"]
