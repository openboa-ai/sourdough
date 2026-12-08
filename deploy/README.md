# Sourdough Deployment Packs (`deploy/`)

Sourdough packages its **Three-Plane Architecture** (`Plane 1: Control Plane`, `Plane 2: Execution Plane`, `Plane 3: Repository Plane`) as immutable OCI images and declarative IaC manifests with strict **environment parity** across single-host workstations, Kubernetes clusters, and cloud edge durable actors (`ADR-01`, `ADR-02`, `ADR-16`).

## Available Deployment Targets

| Target | Path | Port 1 (`SandboxRuntime`) | Port 2 (`RepoStore`) | Port 3 (`StateStore`) | Port 4 (`SecretStore`) | Port 5 (`EventTransport`) |
|---|---|---|---|---|---|---|
| **Local Workstation / Single Host** | [docker-compose.yml](docker-compose.yml) · [.env.example](.env.example) | `OpenShell` or hardened `Docker` (restricted socket proxy) | `LocalGitRepoStore` (`/data/repo.git`) or `GitHubRepoStore` | SQLite WAL (or `--profile postgres`) | `/run/secrets/*` (`FileSecretStore`) | `SqlEventTransport` (or `--profile nats`) |
| **Kubernetes Cluster** | [cloud/k8s/](cloud/k8s/README.md) | `OpenShell` K8s / Agent Sandbox CRD + `NetworkPolicy` | `LocalGitRepoStore` PVC or `GitHubRepoStore` | PostgreSQL 17 `StatefulSet` | External Secrets `/run/secrets/*` | `NatsJetStreamTransport` (`StatefulSet`) |
| **Edge / Durable Actor** | [cloud/edge/](cloud/edge/README.md) | Remote Cloud OCI Sandboxes | `GitHubRepoStore` / Cloud Artifact Git | Durable Object SQLite (`CompanyControlPlaneActor`) | Workers Secrets (`wrangler secret put`) | `CloudflareQueueTransport` + Alarms |

## Immutable OCI Images

- [control-plane.Dockerfile](control-plane.Dockerfile): Plane 1 (`sourdough-server`, non-root `1000:1000`, exposes `:8000` internal sandbox proxy and `:8080` admin/webhook ingress).
- [agent-sandbox.Dockerfile](agent-sandbox.Dockerfile): Plane 2 (`sourdough-agent`, non-root `1000:1000`, bundles `acpx`, official ACP adapters/CLIs, and stdlib `sd` CLI / `sourdough_client`, zero Plane 1 code).

## Invariants Enforced Across Every Pack

1. **Single-Writer Control Plane:** Exactly one active Control Plane writer per company (`1 Instance = 1 Company`).
2. **Dual-Listener Proxy Isolation:** Plane 2 sandboxes can reach ONLY `:8000` (`sandbox_proxy`) with an ephemeral `ShiftToken` and have zero network route to `:8080` (`admin_ingress`), `StateStore`, `EventTransport`, or public internet egress.
3. **Zero Hardcoded Secrets & Zero Ambient Host State:** All state resides under explicit deploy-time mounts/bindings and all credentials resolve strictly inside Plane 1 `SecretStore`.

## Optional Integrated Paper Arena Overlay (`docker-compose.doughnut.yml`)

Pair Sourdough with a paper-only Doughnut (`nautilus-arena`) instance attached strictly to `sourdough_egress` (unreachable from Plane 2 `sourdough_sandbox_internal`), using role-tiered default profiles (`ceo` -> `gpt-6.2-sol`, `default` -> `gpt-6.1-terra`):

```sh
export DOUGHNUT_WEBHOOK_SECRET="whsec_$(openssl rand -base64 24)"
docker compose -f deploy/docker-compose.yml -f deploy/docker-compose.doughnut.yml up -d --build
python3 deploy/scripts/bootstrap_quant_stack.py \
  --admin-url http://127.0.0.1:8080 \
  --doughnut-internal-url http://nautilus-arena:8090 \
  --doughnut-health-url http://127.0.0.1:8090/healthz
```
