# Deploying a Sourdough Sovereign Node

Every deployment profile—local laptop (`sourdough up`), self-hosted 24/7 VPS/BYOC, and dedicated single-tenant cloud boxes—runs the **exact same `sourdough-server` binary** over per-company embedded SQLite 3.45+ WAL (`state.db`), physically separated founder `charter/` + agent `company/` workspaces plus optional attached `git`/`directory` `Workspaces`, and AES-256-GCM encrypted `vault.enc` storage.

See [`docs/reference/api-and-cli.md`](../docs/reference/api-and-cli.md#3-deployment-profiles--open-core-boundary) for the authoritative deployment profiles, split Control/Worker listeners, and `ENV=production` sandbox isolation requirements.

## Local-First Quick Start

```bash
sourdough up --port 4310
sourdough init --name "Acme"
sourdough briefing
```

## Self-Hosted 24/7 Host / VPS

Build the hardened worker sandbox image and run `sourdough-server` as a host/VM service (backed by a persistent `<company_dir>` volume and a private TLS reverse proxy or VPN tunnel) with `ENV=production`, an isolated internal-only OCI network, and a container-reachable non-loopback `--worker-host` bridge IP:

```bash
cp deploy/.env.example deploy/.env
docker network create --internal sourdough-internal
# Minimal CLI/code sandbox:
docker build -f deploy/agent-sandbox.Dockerfile -t sourdough-agent:local .
# Or full agent computer image (Chromium + Playwright + Xvfb + xdotool + scrot):
# docker build -f deploy/agent-computer.Dockerfile -t sourdough-computer:local .
ENV=production sourdough-server \
  --company-dir /var/lib/sourdough/company \
  --port 4310 \
  --worker-host 172.18.0.1 \
  --worker-port 4311 \
  --web-proxy-port 4312 \
  --oci-image sourdough-agent:local \
  --oci-network sourdough-internal
```

> **Security invariant:** Never mount `/var/run/docker.sock` inside worker containers or untrusted containers, and never bind the Control Plane (`/api/v1/*`) to a container bridge interface reachable by workers.
>
> **TLS ECH note for browsers:** `WebEgressProxy` enforces exact TLS `ClientHello` SNI == `CONNECT` authority and rejects Encrypted Client Hello (`0xFE0D`) fail-closed. `deploy/agent-computer.Dockerfile` ships a managed Chromium policy disabling ECH (`{"EncryptedClientHelloEnabled":false}`); standalone Chromium/Playwright launches outside that image should pass `--disable-features=EncryptedClientHello`.
