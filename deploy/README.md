# Deploying a Sourdough Sovereign Node

Every deployment profile—local laptop (`sourdough up`), self-hosted 24/7 VPS/BYOC, and dedicated single-tenant cloud boxes—runs the **exact same `sourdough-server` binary** over per-company embedded SQLite 3.45+ WAL (`state.db`), bare Git (`workspace.git/`), and AES-256-GCM encrypted `vault.enc` storage.

See [`docs/reference/api-and-cli.md`](../docs/reference/api-and-cli.md#3-deployment-profiles--open-core-boundary) for the authoritative deployment profiles, split Control/Worker listeners, and `ENV=production` sandbox isolation requirements.

## Local-First Quick Start

```bash
sourdough up --port 4310
sourdough init --name "Acme"
sourdough briefing
```

## Self-Hosted 24/7 Host / VPS

Run `sourdough-server` as a host/VM service (backed by a persistent `<company_dir>` volume and a private TLS reverse proxy or VPN tunnel) with `ENV=production` and an isolated rootless OCI or MicroVM `SandboxProvider`:

```bash
cp deploy/.env.example deploy/.env
ENV=production sourdough-server --company-dir /var/lib/sourdough/company --port 4310
```

> **Security invariant:** Never mount `/var/run/docker.sock` inside worker containers or untrusted containers, and never bind the Control Plane (`/api/v1/*`) to a container bridge interface reachable by workers.
