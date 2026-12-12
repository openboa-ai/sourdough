# Deploying a Sourdough Sovereign Node

Every deployment profile—local laptop (`sourdough up`), self-hosted 24/7 VPS/BYOC (`docker compose up -d`), and dedicated single-tenant cloud boxes—runs the **exact same `sourdough-server` binary** over per-company embedded SQLite 3.45+ WAL (`state.db`), bare Git (`workspace.git/`), content-addressed `blobs/`, and AES-256-GCM encrypted `vault` storage.

See [`docs/reference/deployment.md`](../docs/reference/deployment.md) for the authoritative Three Deployment Profiles, continuous WAL PITR backup guidance, MicroVM sandbox isolation requirements for `ENV=production`, and split-brain-safe `export` / `import` / `move` runbooks.

## Local-First Quick Start (`< 1s`)

```bash
sourdough up --port 4310
sourdough open
```

## Self-Hosted 24/7 Container

```bash
cp deploy/.env.example deploy/.env
docker compose -f deploy/docker-compose.yml up -d --build
```

> **Security invariant:** Never mount `/var/run/docker.sock` inside the secret-holding `sourdough-server` container. In `ENV=production`, configure an isolated MicroVM or user-space-kernel `SandboxProvider`.
