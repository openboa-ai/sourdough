# Sourdough System Architecture Overview

Document Class: **Normative Architecture Summary** · Conventions: RFC 2119 (`MUST`, `MUST NOT`, `SHALL`, `SHOULD`, `MAY`) · [System Specification (`SPEC.md`)](SPEC.md) · [Product Intent](intent.md) · [Implementation Architecture](engineering/implementation-architecture.md) · [Glossary](glossary.md)

This document summarizes Sourdough's structural planes, port boundaries, and ownership invariants. Authoritative wire contracts, Architectural Decision Records (`ADR-01`..`ADR-07`), normative requirements (`REQ-*`), and recovery state machines reside in [SPEC.md](SPEC.md).

---

## 1. Domain Semantics vs. Infrastructure Topology

Sourdough maintains a strict boundary between **organizational semantics** and **execution infrastructure** ([SPEC.md §1.2](SPEC.md#12-terminology-stratification)):

- **Company (Domain Core):** Persistent owner of the `Company Charter`, principals, roles, single-grant RBAC policies, fail-closed `Pause` holds, double-entry `Ledger`, `Channel`/`Message` streams, governance `Approval`s, durable `Artifact`s, `Timer`s, `Event Bus`, and external obligations. Persisted across **16 `STRICT` Core tables** (`src/sourdough/foundation/storage/core.sql`), extensible exclusively through declarative `DomainPlugin` packs (such as `trading`).
- **Employee / Agent (Autonomous Actor):** Realizes an employee through one inbound Actor `Inbox` with atomic event batching, one remote Git-backed personal `Desk` (`/desk`), optional shared `/workspace` branch collaboration, and kernel-isolated shift execution inside `SandboxRuntime`.
- **Board Client (Optional Presentation Tier):** Strictly decoupled read/command client consuming versioned Control Plane APIs (`ADR-07`). The Control Plane and autonomous shift loops MUST operate unattended with zero client connectivity.

---

## 2. Three-Plane Architecture & Five Pluggable Ports

Sourdough is distributed as **Immutable OCI Images** with **Externalized Configuration** (`deploy/`) enforcing **Zero Ambient Host State** and **Environment Parity** across single-host workstations, dedicated servers, Kubernetes, and cloud durable actors (`ADR-01`, `ADR-02`). Every deployment runs the identical **3-Plane** architecture with all infrastructure dependencies isolated behind five narrow ports:

```mermaid
flowchart LR
  Board["Board (Human Principal)\nOptional Board Client / CLI"] <-->|"Versioned Control Plane API\n(Projections, Commands, config.get/patch)"| P1
  subgraph P1["Plane 1: Control Plane (sourdough-server — Single-Writer Control Plane)"]
    Core["Core Company OS + Shift Orchestration\nIdentity/RBAC/Pause · Gateway · Inbox · Dispatcher/Runner\nTimer & Event Bus · Interactions · Ledger"]
    Ports["Pluggable Control-Plane Ports\n• StateStore (SQLAlchemy 2.0 Core + Alembic: SQLite | PostgreSQL | Swappable Actor SQLite)\n• SecretStore (/run/secrets | Env | KMS | Scoped Keychain)\n• RuntimeConfig (/data/config.json, CAS & RFC 7396)\n• Control Plane Proxy (/v1/gateway/*, /mcp, /v1/llm/{provider}/*, /v1/git/*)"]
    Core --- Ports
  end
  P1 -->|"Control RPC (gRPC / OCI API / Cloud HTTP)"| P2["Plane 2: Execution Plane\n(SandboxRuntime: OpenShell Default | Docker OCI | Cloud)\nIsolated OCI Container (/desk, /workspace, /sdk — Default-Deny Egress)"]
  P2 -->|"Code Mode · MCP · LLM · Git Smart HTTP (/v1/git/*)\nEphemeral Bearer ShiftToken ONLY (Zero Secrets, Zero Direct Internet)"| P1
  P1 <-->|"Git Smart HTTP Upstream (SecretStore Auth) & PR Publish"| P3["Plane 3: Repository Plane\n(RepoStore: GitHub Default | GenericGit | Cloud Artifacts)"]
  P1 -->|"Authorized MaskedSecret-Injected Calls"| Ext["External Zone\n(Connectors & Isolated Domain Execution Engines)"]
```

| Architectural Surface | Authoritative Ownership | Isolation & Portability Invariant | Governing ADR |
|---|---|---|---|
| **Plane 1: Control Plane** | `StateStore` (`SQLAlchemy 2.0 Core + Alembic` or swappable actor store), 5-stage `CompanyGateway`, `SecretStore`, `RuntimeConfig`, `AgentStateDir`, derived FTS5 `MemoryIndex`, `Shift Orchestration` (`CompanyDispatcher` + `AgentRunner`), and `Control Plane Proxy` (Code Mode, MCP, per-provider transparent LLM Proxy, and `/v1/git/*` Git Proxy). | `Single-Writer Control Plane` per deployed instance; identical locally and in the cloud. Mediates 100% of external service, LLM, and Git traffic; MUST NOT share host filesystems with Plane 2 or depend on an active Client. | `ADR-01`, `ADR-04`, `ADR-05`, `ADR-06` |
| **Plane 2: Execution Plane** | Untrusted employee code, CLI-first coding agents (`Codex CLI`, `Claude Code`, `Gemini CLI`), and Code Mode script execution inside kernel-isolated OCI containers/microVMs (`OpenShell` default, `Docker` via restricted socket proxy, or cloud sandboxes). | Pure isolated sandbox with default-deny egress: zero host mounts, zero raw or upstream Git/LLM secrets, zero direct internet access, and strictly ONE L7 egress rule (`advertised_url`). Fails closed when unavailable. | `ADR-03`, `ADR-04` |
| **Plane 3: Repository Plane** | Remote Git hosting (`GitHubRepoStore` default) for per-agent `/desk` and shared `/workspace` repositories. | Single Source of Truth for agent files; eliminates split-brain writes and enables compute-location-independent portability. | `ADR-04` |
| **External Zone (Connectors, Plugins & Execution Engines)** | Secret-less protocol `Connector` adapters, pure declarative `DomainPlugin` packs, and isolated external domain execution engines (such as an external trading execution engine for the opt-in `trading` plugin). | Zero RBAC logic, zero LLM loops, zero schedulers, and zero imports inside Core Company OS; connectors receive single-consumption `MaskedSecret` strictly from `CompanyGateway` during Boundary B dispatch. | `ADR-01`, `ADR-06` |

---

<a id="dependency-and-authority-boundaries"></a>

## 3. Non-Negotiable Authority & State Invariants

| Boundary | Authoritative Owner | Normative Invariant |
|---|---|---|
| **Identity, Authorization & Pause** | `company/access.py` · `company/gateway.py` | Default-deny single-grant RBAC (no combining permissions across separate grants). Prompts, titles, messages, and UI controls MUST NOT confer authority. Whole-company `Pause` fails closed for all Agent calls and revokes active `ShiftToken`s synchronously. |
| **Single-Writer `/desk` & Shared `/workspace`** | `RepoStore` (`commit_sha`) | Only Plane 2 mutates `/desk` during a shift; Plane 1 deterministically projects `AGENTS.md` and `skills/**` and discards agent modifications to projected paths on `sync_back`. `MemoryIndex` (FTS5) is a pure derived search index updated strictly post-`sync_back`. Shared `/workspace` promotion to `main` flows solely through Gateway-authorized `workspace.publish`. |
| **Conversation vs. Work vs. Governance** | `company/interactions.py` · `company/events.py` · `company/inbox.py` | Messages enter through `channel.post` -> `EventBus` -> Actor `Inbox`. Message delivery MAY wake an addressed employee but MUST NOT mutate budgets, transfer custody, or execute external orders. `Approval` is reserved strictly for governance (`permission` JIT Grants and `board_approval`). |
| **External Effects & Corporate Ledger** | `company/gateway.py` · `company/ledger.py` | External effects execute via Boundary A/B/C transactional outbox idempotency (`gateway_call`). Unknown transport outcomes require original-key reconciliation, never blind retry. Every economic event posts balanced double-entry entries (`SUM(amount_minor) = 0` per `tx_id`) in `journal`. |
| **Multi-Instance Isolation & Parity** | `deploy/` OCI Packaging & Externalized Bindings | Co-located or clustered instances MUST maintain disjoint `SOURDOUGH_DATA_DIR` volumes, `SecretStore` scopes, ingress bindings, repository targets, and `instance_id`-scoped sandbox workspaces so lifecycle operations on one instance cannot affect sibling instances. |

---

## 4. Phased Delivery & Qualification Order

Specifications define target contracts, not observed execution proof. Qualification progresses through four sequential phases defined in [SPEC.md §10](SPEC.md#10-falsifiable-qualification-matrix--phased-delivery):

1. **Phase 1 — Core 5-Port Runtime & OCI Packaging:** Offline deterministic contract suite (`$0` CI via `tests/fakes/`) proving all five ports, `RuntimeConfig` CAS/RFC 7396 enforcement, Control Plane Proxy + Code Mode, fail-closed `SandboxRuntime`, `Startup Reconciliation`, and concurrent multi-instance isolation.
2. **Phase 2 — Live Isolated Canaries & Shared `/workspace`:** Live co-located deployment via `deploy/docker-compose.yml` against real `OpenShell` / `Docker` sandboxes proving host DB denial, cross-instance and peer `/desk` denial, unauthorized L7 egress denial, cgroup enforcement, remote GitHub sync, and multi-agent `/workspace` PR collaboration.
3. **Phase 3 — Optional Board Client UI:** Schema-driven configuration (`config.get` / `config.patch`) and remote read-only Desk/Workspace inspection consuming versioned Control Plane APIs.
4. **Phase 4 — Cluster & Cloud IaC Packs:** Kubernetes (`deploy/cloud/k8s/`) and Edge/Durable-Actor (`deploy/cloud/edge/`) deployment packs preserving identical 5-port runtime behavior with zero business-logic edits.
