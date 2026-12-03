# Sourdough System Architecture Overview

Document Class: **Normative Architecture Summary** · Conventions: RFC 2119 (`MUST`, `MUST NOT`, `SHALL`, `SHOULD`, `MAY`) · [System Specification (`SPEC.md`)](SPEC.md) · [Core OS Zero-Base Design](engineering/core-os-design.md) · [Agent Internal Architecture](engineering/agent-design.md) · [Product Intent](intent.md) · [Implementation Architecture](engineering/implementation-architecture.md) · [Glossary](glossary.md)

This document summarizes Sourdough's structural planes, port and proxy boundaries, strict dependency inversion, and ownership invariants. Authoritative wire contracts, Architectural Decision Records (`ADR-01`..`ADR-21`), normative requirements (`REQ-*`), and recovery state machines reside in [SPEC.md](SPEC.md), [core-os-design.md](engineering/core-os-design.md), and [agent-design.md](engineering/agent-design.md).

---

## 1. Domain Semantics vs. Infrastructure Topology

Sourdough maintains a strict boundary between **organizational semantics** and **execution infrastructure** ([SPEC.md §1.2](SPEC.md#12-terminology-stratification)):

- **Company (Domain Core — `1 Instance = 1 Company`):** Persistent owner of `/company/CHARTER.md`, company operational guardrails (`config.json`), dynamic authorization policies (`policies`, `policy_statements`, `policy_bindings` with `grant`/`boundary` and `Permissions Boundary`), external `Operational Pause (Kill Switch)` controls, corporate double-entry `Ledger` & `usage_records` (`ADR-15`), domain-neutral `Channel`/`Message`/`WorkItem` collaboration (`ADR-12`), `Event Router` & `Scheduler` wake orchestration (`ADR-11`), Dual-Plane Observability & append-only `audit_log` (`ADR-14`), and external `ConnectorService` obligations (`ADR-13`). Persisted through a zero-base 20-table modular schema ([core-os-design.md](engineering/core-os-design.md)) with zero external domain tables in Core DB; all external services attach strictly from `external/` implementing Core contracts in `foundation/contracts/connector.py`.
- **Employee / Agent (Autonomous Actor):** Realizes an employee with an immutable `(adapter, provider)` identity through one uniform extensible `SandboxRuntime` running unified ACP (`acpx --ttl 0`), two-layer context separation (Layer 1 company rules/mission staged read-only outside `/agent` vs. Layer 2 100% employee-owned `/agent` Git containing `AGENTS.md`, `.agents/skills/`, `MEMORY.md`, and `memory/`), optional shared `/company` branch collaboration, and one inbound Actor `Inbox` with atomic event batching ([agent-design.md](engineering/agent-design.md)).
- **Board Client (Optional Presentation Tier):** Strictly decoupled read/command client consuming versioned `:8080` Admin APIs (`ADR-07`). The Control Plane and autonomous shift loops MUST operate unattended with zero client connectivity.

---

## 2. Three-Plane Architecture, Five Pluggable Ports & Dual-Listener Proxy

Sourdough is distributed as **Immutable OCI Images** with **Externalized Configuration** (`deploy/`) enforcing **Zero Ambient Host State** and **Environment Parity** across single-host workstations, dedicated servers, Kubernetes, and cloud durable actors (`ADR-01`, `ADR-02`). Every deployment runs the identical **3-Plane** architecture with infrastructure drivers isolated behind **5 narrow Pluggable Ports** (all contracts unified under `src/sourdough/foundation/contracts/`) plus **1 Dual-Listener Control Plane Proxy**:

```mermaid
flowchart LR
  Admin["Board / Operator & External Webhooks"] <-->|":8080 admin_ingress (sourdough_egress)\nAdmin API · Read-Through Views · Signed Webhooks"| P1
  subgraph P1["Plane 1: Control Plane (sourdough-server — 1 Instance = 1 Company)"]
    Core["Core Company OS (20 Tables) + Shift Orchestration\nAgents · Dynamic Policy Engine · Operational Pause (Kill Switch)\nEvent Router & Scheduler · Collab · ActionGateway · ConnectorService · AuditService · Ledger & Usage"]
    Ports["5 Pluggable Ports (foundation/contracts/*) + Dual-Listener Proxy (runtime/proxy/)\n• Port 1: SandboxRuntime (OpenShell | Docker OCI | Cloud)\n• Port 2: RepoStore (GitHub | GenericGit | Cloud Artifacts | LocalGit)\n• Port 3: StateStore (Bounded-Context Stores + UnitOfWork: SQLite | PostgreSQL | Actor SQLite)\n• Port 4: SecretStore (/run/secrets | Env | KMS | Scoped Keychain)\n• Port 5: EventTransport (SqlEventTransport | NatsJetStreamTransport | CloudflareQueueTransport)\n• Proxy: :8000 sandbox_proxy (MCP, LLM, Git) | :8080 admin_ingress (Admin, Webhooks, Views)"]
    Core --- Ports
  end
  P1 -->|"Control RPC (gRPC / OCI API / Cloud HTTP)"| P2["Plane 2: Execution Plane\n(SandboxRuntime: OpenShell Default | Docker OCI | Cloud)\nIsolated OCI Container (/agent, /company — Default-Deny Egress)"]
  P2 -->|"Stateless POST /mcp · LLM · Git Smart HTTP (:8000 ONLY)\nEphemeral Bearer ShiftToken (Zero Secrets, Zero Reach to :8080)"| P1
  P1 <-->|"Git Smart HTTP Upstream (SecretStore Auth) & PR Publish"| P3["Plane 3: Repository Plane\n(RepoStore: GitHub Default | GenericGit | Cloud Artifacts)"]
  P1 -->|"Outbound ConnectorAdapter (SSRF HttpClient + OAuth 2.1 / SecretStore)"| Ext["External Services\n(Email, SaaS APIs, Remote MCP Servers & Standalone Execution Engines)"]
  Ext -.->|"Signed Webhooks (:8080 /v1/webhooks/*) or Adjacent EventTransport Publish"| P1
```

| Architectural Surface | Authoritative Ownership | Isolation & Portability Invariant | Governing ADR |
|---|---|---|---|
| **Plane 1: Control Plane** | Bounded-context `StateStore` (`SQLAlchemy 2.0 Core + Alembic` or swappable actor store), dynamic Policy Engine, external `Operational Pause (Kill Switch)`, `EventTransport`, `Event Router` & `Scheduler`, `ActionGateway`, `ConnectorService`, append-only `AuditService` (`audit_log`), OpenTelemetry (`OTLP` / `gen_ai.*`), Corporate General `Ledger` & `usage_records`, `SecretStore` (`runtime/secrets/`), `RuntimeConfig`, `AgentStateDir`, `Shift Orchestration` (`CompanyDispatcher` + `AgentRunner` via `foundation/contracts/execution.py`), and **Dual-Listener `Control Plane Proxy`** (`runtime/proxy/`: `:8000` `sandbox_proxy` vs. `:8080` `admin_ingress`). | `Single-Writer Control Plane` (`1 Instance = 1 Company`); identical locally and in the cloud. Mediates 100% of external service, LLM, Git, and webhook traffic; separates `:8000` sandbox proxy from `:8080` admin/webhook ingress at the TCP layer; MUST NOT share host filesystems with Plane 2 or depend on an active Client. | `ADR-01`, `ADR-04`, `ADR-05`, `ADR-06`, `ADR-08`..`ADR-16` |
| **Plane 2: Execution Plane** | Uniform extensible sandbox running ACP-compliant coding harnesses (`codex`, `claude`, `gemini` via `acpx --ttl 0`) inside kernel-isolated OCI containers/microVMs (`OpenShell` default, `Docker` via restricted socket proxy, or cloud sandboxes), differentiated by Layer 1 assigned mission, 100% employee-owned `/agent` Git state, and policies. | Pure isolated sandbox with default-deny egress: zero host mounts, zero raw or upstream Git/LLM/connector secrets, zero direct internet access, zero TCP reach to `:8080`, and strictly ONE L7 egress rule (`:8000` `advertised_url`). Fails closed when unavailable. | `ADR-03`, `ADR-04`, `ADR-09`, `ADR-16`..`ADR-20` |
| **Plane 3: Repository Plane** | Remote Git hosting (`GitHubRepoStore` default) for per-agent `/agent` and shared `/company` repositories. | Single Source of Truth for all human/agent-authored portable content (charter, persona/KPI, skills, memory, code, research, reports); eliminates split-brain SQL-to-Git sync and enables decoupled team export. | `ADR-04`, `ADR-09` |
| **External Services & `external/` Adapter Layer** | Stateless, secret-less `ConnectorAdapter` implementations living strictly outside `company/` (`src/sourdough/external/` or `entry_points("sourdough.connectors")`), implementing Core contracts in `foundation/contracts/connector.py`. | Strict DIP (`company/` ⊥ `external/` ⊥ `runtime/` ⊥ `agent/`): zero mutual imports, zero direct unguarded `httpx` egress (all outbound HTTP flows through SSRF-enforcing `HttpClient` injected by `ConnectorService`), zero DB tables in Core OS, and zero secret storage inside adapters. | `ADR-01`, `ADR-06`, `ADR-11`, `ADR-13`, `ADR-15` |

---

## 3. Non-Negotiable Authority & State Invariants

| Boundary | Authoritative Owner | Normative Invariant |
|---|---|---|
| **Dynamic Policy Engine & External Kill Switch** | `company/access/` · `company/pause.py` | Default-deny 5-step policy evaluation (`Company Guardrail Deny` -> `Explicit Deny` -> `Permissions Boundary` intersection -> `Single-Binding Grant Allow` -> `Default-Deny`) with non-escalating delegation. `Operational Pause (Kill Switch)` lives outside IAM (`company:all`, `connector:<name>`, `agent:<id>`) and revokes `ShiftToken`s synchronously (`0ms`). Prompts, titles, messages, and UI controls MUST NOT confer authority. |
| **Single-Owner Git (`/agent`, `/company`) vs. ACID DB** | `RepoStore` (`commit_sha`) vs. `StateStore` | Zero bidirectional DB-to-Git sync and zero Plane 1 FTS5 mirror. Layer 1 company rules stage outside `/agent`; `/agent` is 100% employee-owned R/W (synchronized by `AgentRunner` + `git_sync.py` with `AGENTS.md`/`MEMORY.md` size and anti-wipeout guards). Shared `/company` `main` promotion flows solely through `ActionGateway`-authorized `company.publish`. |
| **Event-First Always-On Spine** | `runtime/events/` + `company/events/` · `company/scheduler/` | Generic `EventTransport` carries dot-delimited topics and owns durable consumer offsets with zero AI OS logic inside adapters. All wakes (timers, messages, work updates, verified external connector events) traverse `EventTransport` -> `EventRouter` -> idempotent `inbox` (`UNIQUE(agent_id, event_id)` + single-active-shift lock), acknowledging MQ messages immediately after DB commit. |
| **External Connectors, Corporate Ledger & AI Usage** | `company/gateway.py` · `company/connectors/` · `company/ledger/` | Outbound `outbox_required` connector mutations execute via Transactional Outbox (`Prepare -> Dispatch -> Finalize / Reconcile`) inside `connector_outbox`. Unknown transport outcomes require original-key `reconcile()`, never blind retry. Corporate accounting (`ledger_accounts`, `ledger_transactions`, `ledger_entries`) posts immutable, balanced double-entry entries (`SUM(debit) == SUM(credit)`, derived balances, zero daily budget locks); `usage_records` tracks shift-level AI tokens separately across `api_usage` vs. `subscription` `billing_mode`. |
| **Dual-Plane Observability & Security Audit** | `foundation/telemetry.py` · `company/audit.py` | High-frequency execution telemetry runs via standard OpenTelemetry (`OTLP` + `gen_ai.*` SemConv + local JSONL fallback, opt-in content capture OFF, mandatory `foundation/scrubbing.py`) with zero Core DB writes. Governance mutations (in-transaction) and all boundary denials persist in append-only `audit_log`, linked to operational traces via W3C `trace_id`. |
| **Multi-Instance Isolation & Parity** | `deploy/` OCI Packaging & Externalized Bindings | Co-located or clustered instances (`1 Instance = 1 Company`) MUST maintain disjoint `SOURDOUGH_DATA_DIR` volumes, `SecretStore` scopes, ingress bindings, repository targets, and `instance_id`-scoped sandbox workspaces so lifecycle operations on one instance cannot affect sibling instances. |

---

## 4. Phased Delivery & Qualification Order

Specifications define target contracts, not observed execution proof. Qualification progresses through four sequential phases defined in [SPEC.md §10](SPEC.md#10-falsifiable-qualification-matrix--phased-delivery) and [Development Roadmap](engineering/development-roadmap.md):

1. **Phase 1A & 1B — Minimal Viable Control Plane -> Full 20-Table Core OS & 5-Port Runtime:** Offline deterministic unit, contract, and `Hypothesis` suites (`$0` CI via `tests/fakes/` and `tests/contracts/`).
2. **Phase 2 — Live Isolated Canaries & Shared `/company`:** Live co-located deployment via `deploy/docker-compose.yml` against real `OpenShell` / `Docker` sandboxes proving kernel isolation, `:8000` vs. `:8080` TCP isolation, remote GitHub sync, and multi-agent `/company` PR collaboration.
3. **Phase 3 — Optional Board Client UI:** Schema-driven configuration (`config.get` / `config.patch`), remote read-only `/agent` & `/company` inspection, Ledger views, and isolated Read-Through external connector widgets consuming `:8080` Admin APIs.
4. **Phase 4 — Cluster & Cloud IaC Packs:** Kubernetes (`deploy/cloud/k8s/`) and Edge/Durable-Actor (`deploy/cloud/edge/`) deployment packs preserving identical 5-port runtime and stateless `external/` behavior with zero business-logic edits.
