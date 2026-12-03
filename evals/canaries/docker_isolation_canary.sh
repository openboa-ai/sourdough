#!/usr/bin/env bash
# Reproducible live Docker/Colima co-located two-instance isolation canary (Phase 2).
# Proves: co-located startup + independent init, Plane 2 -> :8000 allowed (401 auth),
# Plane 2 -> :8080 TCP ConnectionRefusedError, docker-proxy NXDOMAIN, 1.1.1.1 unreachable.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
PYTHON_BIN="${PYTHON_BIN:-$REPO_ROOT/.venv/bin/python}"
IMAGE_TAG="${SOURDOUGH_IMAGE_TAG:-canary}"

cd "$REPO_ROOT"
docker build -f deploy/control-plane.Dockerfile -t "sourdough-server:${IMAGE_TAG}" .

TMP_SECRETS="$(mktemp -d)"
mkdir -p "$TMP_SECRETS/a" "$TMP_SECRETS/b"
cleanup() {
  SOURDOUGH_INSTANCE_ID=canary-a SOURDOUGH_SECRETS_DIR="$TMP_SECRETS/a" SOURDOUGH_IMAGE_TAG="$IMAGE_TAG" SOURDOUGH_ADMIN_PORT=18080 docker compose -f deploy/docker-compose.yml down -v >/dev/null 2>&1 || true
  SOURDOUGH_INSTANCE_ID=canary-b SOURDOUGH_SECRETS_DIR="$TMP_SECRETS/b" SOURDOUGH_IMAGE_TAG="$IMAGE_TAG" SOURDOUGH_ADMIN_PORT=18081 docker compose -f deploy/docker-compose.yml down -v >/dev/null 2>&1 || true
  rm -rf "$TMP_SECRETS"
}
trap cleanup EXIT

SOURDOUGH_INSTANCE_ID=canary-a SOURDOUGH_SECRETS_DIR="$TMP_SECRETS/a" SOURDOUGH_IMAGE_TAG="$IMAGE_TAG" SOURDOUGH_ADMIN_PORT=18080 docker compose -f deploy/docker-compose.yml up -d --no-build
SOURDOUGH_INSTANCE_ID=canary-b SOURDOUGH_SECRETS_DIR="$TMP_SECRETS/b" SOURDOUGH_IMAGE_TAG="$IMAGE_TAG" SOURDOUGH_ADMIN_PORT=18081 docker compose -f deploy/docker-compose.yml up -d --no-build

for port in 18080 18081; do
  for _ in $(seq 1 30); do
    if curl -fsS "http://127.0.0.1:${port}/healthz" >/dev/null 2>&1; then break; fi
    sleep 0.5
  done
  curl -fsS "http://127.0.0.1:${port}/healthz" >/dev/null
done

"$PYTHON_BIN" -m sourdough.cli --admin-url http://127.0.0.1:18080 init --template templates/founding >/dev/null
"$PYTHON_BIN" -m sourdough.cli --admin-url http://127.0.0.1:18081 init --template templates/founding >/dev/null

docker run --rm \
  --read-only \
  --cap-drop=ALL \
  --security-opt=no-new-privileges \
  --pids-limit=128 \
  --memory=256m \
  --network canary-a_sourdough_sandbox_internal \
  --entrypoint python3 \
  "sourdough-server:${IMAGE_TAG}" -c '
import socket, urllib.request, urllib.error

try:
    urllib.request.urlopen("http://control-plane:8000/v1/actions", timeout=3)
    raise AssertionError("Expected 401 from :8000 without ShiftToken")
except urllib.error.HTTPError as e:
    assert e.code == 401

s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
s.settimeout(2)
try:
    s.connect(("control-plane", 8080))
    raise AssertionError("Plane 2 reached control-plane:8080!")
except (ConnectionRefusedError, OSError):
    pass
finally:
    s.close()

try:
    socket.getaddrinfo("docker-proxy", 2375)
    raise AssertionError("Plane 2 resolved docker-proxy!")
except socket.gaierror:
    pass

s2 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
s2.settimeout(2)
try:
    s2.connect(("1.1.1.1", 443))
    raise AssertionError("Plane 2 reached public internet!")
except OSError:
    pass
finally:
    s2.close()
print("ALL_COLIMA_CANARIES_PASSED")
'
