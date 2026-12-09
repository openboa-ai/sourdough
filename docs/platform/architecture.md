# Platform Architecture

**Purpose:** Preserve identical security, failure, and durability boundaries from a single developer workstation to a Kubernetes cluster—while keeping the core modular and pluggable behind five narrow infrastructure ports.

---

## 1. Three-Plane Topology

Every Sourdough deployment consists of exactly three physical/logical planes:

```mermaid
flowchart TB
  subgraph P1["Plane 1 · Single-Writer Control Plane (sourdough-server)"]
    direction LR
    ADMIN[":8080 admin_ingress\nBoard API · SSE · Webhooks · Views"]
    CORE["Company OS Kernel\nPolicy · Work · Ledger · Budgets · Scheduler · Outbox"]
    PROXY[":8000 sandbox_proxy\n/v1/actions* · /v1/llm/* · /v1/git/repo.git/*"]
    STATE[("SSOT 1: Core DB\n(SQLite / PostgreSQL)\n+ AgentStateDir")]
  end

  subgraph P2["Plane 2 · Execution Plane (Kernel-Isolated Sandbox)"]
    AGENT["sourdough-agent Container / MicroVM\nacpx Harness · sd CLI · sourdough_client · git CLI\n(Zero Secrets · Zero Host Mounts · Default-Deny Egress)"]
  end

  subgraph P3["Plane 3 · Repository Plane (Single Git Repo)"]
    REPO[("SSOT 2: /repo\nLocalGitRepoStore (default)\nor GitHubRepoStore")]
  end

  BOARD["Human Board\nCLI / Optional Board Client / Desktop"] -->|:8080| ADMIN
  EXT["External Services\nGitHub · Remote MCP · Webhooks"] -.->|Signed Webhook :8080| ADMIN
  CORE -->|SSRF-Pinned HTTPS + SecretStore| EXT
  AGENT -->|"Only Allowed Egress: :8000 + Bearer ShiftToken"| PROXY
  CORE <--> STATE
  PROXY -->|"Git Smart HTTP + pre-receive Gate"| REPO
```

| Plane | Responsibility | Hard Security Boundary |
|---|---|---|
| **Plane 1 (`Control Plane`)** | Single-writer ACID orchestration, authorization, `Operational Pause`, double-entry ledger, transactional outbox, credential injection, and shift lifecycle. | Holds `SecretStore`, `StateStore`, and external network egress. Never executes untrusted employee code in-process. |
| **Plane 2 (`Execution Plane`)** | Ephemeral/warm kernel-isolated sandboxes running `acpx` harnesses, `sd` CLI, `sourdough_client`, and standard `git` CLI. | Default-deny egress permitting **only** Plane 1 `:8000`; zero TCP reach to `:8080`; zero host bind mounts; zero raw credentials. |
| **Plane 3 (`Repository Plane`)** | Durable versioned file custody (`CHARTER.md`, `company/**`, `agents/<id>/**`, `.sourdough/**`). | Accessed by employees exclusively via Plane 1's Git Proxy (`/v1/git/repo.git/*`) behind native `pre-receive` path gates. |

---

## 2. Five Pluggable Infrastructure Ports + Dual-Listener Proxy

All infrastructure dependencies live behind narrow Tier 0 Protocols in `src/sourdough/foundation/contracts/` with swappable implementations in `src/sourdough/runtime/`:

| Port | Contract Module | Default Implementation | Optional Swappable Backends |
|---|---|---|---|
| **Port 1 · `SandboxRuntime`** | `foundation/contracts/sandbox.py` | `OpenShellSandboxRuntime` / `DockerSandboxRuntime` (via restricted `socket_proxy_url`) | Cloud container / microVM sandboxes |
| **Port 2 · `RepoStore`** | `foundation/contracts/repos.py` | `LocalGitRepoStore` (`<data_dir>/repo.git`) | `GitHubRepoStore` (remote GitHub sync) |
| **Port 3 · `StateStore`** | `foundation/contracts/state.py` | `SQLAlchemy 2.0 Core` + `Alembic` over local SQLite WAL | PostgreSQL (`psycopg`) |
| **Port 4 · `SecretStore`** | `foundation/contracts/secrets.py` | `FileSecretStore` (`0o600` encrypted/protected dir) | `EnvSecretStore`, scoped `KeychainSecretStore`, cloud KMS |
| **Port 5 · `EventTransport`** | `foundation/contracts/events.py` | `SqlEventTransport` (`events.sqlite`) | `NatsJetStreamTransport` (with `event_outbox` relay) |

**Dual-Listener Proxy (`runtime/proxy/`):** A single `sourdough-server` process serves two isolated `uvicorn` listeners (`DualListenerServer`) so untrusted sandboxes can never reach operator/webhook routes at the TCP layer:
- **`:8000` `sandbox_proxy`** (sandbox internal network only): `/v1/actions*`, `/v1/llm/{provider}/*`, `/v1/git/repo.git/*`.
- **`:8080` `admin_ingress`** (operator/external network only): `/healthz`, `/v1/admin/*`, `/v1/webhooks/{name}`, `/v1/connectors/{name}/views/{view_id}`, optional SPA bundle.

---

## 3. Closed-Loop Company Factory Layers

Sourdough organizes its Control Plane capabilities into five stacked layers—each depending strictly on guarantees below it:

1. **Layer 1 — Sovereign Compute, Custody & Governance Kernel:** 3-SSOT storage, dynamic IAM, `Operational Pause`, audit log, 5 pluggable ports, dual-listener proxy.
2. **Layer 2 — Agent Harness & Scale-Safe Tooling:** Transactional Shift FSM, ACP harness (`acpx`), Context VM, `ActionGateway`, `sd` CLI & `sourdough_client`.
3. **Layer 3 — Organizational Coordination & Economics:** Unified Work Graph, Plane 1 verification & merge gates, Event Router & Timers, Double-Entry General Ledger & Budget Thermostat.
4. **Layer 4 — External World & App Surface:** Zero-secret `external/` connector drivers, SSRF transport, Transactional Outbox, Read-Through views.
5. **Layer 5 — Readiness, Effectiveness & Qualitative Signals (`company/intelligence/`):** Proactive 8-pillar `L1`–`L5` Company Readiness with `L5` live-connector gating, pure-SQL Effectiveness v2 with double-count-free `shift_id`-union attribution, and closed-loop 7-day qualitative friction/delight RSI over `operational_signals` ([Company Readiness](../capabilities/company-readiness.md), [Effectiveness & Signals](../capabilities/effectiveness-and-signals.md), [D-14](../engineering/decisions/D-14-readiness-effectiveness-rsi.md)).

## Related Pages

- [Package Topology & Naming Canon](../engineering/package-topology.md)
- [Active Architecture Decisions](../engineering/decisions/README.md)
