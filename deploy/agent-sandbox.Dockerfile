# syntax=docker/dockerfile:1.7
# Air-gapped non-root agent compute sandbox image (`network = off`, read-only rootfs compatible).
FROM python:3.14-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/tmp

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates git jq \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --shell /bin/sh --uid 10002 sandbox \
    && mkdir -p /workspace /blobs /tmp \
    && chown -R sandbox:sandbox /workspace /blobs /tmp

USER sandbox
WORKDIR /workspace

CMD ["/bin/sh"]
