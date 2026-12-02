# Sourdough System Architecture Overview

Document Class: **Normative Architecture Summary (v2)** · Conventions: RFC 2119 (`MUST`, `MUST NOT`, `SHALL`, `SHOULD`, `MAY`) · [System Specification (`SPEC.md`)](SPEC.md) · [Product Intent](intent.md) · [Implementation Architecture](engineering/implementation-architecture.md) · [Glossary](glossary.md)

This document summarizes Sourdough's structural planes, port boundaries, and ownership invariants. Authoritative wire contracts, Architectural Decision Records (`ADR-01`..`ADR-07`), normative requirements (`REQ-*`), and recovery state machines reside in [SPEC.md](SPEC.md).

---

## 1. Domain Semantics vs. Infrastructure Topology

Sourdough maintains a strict boundary between **organizational semantics** and **execution infrastructure** ([SPEC.md §1.2](SPEC.md#12-terminology-stratification)):

- **Company (Domain Core):** Persistent owner of the `Company Charter`, principals, roles, single-grant RBAC policies, fail-closed `Pause` holds, double-entry `Ledger`, `Channel`/`Message` streams, governance `Approval`s, durable `Artifact`s, `Timer`s, `Event Bus`, and external obligations. Persisted across **16 `STRICT` Core tables** (`src/sourdough/foundation/storage/core.sql`), extensible exclusively through declarative `DomainPlugin` packs (such as `trading`).
- **Employee / Agent (Autonomous Actor):** Realizes an employee through one inbound Actor `Inbox` with atomic event batching, one remote Git-backed personal `Desk` (`/desk`), optional shared `/workspace` branch collaboration, and kernel-isolated shift execution inside `SandboxRuntime`.
- **Board Client (Optional Presentation Tier):** Strictly decoupled read/command client consuming versioned Control Plane APIs (`ADR-07`). The Control Plane and autonomous shift loops MUST operate unattended with zero client connectivity.

---

## 2. Four-Plane Topology & Five Pluggable Infrastructure Ports

Sourdough is distributed as **Immutable OCI Artifacts** with **Externalized Configuration** (`deploy/`) enforcing **Zero Ambient Host State** and **Environment Parity** across single-host co-location and clustered deployments (`ADR-02`). All infrastructure dependencies sit behind five narrow ports:

```mermaid
flowchart LR
  Board["Board (Human Principal)\nOptional Board Client / CLI"] <-->|"Versioned Control Plane API\n(Projections, Commands, config.get/patch)"| P1
  subgraph P1["Plane 1: Control Plane (sourdough-server — Single-Writer ACID Actor)"]
    Core["Core Company OS\nIdentity/RBAC/Pause · Gateway · Inbox\nTimer & Event Bus · Interactions · Ledger"]
    Ports["Pluggable Control-Plane Ports\n• StateStore (SQLite | Durable Actor | PostgreSQL)\n• SecretStore (/run/secrets | Env | KMS | Scoped Keychain)\n• RuntimeConfig (/data/config.json, CAS & RFC 7396)\n• Unified ASGI Ingress (/v1/gateway/*, /mcp, /v1/llm/*)"]
    Core --- Ports
  end
  P1 <-->|"Work Lease · Ephemeral Token Lifecycle"| P2["Plane 2: Orchestration Plane\n(CompanyDispatcher + AgentRunner — Embedded or Extractable)"]
  P2 -->|"Control RPC (gRPC / OCI API / Cloud HTTP)"| P3["Plane 3: Execution Plane\n(SandboxRuntime: OpenShell Default | Docker OCI | Cloud)\nIsolated OCI Container (/desk, /workspace, /sdk)"]
  P3 -->|"Code Mode RPC (/v1/gateway/call) | MCP (/mcp) | LLM (/v1/llm/*)\nEphemeral Bearer ShiftToken ONLY (Zero Secrets, Zero Host FS)"| P1
  P3 -.->|"git fetch / commit / push\n(Ephemeral Env-Only GIT_CONFIG_* Auth)"| P4["Plane 4: Repository Plane\n(RepoStore: GitHub Default | GenericGit | Cloud Artifacts)"]
  P1 -->|"Authorized MaskedSecret-Injected Calls"| Ext["External Services\n(Connectors & Domain Venues)"]
```

| Architectural Surface | Authoritative Ownership | Isolation & Portability Invariant | Governing ADR |
|---|---|---|---|
| **Plane 1: Control Plane** | `StateStore`, 5-stage `CompanyGateway`, `SecretStore`, `RuntimeConfig`, `AgentStateDir`, CQRS derived FTS5 `MemoryIndex`, and `Unified ASGI Ingress`. | `Single-Writer ACID Actor` per deployed instance; MUST NOT share host filesystems with Plane 3 or depend on an active Client. | `ADR-01`, `ADR-05`, `ADR-06` |
| **Plane 2: Orchestration Plane** | Atomic `Inbox` work leasing, `ShiftToken` and `RepoToken` lifecycle, `SandboxRuntime` supervision, `RepoStore` sync coordination, and shift settlement. | Embedded async worker pool by default; zero direct `sqlite3` imports or host-path dependencies inside `AgentRunner`, enabling stateless worker extraction. | `ADR-01` |
| **Plane 3: Execution Plane** | Untrusted employee code, CLI tools, and Code Mode script execution inside kernel-isolated OCI containers/microVMs (`OpenShell` default, `Docker` OCI fallback, or cloud sandboxes). | Separate server and network namespace from Plane 1; zero host mounts, zero raw company secrets, default-deny L7 egress permitting only `advertised_url` Ingress and allowed Git remote; fails closed when unavailable. | `ADR-03` |
| **Plane 4: Repository Plane** | Remote Git hosting (`GitHubRepoStore` default) for per-agent `/desk` and shared `/workspace` repositories. | Single Source of Truth for agent files; eliminates split-brain writes and enables compute-location-independent portability. | `ADR-04` |
| **External Connectors & Domain Plugins** | Secret-less protocol `Connector` adapters and pure declarative `DomainPlugin` packs (`schema_pack`, `actions`, `skills`, `event_topics`, `projections`). | Zero RBAC logic, zero LLM loops, zero schedulers; receive single-consumption `MaskedSecret` strictly from `CompanyGateway` during Boundary B dispatch. | `ADR-01`, `ADR-06` |

---

<a id="dependency-and-authority-boundaries"></a>

## 3. Non-Negotiable Authority & State Invariants

| Boundary | Authoritative Owner | Normative Invariant |
|---|---|---|
| **Identity, Authorization & Pause** | `company/access.py` · `company/gateway.py` | Default-deny single-Grant RBAC (`zero cross-grant splicing`). Prompts, titles, messages, and UI controls MUST NOT confer authority. Whole-company `Pause` fails closed for all Agent calls and revokes active `ShiftToken`s synchronously. |
| **Single-Writer `/desk` & Shared `/workspace`** | `RepoStore` (`commit_sha`) | Only Plane 3 mutates `/desk` during a shift; Plane 1 deterministically projects `AGENTS.md` and `skills/**` and discards agent modifications to projected paths on `sync_back`. `MemoryIndex` (FTS5) is a pure CQRS derived read-model updated strictly post-`sync_back`. Shared `/workspace` promotion to `main` flows solely through Gateway-authorized `workspace.publish`. |
| **Conversation vs. Work vs. Governance** | `company/interactions.py` · `company/events.py` · `company/inbox.py` | Messages enter through `channel.post` -> `EventBus` -> Actor `Inbox`. Message delivery MAY wake an addressed employee but MUST NOT mutate budgets, transfer custody, or execute external orders. `Approval` is reserved strictly for governance (`permission` JIT Grants and `board_approval`). |
| **External Effects & Corporate Ledger** | `company/gateway.py` · `company/ledger.py` | External effects execute via Boundary A/B/C transactional outbox idempotency (`gateway_call`). Unknown transport outcomes require original-key reconciliation, never blind retry. Every economic event posts balanced double-entry entries (`SUM(amount_minor) = 0` per `tx_id`) in `journal`. |
| **Multi-Instance Isolation & Parity** | `deploy/` OCI Packaging & Externalized Bindings | Co-located or clustered instances MUST maintain disjoint `SOURDOUGH_DATA_DIR` volumes, `SecretStore` scopes, ingress bindings, repository targets, and `instance_id`-scoped sandbox workspaces so lifecycle operations on one instance cannot affect sibling instances. |

---

## 4. Phased Delivery & Qualification Order

Specifications define target contracts, not observed execution proof. Qualification progresses through four sequential phases defined in [SPEC.md §10](SPEC.md#10-falsifiable-qualification-matrix--phased-delivery):

1. **Phase 1 — Core 5-Port Runtime & OCI Packaging:** Offline deterministic contract suite (`$0` CI via `tests/fakes/`) proving all five ports, `RuntimeConfig` CAS/RFC 7396 enforcement, Unified ASGI Ingress + Code Mode, fail-closed `SandboxRuntime`, `Startup Reconciliation`, and concurrent multi-instance isolation.
2. **Phase 2 — Live Isolated Canaries & Shared `/workspace`:** Live co-located deployment via `deploy/docker-compose.yml` against real `OpenShell` / `Docker` sandboxes proving host DB denial, cross-instance and peer `/desk` denial, unauthorized L7 egress denial, cgroup enforcement, remote GitHub sync, and multi-agent `/workspace` PR collaboration.
3. **Phase 3 — Optional Board Client UI:** Schema-driven configuration (`config.get` / `config.patch`) and remote read-only Desk/Workspace inspection consuming versioned Control Plane APIs.
4. **Phase 4 — Cluster & Cloud IaC Packs:** Kubernetes (`deploy/cloud/k8s/`) and Edge/Durable-Actor (`deploy/cloud/edge/`) deployment packs preserving identical 5-port runtime behavior with zero business-logic edits.
