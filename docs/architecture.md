# Sourdough System Architecture Overview

Document Class: **Normative Architecture Summary** · Conventions: RFC 2119 (`MUST`, `MUST NOT`, `SHALL`, `SHOULD`, `MAY`) · [System Specification (`SPEC.md`)](SPEC.md) · [Core OS Zero-Base Design](engineering/core-os-design.md) · [Product Intent](intent.md) · [Implementation Architecture](engineering/implementation-architecture.md) · [Glossary](glossary.md)

This document summarizes Sourdough's structural planes, port boundaries, and ownership invariants. Authoritative wire contracts, Architectural Decision Records (`ADR-01`..`ADR-16`), normative requirements (`REQ-*`), and recovery state machines reside in [SPEC.md](SPEC.md) and [core-os-design.md](engineering/core-os-design.md).

---

## 1. Domain Semantics vs. Infrastructure Topology

Sourdough maintains a strict boundary between **organizational semantics** and **execution infrastructure** ([SPEC.md §1.2](SPEC.md#12-terminology-stratification)):

- **Company (Domain Core — `1 Instance = 1 Company`):** Persistent owner of `/company/CHARTER.md`, company operational guardrails (`config.json`), dynamic authorization policies (`policies`, `policy_statements`, `policy_bindings` with `grant`/`boundary` and `Permissions Boundary`), external `Operational Pause (Kill Switch)` controls, corporate double-entry `Ledger` & `usage_records` (`ADR-15`), domain-neutral `Channel`/`Message`/`WorkItem` collaboration (`ADR-12`), `Event Router` & `Scheduler` wake orchestration (`ADR-11`), Dual-Plane Observability & append-only `audit_log` (`ADR-14`), and external `ConnectorService` obligations (`ADR-13`). Persisted through a zero-base 20-table modular schema ([core-os-design.md](engineering/core-os-design.md)) with zero external domain tables in Core DB; all external services attach strictly from `external/` implementing Core contracts in `foundation/contracts/connector.py`.
- **Employee / Agent (Autonomous Actor):** Realizes an employee through one uniform extensible `SandboxRuntime` injected with a personal Git-backed `/agent` directory (`AGENTS.md`, `skills/`, `MEMORY.md`), optional shared `/company` branch collaboration, a reusable `ExecutionProfile` preset (snapshotted immutably on every `Shift`), and one inbound Actor `Inbox` with atomic event batching.
- **Board Client (Optional Presentation Tier):** Strictly decoupled read/command client consuming versioned Control Plane APIs (`ADR-07`). The Control Plane and autonomous shift loops MUST operate unattended with zero client connectivity.

---

## 2. Three-Plane Architecture & Six Pluggable Ports

Sourdough is distributed as **Immutable OCI Images** with **Externalized Configuration** (`deploy/`) enforcing **Zero Ambient Host State** and **Environment Parity** across single-host workstations, dedicated servers, Kubernetes, and cloud durable actors (`ADR-01`, `ADR-02`). Every deployment runs the identical **3-Plane** architecture with all infrastructure dependencies isolated behind six narrow ports:

```mermaid
flowchart LR
  Board["Board (Human Governance)\nOptional Board Client / CLI"] <-->|"Versioned Control Plane API\n(Projections, Commands, config.get/patch)"| P1
  subgraph P1["Plane 1: Control Plane (sourdough-server — 1 Instance = 1 Company)"]
    Core["Core Company OS + Shift Orchestration\nAgents · Dynamic Policy Engine · Operational Pause (Kill Switch)\nEvent Router & Scheduler (Timers · Subscriptions · Inbox · Shifts)\nCollab (Channels · Messages · Work) · ActionGateway · ConnectorService · Ledger"]
    Ports["Pluggable Control-Plane Ports\n• StateStore (SQLAlchemy 2.0 Core + Alembic: SQLite | PostgreSQL | Swappable Actor SQLite)\n• SecretStore (/run/secrets | Env | KMS | Scoped Keychain)\n• EventTransport (SqlEventTransport | NatsJetStreamTransport | CloudflareQueueTransport)\n• RuntimeConfig (/data/config.json, CAS & RFC 7396)\n• Control Plane Proxy (/v1/gateway/*, /mcp, /v1/llm/{provider}/*, /v1/git/{agent|company}.git/*, /v1/webhooks/*)"]
    Core --- Ports
  end
  P1 -->|"Control RPC (gRPC / OCI API / Cloud HTTP)"| P2["Plane 2: Execution Plane\n(SandboxRuntime: OpenShell Default | Docker OCI | Cloud)\nIsolated OCI Container (/agent, /company, /sdk — Default-Deny Egress)"]
  P2 -->|"Code Mode · MCP · LLM · Git Smart HTTP (/v1/git/*)\nEphemeral Bearer ShiftToken ONLY (Zero Secrets, Zero Direct Internet)"| P1
  P1 <-->|"Git Smart HTTP Upstream (SecretStore Auth) & PR Publish"| P3["Plane 3: Repository Plane\n(RepoStore: GitHub Default | GenericGit | Cloud Artifacts)"]
  P1 -->|"Outbound ConnectorAdapter Calls (OAuth 2.1 / SecretStore)"| Ext["External Services\n(Email, SaaS APIs, Remote MCP Servers & Standalone Execution Engines)"]
  Ext -.->|"Signed Webhooks (/v1/webhooks/*) or Adjacent EventTransport Publish"| P1
```

| Architectural Surface | Authoritative Ownership | Isolation & Portability Invariant | Governing ADR |
|---|---|---|---|
| **Plane 1: Control Plane** | `StateStore` (`SQLAlchemy 2.0 Core + Alembic` or swappable actor store), dynamic Policy Engine, external `Operational Pause (Kill Switch)`, `EventTransport` (Port 6), `Event Router` & `Scheduler`, `ActionGateway`, `ConnectorService`, append-only `AuditService` (`audit_log`), OpenTelemetry (`OTLP` / `gen_ai.*`), Corporate General `Ledger` & `usage_records`, `SecretStore` (`runtime/secrets/`), `RuntimeConfig`, `AgentStateDir`, `Shift Orchestration` (`CompanyDispatcher` + `AgentRunner`), and **Dual-Listener `Control Plane Proxy`** (`runtime/proxy/`: `:8000` `sandbox_proxy` on internal network with Code Mode Python SDK, Stateless Streamable HTTP `/mcp`, Per-Provider LLM Proxy with OAuth lock, and `/v1/git/*`; `:8080` `admin_ingress` on external network for Board API, `/v1/webhooks/*`, `/v1/connectors/*/views/*`, `/healthz`). | `Single-Writer Control Plane` (`1 Instance = 1 Company`); identical locally and in the cloud. Mediates 100% of external service, LLM, Git, and webhook traffic; separates sandbox-facing `:8000` from admin/webhook `:8080` at the TCP layer; MUST NOT share host filesystems with Plane 2 or depend on an active Client. | `ADR-01`, `ADR-04`, `ADR-05`, `ADR-06`, `ADR-08`..`ADR-16` |
| **Plane 2: Execution Plane** | Uniform extensible sandbox running CLI-first coding agents (`Codex CLI`, `Claude Code`, `Gemini CLI`) and Code Mode scripts inside kernel-isolated OCI containers/microVMs (`OpenShell` default, `Docker` via restricted socket proxy, or cloud sandboxes), differentiated solely by injected `/agent` state and policies. | Pure isolated sandbox with default-deny egress: zero host mounts, zero raw or upstream Git/LLM/connector secrets, zero direct internet access, and strictly ONE L7 egress rule (`advertised_url`). Fails closed when unavailable. | `ADR-03`, `ADR-04`, `ADR-09` |
| **Plane 3: Repository Plane** | Remote Git hosting (`GitHubRepoStore` default) for per-agent `/agent` and shared `/company` repositories. | Single Source of Truth for all human/agent-authored portable content (charter, persona/KPI, skills, memory, code, research, reports); eliminates split-brain SQL-to-Git sync and enables decoupled team export. | `ADR-04`, `ADR-09` |
| **External Services & `external/` Adapter Layer** | Stateless, secret-less `ConnectorAdapter` implementations living strictly outside `company/` (`src/sourdough/external/` or `entry_points("sourdough.connectors")`), implementing Core contracts in `foundation/contracts/connector.py`. | Strict DIP (`company/` ⊥ `external/`): zero mutual imports, zero IAM logic, zero background streaming loops, zero DB tables in Core OS, and zero secret storage inside adapters; `ConnectorService` injects single-consumption OAuth 2.1 / `SecretStore` credentials during `Dispatch`, proxies optional Read-Through views, and routes verified webhooks into Port 6 `EventTransport`. | `ADR-01`, `ADR-06`, `ADR-11`, `ADR-13`, `ADR-15` |

---

<a id="dependency-and-authority-boundaries"></a>

## 3. Non-Negotiable Authority & State Invariants

| Boundary | Authoritative Owner | Normative Invariant |
|---|---|---|
| **Dynamic Policy Engine & External Kill Switch** | `company/access/` · `company/pause.py` | Default-deny 5-step policy evaluation (`Company Guardrail Deny` -> `Explicit Deny` -> `Permissions Boundary` intersection -> `Single-Binding Grant Allow` -> `Default-Deny`) with non-escalating delegation. `Operational Pause (Kill Switch)` lives outside IAM (`company:all`, `connector:<name>`, `agent:<id>`) and revokes `ShiftToken`s synchronously (`0ms`). Prompts, titles, messages, and UI controls MUST NOT confer authority. |
| **Single-Owner Git (`/agent`, `/company`) vs. ACID DB** | `RepoStore` (`commit_sha`) vs. `StateStore` | Zero bidirectional DB-to-Git sync and zero Plane 1 FTS5 mirror (`MemoryIndex` retired). Only Plane 2 mutates `/agent` during a shift; Control Plane retains ownership of projected paths. Shared `/company` `main` promotion flows solely through `ActionGateway`-authorized `company.publish`. |
| **Event-First Always-On Spine** | `runtime/events/` (`Port 6`) + `company/events/` · `company/scheduler/` | Generic `EventTransport` carries dot-delimited topics and owns durable consumer offsets with zero AI OS logic inside adapters. All wakes (timers, messages, work updates, verified external connector events) traverse `EventTransport` -> `EventRouter` -> idempotent `inbox` (`UNIQUE(agent_id, event_id)` + single-active-shift lock), acknowledging MQ messages immediately after DB commit. |
| **External Connectors, Corporate Ledger & AI Usage** | `company/gateway.py` · `company/connectors/` · `company/ledger/` | Outbound `outbox_required` connector mutations execute via Transactional Outbox (`Prepare -> Dispatch -> Finalize / Reconcile`) inside `connector_outbox`. Unknown transport outcomes require original-key `reconcile()`, never blind retry. Corporate accounting (`ledger_accounts`, `ledger_transactions`, `ledger_entries`) posts immutable, balanced double-entry entries (`SUM(debit) == SUM(credit)`, derived balances, zero daily budget locks); `usage_records` tracks shift-level AI tokens separately across `api_usage` vs. `subscription` `billing_mode`. |
| **Dual-Plane Observability & Security Audit** | `foundation/telemetry.py` · `company/audit.py` | High-frequency execution telemetry runs via standard OpenTelemetry (`OTLP` + `gen_ai.*` SemConv + local JSONL fallback, opt-in content capture OFF, mandatory `scrub_secrets`) with zero Core DB writes. Governance mutations (in-transaction) and all boundary denials persist in append-only `audit_log`, linked to operational traces via W3C `trace_id`. |
| **Multi-Instance Isolation & Parity** | `deploy/` OCI Packaging & Externalized Bindings | Co-located or clustered instances (`1 Instance = 1 Company`) MUST maintain disjoint `SOURDOUGH_DATA_DIR` volumes, `SecretStore` scopes, ingress bindings, repository targets, and `instance_id`-scoped sandbox workspaces so lifecycle operations on one instance cannot affect sibling instances. |

---

## 4. Phased Delivery & Qualification Order

Specifications define target contracts, not observed execution proof. Qualification progresses through four sequential phases defined in [SPEC.md §10](SPEC.md#10-falsifiable-qualification-matrix--phased-delivery):

1. **Phase 1 — Core 6-Port Runtime & OCI Packaging:** Offline deterministic contract suite (`$0` CI via `tests/fakes/`) proving all six ports, `RuntimeConfig` CAS/RFC 7396 enforcement, Control Plane Proxy + Code Mode, fail-closed `SandboxRuntime`, `Startup Reconciliation`, and concurrent multi-instance isolation.
2. **Phase 2 — Live Isolated Canaries & Shared `/company`:** Live co-located deployment via `deploy/docker-compose.yml` against real `OpenShell` / `Docker` sandboxes proving host DB denial, cross-instance and peer `/agent` denial, unauthorized L7 egress denial, cgroup enforcement, remote GitHub sync, and multi-agent `/company` PR collaboration.
3. **Phase 3 — Optional Board Client UI:** Schema-driven configuration (`config.get` / `config.patch`) and remote read-only `/agent` & `/company` inspection consuming versioned Control Plane APIs.
4. **Phase 4 — Cluster & Cloud IaC Packs:** Kubernetes (`deploy/cloud/k8s/`) and Edge/Durable-Actor (`deploy/cloud/edge/`) deployment packs preserving identical 6-port runtime behavior with zero business-logic edits.
