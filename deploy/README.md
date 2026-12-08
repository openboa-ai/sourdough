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

## External Drop-In Connector Plugins (`SOURDOUGH_CONNECTOR_MANIFESTS_DIRS`)

Sourdough Core stays 100% domain-agnostic. External services and vertical plugin packs attach cleanly without modifying Sourdough:

- **Tier A (Python Drivers / Packaged Plugins):** Install a Python package declaring `[project.entry-points."sourdough.connectors"]`.
- **Tier B (Zero-Code Drop-In Manifests):** Mount declarative `*/manifest.json` directories (`manifest_schema_version: 1`) into `/data/plugins/connectors` or any colon-separated path listed in `SOURDOUGH_CONNECTOR_MANIFESTS_DIRS`, and keep sidecar containers attached strictly to `sourdough_egress` (never `sourdough_sandbox_internal`).
- Pass any external starter company template via `sourdough init --template /path/to/template` or `POST /v1/admin/bootstrap`.
