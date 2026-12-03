# Sourdough System Architecture Specification (`SPEC.md`)

Document Class: **Normative Architecture Specification** · Conventions: RFC 2119 (`MUST`, `MUST NOT`, `SHALL`, `SHOULD`, `MAY`) · [Product Intent](intent.md) · [Documentation Index](README.md) · [Architecture Overview](architecture.md) · [Core OS Zero-Base Design](engineering/core-os-design.md) · [Implementation Architecture](engineering/implementation-architecture.md) · [Glossary](glossary.md)

---

## 1. Scope, Objectives & Normative Conventions

### 1.1 System Objective
Sourdough is an autonomous operating system for an AI-staffed organization. The system MUST maintain durable institutional identity, authority boundaries, financial accounting, shared asset custody, and verifiable external obligations independently of any interactive client, model session, host process, or ephemeral compute container.

### 1.2 Terminology Stratification
To prevent conceptual leakage between business semantics and infrastructure mechanisms, all specifications, code interfaces, and wire schemas MUST observe a two-tier vocabulary boundary:

- **Domain Layer Vocabulary (Organizational Semantics):** `Company`, `Board`, `Employee (Agent)`, `ExecutionProfile`, `Policy`, `PolicyBinding`, `Permissions Boundary`, `Agent Repo (/agent)`, `Company Repo (/company)`, `Shift`, `Inbox`, `Channel`, `Message`, `WorkItem`, `Connector`, `Ledger`, `Charter`.
- **Systems & Infrastructure Vocabulary (Execution Mechanisms):** `Three-Plane Architecture` (`Control Plane`, `Execution Plane`, `Repository Plane`), `Single-Writer Control Plane`, `Operational Pause (Kill Switch)`, `Isolated Sandbox (Default-Deny Egress)`, `Proxy-Based Credential Injection`, `Git Proxy (Git Smart HTTP)`, `Harness-Managed Git Sync`, `Immutable OCI Image`, `Externalized Configuration`, `Zero Ambient Host State`, `Multi-Instance Isolation`, `Environment Parity`, `SandboxRuntime`, `RepoStore`, `StateStore`, `SecretStore`, `EventTransport`, `Control Plane Proxy`, `ActionGateway`, `ConnectorAdapter`, `ConnectorService`, `Event Router`, `Scheduler`, `On-Demand Tool Discovery`, `Programmatic Tool Calling (Code Mode)`, `Streamable HTTP MCP`, `Short-Lived Scoped Token`, `Monotonic Fencing Token`, `Work Lease`, `Transactional Outbox` (`Prepare -> Dispatch -> Finalize / Reconcile`), `OpenTelemetry (OTLP / gen_ai.*)`, `Append-Only Security Audit (audit_log)`, `Compare-And-Swap (CAS)`, `RFC 7396 Merge Patch`, `L7 Egress Policy`, `Startup Reconciliation`, `Fail-Closed`.

---

## 2. Architectural Decision Records (ADRs)

Every structural boundary in this specification derives from explicit operational requirements, failure forces, and accepted trade-offs.

### ADR-01: Unified Single-Writer ACID Control Plane (Three-Plane Architecture) vs. Split-Worker Microservices
- **Objective:** Guarantee linearizable authority enforcement, exact financial accounting, duplicate-free external effect admission, synchronous `ShiftToken` revocation, and **strict deployment-topology parity** between single-host workstations and cloud clusters.
- **Forces & Rejected Alternatives:** Decomposing identity, authorization, pause holds, ledger postings, inbox leasing, and shift orchestration into separate network services introduces distributed consensus overhead, extra internal server-to-worker auth/heartbeat/pause-propagation protocols, and split-brain races when an orchestrator and control plane restart independently. Splitting orchestration only in cloud deployments while embedding it locally breaks environment parity (`ADR-02`). Conversely, running untrusted agent code in the Control Plane process exposes `StateStore` and `SecretStore` to memory and filesystem compromise.
- **Decision:** Adopt one invariant **3-Plane Topology** across every deployment target (single host, dedicated server, Kubernetes, and cloud durable actors):
  1. **Plane 1 (`Control Plane`, `sourdough-server`):** Single-Writer Control Plane owning both authoritative Company OS state transitions and lightweight async shift orchestration (`CompanyDispatcher` + `AgentRunner`, kept behind DB-free internal module boundaries strictly for modularity and testability, never split into a separate deployment plane).
  2. **Plane 2 (`Execution Plane`, `SandboxRuntime` / `sourdough-agent`):** Separate-namespace, kernel-isolated compute plane executing all untrusted workloads and heavy CPU/RAM/disk work.
  3. **Plane 3 (`Repository Plane`, `RepoStore`):** Authoritative remote Git hosting for `/agent` (per-employee personal state) and `/company` (shared company workspace).
- **Consequences & Trade-Offs:**
  - *Gained:* 100% identical deployment topology locally and in the cloud; single crash domain for `Inbox` leases, in-memory `ShiftTokenRegistry`, synchronous `Pause` revocation, and remote `SandboxRuntime` handles; 1:1 structural parity with single-threaded cloud durable actors (which hold SQLite state, timers, active tokens, and issue remote sandbox RPCs directly).
  - *Accepted Trade-Off:* Write and orchestration I/O throughput for a single company is bounded by one Control Plane actor (ample for dozens to hundreds of concurrent remote sandboxes since all heavy compute runs in Plane 2); multi-company scaling scales linearly via independent instances.

### ADR-02: Immutable OCI Packaging & Externalized Binding vs. Application Environment Modes
- **Objective:** Enable reproducible deployment across single-host workstations, dedicated servers, and cloud clusters—including concurrent co-location of independent instances on one host—with strict **environment parity**.
- **Forces & Rejected Alternatives:** Embedding deployment environment enums or hardcoded user-home paths (`~/Library/Application Support/...`, global Unix sockets, global Keychain service names) couples application code to host topology, creates configuration drift between local and clustered execution, and risks cross-instance state or credential contamination.
- **Decision:** Package Sourdough as immutable OCI images (`deploy/control-plane.Dockerfile`, `deploy/agent-sandbox.Dockerfile`) and declarative deployment manifests (`deploy/docker-compose.yml` and cluster IaC). Externalize all instance state behind explicit deploy-time bindings (`SOURDOUGH_DATA_DIR`, mounted `config.json`, `SecretStore` binding, ingress route/port, repository targets, and `instance_id` / sandbox workspace). Enforce **zero ambient host state**.
- **Consequences & Trade-Offs:**
  - *Gained:* Identical runtime artifacts and isolation guarantees across single-host co-location and cloud orchestration; tearing down or rolling one instance cannot affect sibling instances.
  - *Accepted Trade-Off:* Operators MUST supply explicit volume, secret, and configuration bindings at deployment time (supplied by default manifests in `deploy/`).

### ADR-03: Kernel-Enforced Separate-Plane `SandboxRuntime` vs. Host-Userspace Confinement
- **Objective:** Contain untrusted agent shell, script, and CLI execution against unauthorized filesystem access, cross-tenant reads, resource exhaustion, and unauthorized network exfiltration.
- **Forces & Rejected Alternatives:** Enforcing path ACLs, byte/inode quotas, or network restrictions in Python userspace on the Control Plane host creates TOCTOU races, incomplete syscall coverage, brittle per-CLI wrapper proliferation, and high maintenance defect density. Running an unisolated host runtime as a local fallback creates environment drift where defects remain hidden until cluster deployment.
- **Decision:** Establish `SandboxRuntime` (**Port 1**) as an isolated-only, fail-closed execution boundary across a separate server/network namespace. Standardize on **`OpenShellSandboxRuntime`** (gRPC/Protobuf `SandboxClient`, Landlock LSM, Seccomp BPF, L7 egress policy, workspace scoping) as the default backend and **`DockerSandboxRuntime`** (hardened OCI container) as the portable fallback. Mandate an explicit-`argv`, `no-stdin` `ExecRequest` contract so local OCI containers and remote cloud sandboxes satisfy identical execution semantics. Exclude unisolated host execution backends from production code; restrict test doubles exclusively to `tests/fakes/`.
- **Consequences & Trade-Offs:**
  - *Gained:* Kernel-level filesystem, PID, memory, and egress enforcement; elimination of custom userspace watchdogs and per-CLI OS confinement wrappers; seamless portability to Kubernetes and managed cloud sandbox providers.
  - *Accepted Trade-Off:* Live execution requires an active container/sandbox runtime daemon (`OpenShell` or `Docker`) and fails closed when unavailable.

### ADR-04: Remote-First Git `RepoStore` & Git Proxy vs. Direct Sandbox Git / Shared Host FS
- **Objective:** Provide durable version history, auditable authorship attribution, multi-agent collaboration, and compute-location independence for `/agent` and `/company` without shared host mounts, without exposing upstream Git credentials to Plane 2, and without opening direct external Git-host egress from sandboxes.
- **Forces & Rejected Alternatives:** Mounting Control Plane host directories into sandboxes breaks separate-server and cloud portability. Giving Plane 2 direct HTTPS access to `github.com` with short-lived tokens or PATs widens the L7 egress perimeter (enabling data exfiltration to attacker-owned public repositories/gists), exposes raw PATs in deployments without GitHub Apps, and prevents 0ms revocation of in-flight pushes on `Pause`. Simultaneously permitting Control Plane mutations and sandbox filesystem mutations causes split-brain write conflicts; maintaining a duplicate Plane 1 SQLite FTS5 mirror (`MemoryIndex`) adds unnecessary complexity when frontier coding-agent CLIs search `/agent` files natively with `rg`/`grep`; aborting headless pushes on merge conflicts permanently stalls unattended agents.
- **Decision:** Designate remote Git hosting behind `RepoStore` (**Port 2**, standard default: **`GitHubRepoStore`** via `githubkit`) as the **Single Source of Truth** for `/agent` and `/company`, with zero host-path fields in `RepoMountSpec`. Route **100% of Plane 2 Git traffic** through Plane 1's Control Plane Proxy (`/v1/git/{agent|company}.git/*`, **Git Proxy**) authenticated solely by the active `Bearer ShiftToken`—keeping upstream Git credentials strictly inside Plane 1 `SecretStore`, enforcing branch/ref policy (`agent/{agent_id}/*` on `/company`, zero `--force` pushes, zero `main` pushes) on `git-receive-pack`, and shrinking Plane 2's L7 egress allowlist to **one single endpoint (`advertised_url`)**. Enforce a **Single-Writer** rule during each shift (`Harness-Managed Git Sync` for `/agent`, native `git` CLI + Gateway `company.publish` for `/company`; Control Plane retains authoritative ownership over projected `AGENTS.md` and `skills/**`). Retire the legacy Plane 1 SQLite FTS5 `MemoryIndex` so `/agent` stays cleanly file-native. Bootstrap empty repositories automatically and resolve headless non-fast-forward `/agent` conflicts non-destructively via `conflict/{agent_id}/{shift_id}` without `--force`.
- **Consequences & Trade-Offs:**
  - *Gained:* Zero raw or short-lived upstream Git credentials inside Plane 2 (safe for both GitHub Apps and PATs); Plane 2 becomes a pure isolated sandbox with default-deny egress (`allow: advertised_url` only); synchronous `Pause`/`fencing_token` revocation blocks `git push` immediately (`HTTP 401`); swapping `GitHub` / `GitLab` / cloud Git / `LocalGit` requires zero changes to Plane 2 containers or firewall rules.
  - *Accepted Trade-Off:* Git pack streaming traverses Plane 1's ASGI proxy (negligible overhead for code and Markdown repositories; large binary assets belong in dedicated external object storage, not `/agent`).

### ADR-05: Dual-Listener Control Plane Proxy (Code Mode, Stateless Streamable HTTP MCP, LLM Proxy & Git Proxy)
- **Objective:** Scale safely from dozens to hundreds of company and connector capabilities without O(N) prompt-token overhead, multi-turn serialization latency, intermediate payload contamination, credential exposure in Plane 2, or sandbox reachability into admin/webhook endpoints.
- **Forces & Rejected Alternatives:** Serializing full JSON schemas for every authorized action into every model turn inflates context cost linearly with capability count and degrades tool selection precision. Returning large intermediate API/query payloads directly into model context consumes context budgets and forces unnecessary inference round-trips. Exposing separate host Unix sockets, stateful SSE MCP sessions, loopback LLM relays, and direct external Git egress multiplies network surfaces and breaks single-perimeter containment and stateless edge parity. Sharing one listener port between sandbox callbacks and admin/webhook routes exposes external ingress to compromised sandboxes.
- **Decision:** Consolidate **100% of Execution-Plane-to-Control-Plane traffic** onto one dedicated sandbox-facing ASGI listener (`sandbox_proxy`, `:8000` on `sourdough_sandbox_internal`, **Port 3**) per deployed instance—physically separated at the TCP layer from external/operator ingress (`admin_ingress`, `:8080` on `sourdough_egress`). Serve four cohesive route groups on `:8000`: (1) **Code Mode API** (`/v1/gateway/{capabilities,describe,sdk/python,call}`) for on-demand tool discovery and programmatic execution inside `SandboxRuntime`, (2) **Stateless Streamable HTTP MCP** (`POST /mcp`, defaulting to 3-tool `codemode` exposure with opt-in `direct` exposure and zero sticky session state), (3) **Per-Provider Transparent LLM Proxy** (`/v1/llm/{provider}/*` with centralized Plane 1 API-key / serialized OAuth refresh injection), and (4) **Git Proxy** (`/v1/git/{agent|company}.git/*`, Git Smart HTTP). Authenticate every `:8000` route with one in-memory, constant-time verified **256-bit Short-Lived Scoped Token** (`ShiftTokenRegistry`, stored as SHA-256 digests). Separate listener binding (`bind_host`, `bind_port`) from sandbox callback addressing (`advertised_url`), enforcing `https://` fail-closed for non-local hosts.
- **Consequences & Trade-Offs:**
  - *Gained:* Constant O(1) baseline tool context footprint (~1,000 tokens); strictly **one** L7 egress allowlist rule for Plane 2 (`advertised_url`, `:8000`); TCP-level isolation blocking Plane 2 from `:8080` admin/webhook routes; unified 0ms token revocation across RPC, MCP, LLM, and Git on Pause/timeout/retirement/restart; zero vendor or Git secrets inside Plane 2.
  - *Accepted Trade-Off:* Adds core runtime dependencies (`mcp`, `starlette`, `uvicorn`, `pydantic`, `httpx`), governed strictly by hash-locked CI supply-chain verification (`requirements-dev.lock`).

### ADR-06: Pluggable `SecretStore` & Schema-Validated `RuntimeConfig` (CAS + RFC 7396)
- **Objective:** Eliminate hardcoded runtime parameters and ambient secret leakage while enabling safe concurrent programmatic and UI configuration updates.
- **Forces & Rejected Alternatives:** Hardcoding timeouts, resource limits, runtime backends, or repository endpoints prevents operational tuning without code changes. Naive read-modify-write config updates suffer lost-update races, accidental array allowlist erasure under JSON merge patches, and wizard write-back of masked secret placeholders. A single global OS Keychain service name leaks secrets across co-located instances.
- **Decision:** Formalize `SecretStore` (**Port 5**) supporting container secret mounts (`/run/secrets/*`), prefixed environment variables, explicitly scoped macOS Keychain services, and cloud KMS backends—returning one-shot `MaskedSecret` strictly inside Plane 1. Manage all non-secret runtime settings in `<SOURDOUGH_DATA_DIR>/config.json` (`RuntimeConfig`, Pydantic v2 `extra="forbid"`) with `base_hash` SHA-256 CAS, RFC 7396 Merge Patch with explicit `replace_paths` array-shrink protection, strict `SecretRef` validation, fail-closed rejection of the `__SOURDOUGH_REDACTED__` sentinel literal, last-known-good atomic persistence, and JSON Schema export (`model_json_schema()`).
- **Consequences & Trade-Offs:**
  - *Gained:* Auditable, race-free configuration updates; zero raw secret persistence in SQLite, `config.json`, Git, logs, or sandboxes; automatic schema contract for CLI and future UI clients.
  - *Accepted Trade-Off:* Callers mutating configuration arrays MUST pass both `base_hash` and `replace_paths`.

### ADR-07: Headless Control Plane API First, Presentation Tier Deferred
- **Objective:** Guarantee autonomous unattended operation and validate Execution Plane security and continuity before investing in interactive UI surfaces.
- **Forces & Rejected Alternatives:** Coupling UI development to shifting runtime contracts creates rework and risks hiding missing server invariants behind client-side state.
- **Decision:** Treat the Board Client SPA as an optional, strictly decoupled presentation tier consuming versioned Control Plane APIs (`config.get`, `config.patch`, projections, commands). Lock all API and JSON Schema contracts in Phase 1 while deferring Client UI implementation until Phase 3 after live isolated canaries pass.
- **Consequences & Trade-Offs:**
  - *Gained:* Uninterrupted focus on core agent execution reliability, security, and multi-instance isolation; zero UI coupling in autonomous loops.

### ADR-08..ADR-16: Zero-Base Core Company OS Architecture
Full normative rationale, trade-offs, and relational schemas reside in [Core Company OS Zero-Base Design (`core-os-design.md`)](engineering/core-os-design.md):
- **`ADR-08` (Single-Company-Per-Instance & Declarative Company Configuration):** `1 Instance = 1 Company` (multi-tenant `company_id` and legacy `principals` retired; Board sits in company configuration; `Operational Pause (Kill Switch)` separated strictly outside authorization).
- **`ADR-09` (Strict Single-Owner Git vs. ACID DB Partition):** Zero bidirectional SQL-to-Git mirroring. `/agent` (`AGENTS.md`, `skills/`, `MEMORY.md`) and `/company` (`CHARTER.md`, code, research, reports, PRs) own all human/agent-authored portable content in Git (retiring the legacy `artifact` table); `StateStore` owns strictly ACID locks, authorization, event-driven scheduling, execution receipts, collaboration, connector outbox, security audit, and financial/usage accounting.
- **`ADR-10` (Dynamic Policy Engine with 3-Tuple `policy_bindings` & `Permissions Boundary`):** Normalized 3-table policy store (`policies`, `policy_statements`, `policy_bindings` with `binding_kind IN ('grant', 'boundary')`) with zero hardcoded role enums, ABAC `condition_json`, explicit-deny precedence, `Permissions Boundary` delegation ceilings, and partial evaluation for tool discovery.
- **`ADR-11` (Pluggable Port 6 `EventTransport` Below `Event Router` & `Scheduler`):** Generic MQ transport (`SqlEventTransport` local default | `NatsJetStreamTransport` for high-burst/cluster deployments | `CloudflareQueueTransport`) strictly decoupled below `Event Router` & `Scheduler` (`TimerScheduler` via `croniter`, `EventRouter`, `InboxCoordinator`, and `shifts` with immutable `ExecutionProfile` snapshots).
- **`ADR-12` (Domain-Neutral Company Collaboration — Minimal Threaded Messenger + Dependency-Aware Work Board):** 5 industry-neutral tables (`channels` with `public|private|dm`, `channel_members` with `member_id` and unread watermark, single-level threaded `messages`, CAS-claimed `work_items` with universal `in_review` and unidirectional thread link, and acyclic `work_dependencies` emitting `work.unblocked`). Dedicated `approvals` workflow tables, shadow `channel_members.role`, and external chat/tracker fields are intentionally excluded from Core.
- **`ADR-13` (Stateless `ConnectorAdapter` Layer, Strict DIP `foundation/contracts/` ↔ `external/`, `ConnectorService` & Retirement of `DomainPlugin`):** Retires the legacy `DomainPlugin` framework completely. Core owns the stateless `ConnectorAdapter` interface (outbound, inbound webhooks, optional Read-Through views, optional neutral `FinancialSettlementPayload`) in `foundation/contracts/connector.py`; implementations live strictly outside `company/` in `src/sourdough/external/` (or `entry_points("sourdough.connectors")`) with zero imports between `company/` and `external/`. Mediated by `ConnectorService` (`connectors`, `connector_outbox` with `Prepare -> Dispatch -> Finalize / Reconcile`, OAuth 2.1 / `SecretStore` egress injection, untrusted hint isolation, and verified `POST /v1/webhooks/{name}`).
- **`ADR-14` (Dual-Plane Observability & Security Audit — OpenTelemetry + Append-Only `audit_log`):** Uses standard OpenTelemetry API/SDK directly (`OTLP` traces/metrics + `gen_ai.*` Semantic Conventions + W3C `traceparent` + `structlog` JSON / `AgentStateDir` JSONL local fallback + opt-in content capture + mandatory `scrub_secrets`, with zero bespoke observability port wrapper and zero Core DB telemetry writes) paired with one strictly append-only Core `audit_log` table capturing governance mutations atomically and boundary denials synchronously, correlated to operational traces via W3C `trace_id`.
- **`ADR-15` (Corporate Double-Entry Ledger, Shift `usage_records`, `billing_mode` Separation & Role-Free Founding Separation of Duties):** 4 domain-neutral tables (`ledger_accounts` with per-account `minor_exponent`, USD default `6`, and derived balances; `ledger_transactions` supporting direct `posted` and optional `pending -> posted | voided` + `reversal_of_tx_id`; immutable `ledger_entries` with `SUM(debit) == SUM(credit)`; and shift-settled `usage_records` replacing `shifts.token_usage_json`). Separates `api_usage` variable auto-postings from `subscription` pure token tracking + fixed periodic invoices, removes mandatory daily budget locks (`daily_budget_minor`), keeps external live marks strictly in Read-Through connector views, and supports role-free CEO + Finance/Accounting Separation of Duties via bootstrap `/agent` repos and `policy_bindings`.
- **`ADR-16` (Dual-Listener Control Plane Proxy, Stateless Streamable HTTP MCP, CLI-First Headless Adapters & Provisioning Parity):** Isolates sandbox-facing proxy (`:8000`, `sourdough_sandbox_internal`) from operator/webhook ingress (`:8080`, `sourdough_egress`) inside the same `sourdough-server` process; mandates stateless `POST /mcp` (zero sticky sessions), Plane 1 single-writer OAuth refresh lock & provider header normalization, Phase 1 focus on thin headless CLI adapters (`codex_cli`, `claude_cli`, `gemini_cli`, omitting duplicate custom HTTP tool-loop adapters), standardized `agent/consolidation.py` (`memory.consolidation_due`), and 1:1 local Compose / Kubernetes / Cloudflare deployment parity.

---

## 3. Three-Plane Architecture

```mermaid
flowchart TB
  subgraph STACK["Deployable Runtime Instance (1 Instance = 1 Company · Immutable OCI Packaging)"]
    subgraph P1["Plane 1: Control Plane (sourdough-server — Single-Writer Control Plane)"]
      CORE["Core Company OS (Zero-Base Modular Core — core-os-design.md)\nAgents · Dynamic Policy Engine · Operational Pause (Kill Switch) · ActionGateway\nEvent Router & Scheduler (Timers · Subscriptions · Inbox · Shifts) · Collaboration · ConnectorService · Ledger"]
      ORCH["Shift Orchestration Module (CompanyDispatcher + AgentRunner)\nInternal DB-Free Boundary · Lease, Token & Sandbox Lifecycle"]
      STATE["Port 4: StateStore (Protocol)\nSQLAlchemy 2.0 Core + Alembic (SQLite WAL | PostgreSQL) | Swappable Durable Actor SQLite"]
      SECRETS["Port 5: SecretStore\nFileSecretStore (/run/secrets/*) | EnvSecretStore | Scoped Keychain | Cloud KMS"]
      EVENTS["Port 6: EventTransport (Pure MQ — Zero Company OS Logic)\nSqlEventTransport (Default) | NatsJetStreamTransport (--profile nats / EKS) | CloudflareQueueTransport"]
      CFG["RuntimeConfig (/data/config.json)\nCompany Guardrails · ExecutionProfile Presets · Port Bindings · base_hash CAS · RFC 7396"]
      ASTATE["AgentStateDir (/data/state/agents/<agent_id>/)\nCanonical JSONL Sessions · Offloaded Logs · Consolidation Cursor (Never Mounted in Plane 2)"]
      INGRESS["Port 3: Dual-Listener Control Plane Proxy (Single Process)\n[Internal :8000 sandbox_proxy — ONLY Egress Allowed for Plane 2 (ShiftToken)]\n• /v1/gateway/{capabilities,describe,sdk/python,call}  [Code Mode RPC]\n• POST /mcp                                            [Stateless Streamable HTTP MCP]\n• /v1/llm/{provider}/*                                 [Transparent LLM Proxy + OAuth Lock]\n• /v1/git/{agent|company}.git/*                        [Git Smart HTTP + pkt-line Policy]\n[External :8080 admin_ingress — Unreachable from Plane 2]\n• /v1/admin/* · /v1/connectors/{name}/views/{view_id} · /v1/webhooks/{name} · /healthz"]
      CORE --- ORCH
      CORE --- STATE
      CORE --- SECRETS
      CORE --- EVENTS
      CORE --- CFG
      CORE --- ASTATE
      CORE --- INGRESS
    end

    subgraph P2["Plane 2: Execution Plane — Isolated Sandbox (Default-Deny Egress) (Port 1: SandboxRuntime)"]
      RT["OpenShellSandboxRuntime (Default: gRPC/Protobuf, Scoped Workspace)\nDockerSandboxRuntime (OCI Fallback via Restricted Socket Proxy) | Cloud Sandbox Backends"]
      subgraph BOX["Isolated OCI Sandbox (sourdough-agent — Uniform Compute · Injected /agent State · Zero Direct Internet)"]
        AG["/agent (Personal Git — Harness Sync via /v1/git/agent.git)\nAGENTS.md (Role/KPI) · skills/ · MEMORY.md"]
        CO["/company (Shared Company Git — Native git CLI via /v1/git/company.git)\nCHARTER.md · Code · Research · Reports · PRs"]
        SDK["/sdk (sourdough_client.py + capabilities.pyi)"]
        AGENT["Employee Workload (CLI-First Coding Agents | Optional Lightweight API Adapter)"]
        AGENT --- AG
        AGENT --- CO
        AGENT --- SDK
      end
      RT --- BOX
    end
  end

  subgraph P3["Plane 3: Repository Plane (Port 2: Remote-First RepoStore)"]
    REPO["GitHubRepoStore (Standard Default via githubkit)\nSwappable: GenericGit | Cloud Artifact Git | Opt-In LocalGit"]
  end

  EXT["External Services (Email · SaaS · Remote MCP · Standalone Execution Engines via ConnectorAdapter)"]

  ORCH -->|"Control RPC (gRPC / OCI API / Cloud HTTP)"| RT
  AGENT -->|"HTTP/HTTPS + Bearer ShiftToken to advertised_url ONLY\n(Code Mode · MCP · LLM · Git Smart HTTP — Single L7 Egress Rule)"| INGRESS
  P1 <-->|"Git Smart HTTP Upstream (SecretStore-Injected Auth)\n+ Remote Read/Diff & Gateway-Gated PR Publish"| REPO
  CORE -->|"ConnectorService -> ConnectorAdapter (MaskedSecret / OAuth 2.1)"| EXT
  EXT -.->|"Signed Webhooks (/v1/webhooks/*) or Adjacent NATS Publish"| EVENTS
```

---

## 4. Packaging, Storage Layout & Multi-Instance Isolation

### 4.1 Immutable Deployment Artifacts (`deploy/`)
- `deploy/control-plane.Dockerfile` builds the immutable `sourdough-server` OCI image (Plane 1: Core Company OS, Shift Orchestration, Alembic schema migrations, and Control Plane Proxy).
- `deploy/agent-sandbox.Dockerfile` builds the immutable `sourdough-agent` OCI image (Plane 2 portable workload container pre-packaging supported coding agent CLIs, `git`, `python3`, and `/sdk`, shared across `OpenShell`, `Docker`, Kubernetes, and managed cloud container runtimes).
- `deploy/docker-compose.yml` and `deploy/.env.example` provide **one-command local infrastructure provisioning** (`docker compose -f deploy/docker-compose.yml up -d`) wiring:
  1. **Two strictly separated networks:** `sourdough_egress` (outbound internet + `:8080` `admin_ingress` — Plane 1 only) and `sourdough_sandbox_internal` (`internal: true` — zero direct internet; Plane 2 sandboxes attach exclusively here with Plane 1 `:8000` `sandbox_proxy` as their sole reachable endpoint).
  2. **Plane 1 (`sourdough-server`):** Mounted `SOURDOUGH_DATA_DIR=/data` volume, `/run/secrets/*` mounts, automatic schema migration on startup, dual-listener ASGI (`:8000` sandbox proxy / `:8080` admin & webhook ingress), and `/healthz` readiness healthcheck.
  3. **Sandbox Backend:** Default `OpenShell` gateway (Docker driver) OR hardened `Docker` fallback via a **restricted Docker socket proxy sidecar** (`CONTAINERS`/`NETWORKS`/`IMAGES` only; `PRIVILEGED=0`, `VOLUMES=0`, `HOST=0` — raw `/var/run/docker.sock` MUST NOT be mounted directly into `sourdough-server`).
  4. **Opt-In Compose Profiles:** `--profile postgres` (local PostgreSQL matching cloud deployments), `--profile nats` (local `NATS JetStream` broker for Port 6 `EventTransport`), `--profile otel` (optional local OTLP collector/UI), and `--profile trading` (example standalone external execution service connected strictly via `external/` `ConnectorAdapter`, zero coupling to Core OS).

### 4.2 Mounted Data Volume Layout (`SOURDOUGH_DATA_DIR`, default `/data`)
Control Plane processes MUST store all persistent local state strictly inside `SOURDOUGH_DATA_DIR` (`0o700`) and MUST NOT read or write ambient host directories (`~/Library/Application Support/Sourdough`, `~/.sourdough`, `/tmp/sourdough.sock`):

```text
/data/                           # Dedicated persistent volume per deployed instance (0o700)
├── config.json                  # Authoritative non-secret RuntimeConfig & company guardrails (0o600)
├── company.sqlite               # Control Plane StateStore (SQLite deployment)
├── state/
│   └── agents/<agent_id>/       # AgentStateDir: JSONL sessions, offloaded logs, consolidation cursor, locks
└── run/
    ├── writer.lock              # Exclusive single-writer flock
    ├── control.sock             # Optional local admin UDS (strictly within mounted volume)
    └── runtime.json             # Active bound endpoints, instance_id, and diagnostic metadata
```

### 4.3 Multi-Instance Isolation Invariants
For any two co-located or clustered instances `A` and `B`:
1. `SOURDOUGH_DATA_DIR` volumes MUST be disjoint; destroying `B` MUST NOT mutate `A`'s database, locks, or `AgentStateDir`.
2. `SecretStore` scopes MUST be disjoint (`/run/secrets/*` mount, KMS prefix, or explicit `keychain_service`); a `SecretRef` in `B` MUST NOT resolve credentials belonging to `A`.
3. Execution Plane sandboxes MUST be scoped by `instance_id` and configured workspace; `reconcile_instance(B)` MUST NOT observe, interrupt, or delete sandboxes belonging to `A`.
4. Ingress bindings MUST avoid port collisions (container internal port `:8000` mapped to distinct host ports or distinct Ingress hostnames).
5. `RepoStore` targets (`repos.company`, `repos.agent`) MUST be explicitly bound per instance in `config.json`.
6. Each instance MAY pin an independent immutable OCI image digest (`@sha256:...`), isolating release rollouts across instances.

---

<a id="5-core-company-os-primitives--authoritative-schema"></a>

## 5. Core Company OS Bounded Contexts & Authoritative Schema

Sourdough's industry-neutral **Zero-Base Core Company OS** enforces a strict single-company-per-instance model (`ADR-08`), single-owner Git vs. ACID DB partition (`ADR-09`), and uniform external integration via stateless `ConnectorAdapter`s (`ADR-13`, retiring the legacy `DomainPlugin` framework). Full relational contracts, ADRs, and review status reside in [Core Company OS Zero-Base Design (`core-os-design.md`)](engineering/core-os-design.md):

| # | Bounded Context | Authoritative Tables / Store | Status & Core Invariants |
|---|---|---|---|
| 1 | **Company Config & Git Space** | `config.json` · `/company` Git · `/agent` Git | **LOCKED (Part 1):** `1 Instance = 1 Company`. Company guardrails and reusable `ExecutionProfile` presets (no fixed role enums) live in `config.json`; `CHARTER.md`, code, research, and reports live in `/company`; employee persona/KPI/skills/memory live in `/agent` (legacy `artifact` table retired). |
| 2 | **Employees (`agents`)** | `agents` | **LOCKED (Part 1):** Tracks exclusively AI employees (`agent_repo_ref`, `execution_profile_ref`, monotonic `fencing_token`, `status`). Board/owner identities reside in company config (`board:<id>`). `Operational Pause (Kill Switch)` lives outside IAM. |
| 3 | **Dynamic Policy Authorization** | `policies`, `policy_statements`, `policy_bindings` | **LOCKED (Part 1):** Canonical 3-tuple `(subject_id, policy_id, resource_scope)` with `binding_kind` (`grant` \| `boundary`), ABAC `condition_json`, 5-step evaluation (`Company Guardrail Deny` -> `Explicit Deny` -> `Permissions Boundary` intersection -> `Single-Binding Grant Allow` -> `Default-Deny`), non-escalating delegation, and partial evaluation for tool discovery. |
| 4 | **Event Router & Scheduler** | `event_subscriptions`, `timers`, `inbox`, `shifts` *(above Port 6 `EventTransport`)* | **LOCKED (Part 1):** Unified event-first wake path via dot-delimited `topic` patterns (`*`/`>` wildcards); self-registered & policy-assigned dynamic subscriptions; `croniter` timers with Pause coalescing; idempotent `inbox` sink (`UNIQUE(agent_id, event_id)`) + single-active-shift lock (`WHERE state = 'running'`) + batching; immutable `ExecutionProfile` snapshots on `shifts`; MQ durable consumers own stream offsets. |
| 5 | **Company Collaboration** | `channels`, `channel_members`, `messages`, `work_items`, `work_dependencies` | **LOCKED (Part 2):** 100% domain-neutral threaded messenger (`public\|private\|dm`, `member_id` + unread watermark, single-level `thread_root_id`, `@mention` wakes, anti-chatter-loop `loop_depth < 6`, generic `links_json`) + dependency-aware work board (`version` CAS claim, acyclic `work_dependencies` emitting `work.unblocked`, universal `in_review` peer verification, unidirectional thread link). Dedicated `approvals` tables, shadow `channel_members.role`, and external chat/tracker fields intentionally omitted. |
| 6 | **External Connectors** | `connectors`, `connector_outbox` *(+ `foundation/contracts/connector.py` ↔ `external/`)* | **LOCKED (Part 3A, `ADR-13`):** Legacy `DomainPlugin` retired. Strict DIP (`company/` ⊥ `external/`): stateless `ConnectorAdapter` implementations live exclusively in `external/` (or `entry_points("sourdough.connectors")`), mediated by `ConnectorService` (OAuth 2.1 / `SecretStore` egress injection, SSRF protection, untrusted hint isolation, `Prepare -> Dispatch -> Finalize / Reconcile` outbox, signed `POST /v1/webhooks/{name}`, and optional Read-Through views `GET /v1/connectors/{name}/views/{view_id}`). |
| 7 | **Observability & Audit** | OpenTelemetry (`OTLP` + `gen_ai.*` + local JSONL) & `audit_log` | **LOCKED (Part 3B, `ADR-14`):** Dual-Plane architecture. Operational telemetry uses standard OpenTelemetry API/SDK directly (`invoke_agent`/`chat`/`execute_tool`, W3C `traceparent`, opt-in content capture OFF by default, `scrub_secrets`, zero Core DB writes, zero-infra local JSON/JSONL fallback). Security & governance facts (governance mutations committed in-transaction + all `DENY`/`PAUSED`/`FENCED`/SSRF/bad-webhook denials) persist in strictly append-only `audit_log`, linked to operational traces via W3C `trace_id`. |
| 8 | **Ledger & AI Usage Accounting** | `ledger_accounts`, `ledger_transactions`, `ledger_entries`, `usage_records` | **LOCKED (Part 4, `ADR-15`):** Domain-neutral corporate General Ledger (`asset\|liability\|equity\|revenue\|expense`, per-account `minor_exponent` USD default `6`, derived balances, `SUM(debit) == SUM(credit)`, direct `posted` & optional `pending -> posted \| voided` + `reversal_of_tx_id`, unidirectional FKs) + shift-settled `usage_records` separating `api_usage` variable costs from `subscription` fixed invoices; zero daily budget enforcement; external settled revenue flows via `ledger.post_transaction` (Finance Agent / Board). |

---

## 6. Six Pluggable Infrastructure Ports (Normative Interfaces)

All infrastructure implementations reside symmetrically under `src/sourdough/runtime/` (plus `foundation/storage/`) behind narrow `Protocol` contracts in `src/sourdough/foundation/contracts/` and `runtime/*/protocol.py`. Core business modules in `company/` MUST NOT import sandbox, Git-host, MQ-broker, external-service, or cloud SDKs directly.

### 6.1 Port Portability Matrix

| Port | Local Base (`Docker Compose`) | AWS EKS (`Kubernetes`) | Cloudflare (`Workers + Containers`) |
|---|---|---|---|
| **Port 1: `SandboxRuntime`** | `OpenShell` (Docker driver) or `Docker` (restricted socket proxy + `internal: true` network) | `OpenShell` (Kubernetes driver) or Kubernetes Agent Sandbox CRD + `gVisor`/`Kata` + `Cilium` L7 Policy | Managed Cloud OCI Containers / Sandbox SDK (`no-stdin` exec) |
| **Port 2: `RepoStore`** | `GitHubRepoStore` (`githubkit`; opt-in `LocalGitRepoStore` for offline deployments) | `GitHubRepoStore` or `GenericGitRepoStore` (GitLab / Forgejo / Gitea) | `GitHubRepoStore` or Cloud Git-Compatible Artifact Store |
| **Port 3: `Control Plane Proxy`** | Plane 1 ASGI (`Starlette` + `mcp` + `uvicorn` + `httpx`) | Plane 1 ASGI Pod + HTTPS/mTLS Ingress + L7 Policy | Edge Worker / Durable Object implementing the identical HTTP/MCP/LLM/Git Proxy contract |
| **Port 4: `StateStore`** | `SQLAlchemy 2.0 Core + Alembic` -> `SQLite` (WAL, `BEGIN IMMEDIATE`) or `--profile postgres` | Identical `SQLAlchemy 2.0 Core + Alembic` -> `PostgreSQL` (Amazon RDS / Aurora) | Swappable `StateStore` adapter -> Durable Object SQLite (or Hyperdrive + PostgreSQL) |
| **Port 5: `SecretStore`** | `FileSecretStore` (`/run/secrets/*`) / `EnvSecretStore` / Scoped `KeychainSecretStore` | AWS Secrets Manager + External Secrets Operator / IRSA (`/run/secrets/*` mount, zero code change) | Cloud Worker Secrets / Secrets Store adapter |
| **Port 6: `EventTransport`** | `SqlEventTransport` (default, zero extra infra) or `--profile nats` (`NatsJetStreamTransport` via `nats-py`) | `NatsJetStreamTransport` (`NATS JetStream` cluster + `nats-py`) | `CloudflareQueueTransport` (`Cloudflare Queues` / Durable Object Alarms) |

### 6.2 Port 1: `SandboxRuntime` (`src/sourdough/runtime/sandbox/`)

```python
@dataclass(frozen=True)
class NetworkEndpointRule:
    name: str
    host: str
    port: int
    protocol: Literal["http", "https", "rest", "tcp"] = "rest"
    access: Literal["read-only", "read-write"] = "read-write"
    binaries: tuple[str, ...] = ()

@dataclass(frozen=True)
class SandboxResourceLimits:
    memory_mb: int = 2048
    cpu_cores: float = 2.0
    pids_limit: int = 256
    disk_mb: int = 2048
    idle_timeout_seconds: int = 600

@dataclass(frozen=True)
class SandboxPolicy:
    read_only_root: bool = True
    writable_paths: tuple[str, ...] = ("/agent", "/company", "/tmp")
    read_only_paths: tuple[str, ...] = ("/usr", "/lib", "/etc")
    allow_network: bool = False  # Default-deny egress
    allowed_endpoints: tuple[NetworkEndpointRule, ...] = ()
    limits: SandboxResourceLimits = SandboxResourceLimits()
    frozen: bool = True

@dataclass(frozen=True)
class RepoMountSpec:
    """Proxy-mediated Git synchronization descriptor (MUST NOT carry host paths or upstream secrets)."""
    mount_path: str                # "/agent" | "/company"
    repo_id: str
    proxy_url: str                 # "{advertised_url}/v1/git/{agent|company}.git" (authenticated via ShiftToken)
    branch: str = "main"
    access: Literal["ro", "rw"] = "rw"
    git_author_name: str = ""
    git_author_email: str = ""

@dataclass(frozen=True)
class ExecRequest:
    """Explicit-argv, stdin-less command contract portable across OCI and cloud sandboxes."""
    argv: tuple[str, ...]
    cwd: str
    env: Mapping[str, str] = field(default_factory=dict)
    timeout_seconds: float = 300.0

class ExecHandle(Protocol):
    exec_id: str
    def wait(
        self,
        *,
        cancel_event: threading.Event | None = None,
        timeout_seconds: float | None = None,
    ) -> ExecResult: ...
    def kill(self) -> None: ...

class SandboxRuntime(Protocol):
    runtime_name: str
    def capabilities(self) -> SandboxCapabilities: ...
    def is_available(self) -> tuple[bool, str | None]: ...
    def reconcile_instance(self, instance_id: str) -> ReconcileReport: ...
    def acquire(self, spec: SandboxSpec) -> SandboxHandle: ...
    def write_file(self, handle: SandboxHandle, sandbox_path: str, content: bytes) -> None: ...
    def start_exec(self, handle: SandboxHandle, request: ExecRequest) -> ExecHandle: ...
    def sync_back(self, handle: SandboxHandle, spec: SandboxSpec) -> SyncBackResult: ...
    def release(self, handle: SandboxHandle, *, destroy: bool = False) -> None: ...
```

**Normative Requirements:**
- `REQ-SBX-01`: Production `SandboxRuntimeRegistry` MUST register exclusively kernel-isolated backends (`openshell` default, `docker` OCI fallback, or qualified cloud backends) and MUST fail closed (`DomainRefused`) when the configured backend is unavailable.
- `REQ-SBX-02`: `ExecRequest` MUST use explicit `argv`, explicit `cwd`, and explicit `env`, and MUST NOT require `stdin` streaming. Shift prompt inputs MUST be staged via `write_file()`.
- `REQ-SBX-03`: `OpenShellSandboxRuntime` MUST connect via the official `openshell` gRPC SDK, scope sandboxes to the configured workspace (`sourdough.instance_id`, `sourdough.agent_id`, `sourdough.policy_sha` labels), map `SandboxPolicy` to typed Protobuf `SandboxPolicy` (`FilesystemPolicy`, `LandlockPolicy`, non-root `ProcessPolicy`, default-deny `NetworkPolicyRule`), and await `wait_deleted(expected_sandbox_id=...)` before replacing a policy-divergent sandbox.
- `REQ-SBX-04`: `DockerSandboxRuntime` MUST connect through a restricted Docker socket proxy (limiting operations strictly to container/network/image lifecycle with `PRIVILEGED=0` and host bind mounts disabled; never mounting raw `/var/run/docker.sock` directly into Plane 1), attach Plane 2 containers exclusively to an `internal: true` network with Plane 1 as the sole reachable gateway, and enforce `read_only=True`, `cap_drop=["ALL"]`, `security_opt=["no-new-privileges:true"]`, `pids_limit`, `mem_limit`, `nano_cpus`, bounded `/tmp` `tmpfs`, and `sourdough.instance_id` labels using `deploy/agent-sandbox.Dockerfile`.
- `REQ-SBX-05`: `ExecHandle.kill()` MUST terminate the remote sandbox process group, not merely cancel local wait loops.

### 6.3 Port 2: `RepoStore` (`src/sourdough/runtime/repos/`)

**Interface Methods:** `is_available`, `ensure_repo`, `resolve_upstream_auth`, `list_files`, `read_file`, `log`, `diff`, `rollback`, `publish_change`.

**Normative Requirements:**
- `REQ-REPO-01`: `RepoStore` contracts MUST NOT assume shared Control-Plane-to-Execution-Plane local directories and MUST NOT pass upstream Git credentials (`PAT`, GitHub App installation tokens, or SSH keys) into Plane 2.
- `REQ-REPO-02`: `GitHubRepoStore` (default backend via `githubkit`) MUST resolve credentials exclusively from Plane 1 `SecretStore`, preferring `AppInstallationAuthStrategy` for single-repository short-lived upstream tokens (`<= 15m`) while keeping PAT deployments equally isolated inside Plane 1. Default `/agent` layout MUST be `repo_per_agent` (`<org>/<prefix>-agent-{agent_id}` private repository); `branch_per_agent` MAY be selected via `config.json`.
- `REQ-REPO-03`: Plane 2 Git clients MUST point `origin` exclusively to Plane 1's Git Proxy (Git Smart HTTP) (`{advertised_url}/v1/git/{agent|company}.git`) and authenticate strictly with the active `Bearer ShiftToken` via ephemeral per-invocation env (`GIT_TERMINAL_PROMPT=0`, `GIT_CONFIG_COUNT=1`, `GIT_CONFIG_KEY_0=http.<origin>.extraheader`, `GIT_CONFIG_VALUE_0=AUTHORIZATION: Bearer <shift_token>`) or a helper reading `SOURDOUGH_SHIFT_TOKEN`. Tokens MUST NEVER persist in `.git/config` or command `argv`.
- `REQ-REPO-04`: Empty repositories (`git ls-remote --heads` empty) MUST bootstrap `main` deterministically with projected `AGENTS.md`, `skills/`, and empty `MEMORY.md` (for `/agent`) or `CHARTER.md` (for `/company`).
- `REQ-REPO-05`: On non-fast-forward `/agent` push rejection, `git_sync.py` MUST fetch and attempt `git rebase origin/<branch>`. On merge conflict, it MUST abort the rebase, MUST NOT invoke `git push --force`, MUST push the shift commit to `conflict/{agent_id}/{shift_id}`, and MUST emit `agent.sync_conflict`.
- `REQ-REPO-06`: Plane 1's Git Proxy (Git Smart HTTP) (`/v1/git/*`) MUST inspect Git pkt-line ref-update advertisements on `git-receive-pack` prior to forwarding upstream: rejecting `--force`/non-fast-forward updates on protected refs, rejecting any push to `/company` `main` (permitting solely `agent/{agent_id}/*`), enforcing `access="ro"` mounts (`git-receive-pack` denied `403`), and blocking all Git operations immediately (`HTTP 401`) upon `ShiftToken` revocation, `Pause`, or stale `fencing_token`.

<a id="64-port-3-control-plane-proxy-srcsourdoughruntimegateway_httppy-codemodepy-git_proxypy-tokenspy"></a>

### 6.4 Port 3: Dual-Listener Control Plane Proxy (`src/sourdough/runtime/proxy/`)

A single `sourdough-server` process runs two network-isolated `Starlette` + `mcp` + `uvicorn` ASGI listeners per deployed instance (`ADR-16`):

| Listener | Route | Protocol | Normative Semantics |
|---|---|---|---|
| **`:8000` `sandbox_proxy`** *(Internal Sandbox Network ONLY · `Bearer ShiftToken`)* | `GET /v1/gateway/capabilities?q=&namespace=&limit=20` | Code Mode Discovery | Returns compact action names, single-line summaries, and hints filtered strictly to the caller's authorized `CapabilityCatalog`. |
| **`:8000` `sandbox_proxy`** | `GET /v1/gateway/describe/{action}` | Code Mode Inspection | Returns full input JSON Schema plus generated Python call signature for one authorized action; returns `403` for unauthorized actions. |
| **`:8000` `sandbox_proxy`** | `GET /v1/gateway/sdk/python` | Code Mode Stubs | Generates typed Python `.pyi` stubs scoped strictly to authorized actions, cached by `capability_digest`. |
| **`:8000` `sandbox_proxy`** | `POST /v1/gateway/call` | Code Mode RPC | Executes `{"action", "args", "call_id", "idempotency_key"}` through `ActionGateway`'s admission pipeline (`Operational Pause` -> Policy Engine -> internal handler or `ConnectorService`). |
| **`:8000` `sandbox_proxy`** | `POST /mcp` | **Stateless** Streamable HTTP MCP (`mcp` SDK) | Stateless per-request `Bearer ShiftToken` verification (zero sticky sessions). `default_tool_exposure="codemode"` (default) exposes 3 fixed tools (`gateway__search_actions`, `gateway__describe_action`, `gateway__call_action`); `"direct"` exposes individual authorized actions. |
| **`:8000` `sandbox_proxy`** | `POST /v1/llm/{provider}/*` | Per-Provider Transparent LLM Proxy (`httpx`) | Transparently forwards native provider payloads & SSE streams without wire translation, normalizing provider auth headers (`Bearer` vs. `x-api-key`) and injecting API keys or Plane 1 lock-serialized OAuth tokens from `SecretStore`. Enforces `ShiftToken`, `Pause`, and `fencing_token`, recording shift usage to `usage_records` (+ automatic `expense:ai:api_usage` post when `billing_mode == "api_usage"` and priced in `llm.rate_cards`). |
| **`:8000` `sandbox_proxy`** | `GET\|POST /v1/git/{agent\|company}.git/*` | Git Proxy (Git Smart HTTP) | Verifies `ShiftToken`, `fencing_token`, `Pause`, mount `access` (`ro`/`rw`), and `pkt-line` ref/branch policy before streaming upstream to `RepoStore` with Plane 1 `SecretStore` credentials (or serving `LocalGitRepoStore` directly). |
| **`:8080` `admin_ingress`** *(External / Host Network ONLY · Unreachable from Plane 2)* | `POST /v1/webhooks/{connector_name}` | Inbound Connector Webhooks | Enforces body-size and rate limits, delegates cryptographic signature verification and normalization to `ConnectorAdapter.parse_webhook()` with `webhook_secret` from `SecretStore`, and publishes `connector.<name>.<event_type>` to Port 6 `EventTransport`. |
| **`:8080` `admin_ingress`** | `GET /v1/connectors/{connector_name}/views/{view_id}` & `/v1/admin/*` & `/healthz` | Board Admin API & Read-Through Views | Serves versioned Control Plane APIs (`config.get`/`patch`, projections, commands, `Operational Pause`), optional stateless `ConnectorAdapter.fetch_view()` projections (zero external Core DB tables), and readiness probes. |

**Normative Requirements:**
- `REQ-GW-01` (**CLI-First Execution & SDK Staging**): Phase 1 execution adapters MUST run unmodified frontier coding agent CLIs headlessly inside Plane 2 (`codex_cli`: `codex exec --json`, `claude_cli`: `claude -p --output-format stream-json --permission-mode dontAsk`, `gemini_cli`: `gemini --skip-trust -p --output-format stream-json`) wired to Stateless Streamable HTTP `/mcp` via environment-variable Bearer headers and staged `/sdk/sourdough_client.py` + `/sdk/capabilities.pyi` (reading strictly `SOURDOUGH_GATEWAY_URL` and `SOURDOUGH_SHIFT_TOKEN`).
- `REQ-GW-02` (**Extensible Adapter Protocol, Zero Phase 1 Custom Tool Loop**): `AgentAdapter` Protocol MUST remain extensible for future lightweight adapters, while Phase 1 MUST NOT maintain a duplicate custom HTTP API tool-loop or custom `sandbox_execute_python` runner alongside native CLI execution.
- `REQ-GW-03`: `ShiftTokenRegistry` MUST mint 256-bit CSPRNG Bearer tokens (`secrets.token_urlsafe(32)`), store ONLY SHA-256 digests in memory bound to `(instance_id, agent_id, shift_id, fencing_token, expires_at_ns)`, verify via `hmac.compare_digest`, and revoke synchronously on shift completion, timeout, `Pause`, or retirement.
- `REQ-GW-04`: `GatewayConfig` MUST separate `sandbox_proxy` (`:8000` bind + `advertised_url`) from `admin_ingress` (`:8080` bind) so Plane 2 cannot reach `:8080` at the TCP layer. Startup MUST fail closed if `advertised_url` uses plaintext `http://` for any host outside local container-gateway addresses (`localhost`, `127.0.0.1`, `control-plane`, `host.docker.internal`, `host.openshell.internal`).
- `REQ-GW-05` (**Transparent Per-Provider LLM Proxy, Sentinel Substitution & OAuth Lock**): Plane 2 MUST NEVER receive raw subscription OAuth refresh tokens or provider API keys; CLIs inside Plane 2 authenticate to `/v1/llm/{provider}/*` using only the ephemeral sentinel `ShiftToken`, and Plane 1 normalizes auth headers (`Bearer` vs. `x-api-key`) and serializes OAuth token refreshes under a single-writer lock strictly outside Plane 2 without translating provider wire formats.

### 6.5 Port 4: `StateStore` (`src/sourdough/foundation/storage/`)
- `REQ-STATE-01` (**Port Isolation & Standard `SQLAlchemy 2.0 Core + Alembic` Backend**): All authoritative persistence MUST sit behind a narrow `StateStore` Port Protocol so Core Company OS modules remain completely database-agnostic across local SQLite, cloud PostgreSQL (AWS RDS/Aurora, Neon, Cloud SQL), and swappable cloud actor stores (e.g., Cloudflare Durable Object SQLite). The standard Python implementation MUST use **`SQLAlchemy 2.0 Core`** (explicit typed tables and SQL expressions, `BigInteger` 64-bit timestamps and minor-unit amounts, zero ORM lazy-loading magic) paired with **`Alembic`** versioned migrations (`alembic_version`). Single-writer SQLite instances MUST acquire exclusive `flock` (`<SOURDOUGH_DATA_DIR>/run/writer.lock`) and enforce `PRAGMA busy_timeout`, `PRAGMA journal_mode=WAL`, `PRAGMA synchronous=FULL`, `PRAGMA foreign_keys=ON`, `PRAGMA trusted_schema=OFF`, `STRICT` SQLite dialect tables, and explicit `BEGIN IMMEDIATE` transactions.
- `REQ-STATE-02` (**Strict Import Boundary Guardrail**): Packages `src/sourdough/company/`, `src/sourdough/runtime/`, and `src/sourdough/agent/` MUST NOT import `sqlite3` or `sqlalchemy` directly or read database files outside `foundation/storage/` (enforced automatically by CI architecture tests).
- `REQ-STATE-03`: Write transactions MUST NOT remain open across model inference, sandbox execution, remote Git I/O, or external connector calls.

### 6.6 Port 5: `SecretStore` (`src/sourdough/foundation/contracts/secrets.py`, `src/sourdough/runtime/secrets/`)
```python
class SecretStore(Protocol):
    store_name: str
    def has_secret(self, secret_ref: str) -> bool: ...
    def resolve_secret(self, secret_ref: str) -> MaskedSecret: ...
    def put_secret(self, key: str, secret: str) -> str: ...
    def delete_secret(self, key: str) -> bool: ...
    def scrub_text(self, text: str) -> str: ...
    def scrub_value(self, value: Any) -> Any: ...
```
- `REQ-SEC-01`: Supported backends MUST include `FileSecretStore` (default for container deployments: `/run/secrets/<name>`, `0o600`, `O_NOFOLLOW`), `EnvSecretStore` (configured prefix), and `KeychainSecretStore` (explicit per-instance `service_name` required; global hardcoded service names prohibited), with cloud KMS/Secrets Manager pluggable under the identical protocol.
- `REQ-SEC-02`: `resolve_secret()` MUST return a single-consumption `MaskedSecret`. Raw secrets MUST NEVER persist in `StateStore`, `config.json`, Git commits, JSONL sessions, diagnostic logs, or Execution Plane environments.

### 6.7 Port 6: `EventTransport` (`src/sourdough/runtime/events/`)
- Full normative `EventEnvelope` schema, `EventTransport` Protocol, and two-layer `Event Router` & `Scheduler` separation reside in [Core OS Design §3](engineering/core-os-design.md#3-event-first-always-on-spine--port-6-eventtransport-part-1--locked-adr-11) (`REQ-EVT-01`..`06`).
- `EventTransport` MUST remain a strictly generic, durable MQ transport layer carrying dot-delimited topics (`*`/`>` wildcards) and `dedupe_key` (`Nats-Msg-Id` / SQL `UNIQUE`) with zero AI Company OS semantics inside adapters.
- Supported backends MUST include `SqlEventTransport` (default zero-extra-infra local backend), `NatsJetStreamTransport` (`nats-py`, opt-in `--profile nats` in Compose and standard on Kubernetes, durable pull consumer with `AckPolicy.EXPLICIT`), and swappable cloud queue adapters (e.g., `CloudflareQueueTransport`).

---

## 7. `RuntimeConfig` (`<SOURDOUGH_DATA_DIR>/config.json`) Specification

All non-secret company guardrails, reusable `ExecutionProfile` presets, and port bindings are validated by Pydantic v2 (`extra="forbid"`):

```json
{
  "instance_id": "sourdough-main",
  "company": {
    "name": "sourdough-main",
    "board_ids": ["board:owner"],
    "max_parallel_agents": 4,
    "denied_actions": []
  },
  "execution_profiles": {
    "default": {
      "adapter": "codex_cli",
      "provider": "openai_codex",
      "model": "gpt-6.2-sol",
      "reasoning_effort": "medium",
      "auth_mode": "subscription_oauth",
      "billing_mode": "subscription",
      "sandbox_image": null,
      "tool_exposure": null
    }
  },
  "events": {
    "transport": "sql",
    "nats": {
      "url": "nats://nats:4222",
      "stream_name": "SOURDOUGH_EVENTS",
      "duplicate_window_seconds": 180
    }
  },
  "sandbox": {
    "runtime": "openshell",
    "image": "sourdough-agent:latest",
    "openshell": {
      "cluster": null,
      "workspace": "sd-sourdough-main",
      "landlock_compatibility": "hard_requirement",
      "provider_profiles": []
    },
    "docker": {
      "network_mode": "bridge",
      "host_gateway": "host.docker.internal"
    },
    "policy": {
      "read_only_root": true,
      "allow_network": false,
      "allowed_endpoints": [],
      "memory_mb": 2048,
      "cpu_cores": 2.0,
      "pids_limit": 256,
      "disk_mb": 2048,
      "idle_timeout_seconds": 600,
      "shift_timeout_seconds": 300,
      "frozen": true
    }
  },
  "repos": {
    "company": {
      "backend": "github",
      "org": "",
      "repo": "",
      "remote_url": "",
      "default_branch": "main",
      "publish_mode": "pr",
      "auth_secret_ref": "file:github_token"
    },
    "agent": {
      "backend": "github",
      "org": "",
      "repo_pattern": "{instance_id}-agent-{agent_id}",
      "branch_strategy": "repo_per_agent",
      "auth_secret_ref": "file:github_token"
    }
  },
  "secrets": {
    "backend": "file",
    "secrets_dir": "/run/secrets",
    "keychain_service": null,
    "env_prefix": "SOURDOUGH_SECRET_"
  },
  "llm": {
    "rate_cards": {}
  },
  "sandbox_proxy": {
    "bind_host": "0.0.0.0",
    "bind_port": 8000,
    "advertised_url": "http://control-plane:8000",
    "default_tool_exposure": "codemode",
    "shift_token_ttl_seconds": 900
  },
  "admin_ingress": {
    "bind_host": "0.0.0.0",
    "bind_port": 8080
  }
}
```

**Normative Requirements:**
- `REQ-CFG-01`: Resolution precedence MUST be: schema defaults -> `<SOURDOUGH_DATA_DIR>/config.json` -> explicit CLI/env overrides (surfaced in `config.get` as `env_overrides`).
- `REQ-CFG-02`: `config.get` MUST return `(config, base_hash, json_schema, env_overrides, backend_health)`, where `base_hash` is the SHA-256 hex digest of canonical authored JSON and `json_schema` is `RuntimeConfig.model_json_schema()`.
- `REQ-CFG-03`: `config.patch(patch, base_hash, replace_paths=())` MUST reject stale `base_hash` (`409 Conflict`), apply RFC 7396 Merge Patch semantics, and reject any array shrinkage or deletion unless the dot-separated field path appears in `replace_paths`.
- `REQ-CFG-04`: Credential fields MUST accept only opaque `SecretRef` formats (`file:*`, `envref:*`, `keychain:*`, `kms:*`), MUST reject raw secret patterns, and MUST reject the reserved redaction sentinel `"__SOURDOUGH_REDACTED__"` fail-closed.
- `REQ-CFG-05`: Persistence MUST use atomic temp-file + `fsync` + `os.replace` (`0o600`) only after full validation succeeds, preserving the last-known-good snapshot on error. Every field MUST declare `reload ∈ {"live", "restart_required"}`.

---

<a id="8-single-writer-desk-derived-search-index-consolidation--workspace"></a>

## 8. Single-Writer `/agent`, Consolidation & Shared `/company`

- **Single-Writer Authority (`REQ-AGENT-01`):** Remote `RepoStore` `commit_sha` is the sole authoritative version of `/agent`. During a shift, only the Execution Plane sandbox mutates `/agent`. Control Plane deterministically projects company guardrails/skills into `/agent` before execution and discards any unauthorized edits to Control-Plane-projected paths prior to commit during `sync_back`.
- **Physical Harness State Separation (`REQ-AGENT-02`):** JSONL session transcripts, offloaded execution logs, consolidation cursors, and locks MUST reside strictly in `<SOURDOUGH_DATA_DIR>/state/agents/<agent_id>/` (`AgentStateDir`) and MUST NEVER be mounted into a sandbox.
- **File-Native Agent Memory (`REQ-AGENT-03`):** Frontier coding-agent CLIs search and read `/agent` (`MEMORY.md`, `memory/`, `skills/`) directly on the sandbox filesystem using native tools (`rg`/`grep`); Core Control Plane MUST NOT maintain a competing SQLite FTS5 mirror (`MemoryIndex` retired).
- **Asynchronous Memory Consolidation (`REQ-AGENT-04`):** Scheduled `memory.consolidation_due` consolidation (`Memory Consolidation / Dreaming`, `agent/consolidation.py`) MUST execute as a standard shift through `SandboxRuntime` + `RepoStore`, staging redacted session summaries read-only under `/tmp/consolidation_input/` via `write_file()` and committing updates via standard Git (`RepoStore.rollback(target_sha)`).
- **Shared `/company` Collaboration (`REQ-CO-01`):** Shared company repositories mount at `/company` (housing `CHARTER.md`, shared code, research, reports, and runbooks) with canonical employee Git authorship (`{display_name} <{agent_id}@{instance_id}.sourdough>`). Agents push exclusively to feature branches (`agent/{agent_id}/{slug}`); `main` promotion flows strictly through Gateway-authorized `company.publish` (PR creation or verified merge + `company.published` event).

---

## 9. Deterministic Shift Execution Lifecycle & Recovery Semantics

### 9.1 Formal State Machine

```mermaid
stateDiagram-v2
  [*] --> QUEUED: EventTransport -> EventRouter -> inbox
  QUEUED --> CLAIMED: Atomic Work Lease + fencing_token++
  CLAIMED --> PROVISIONING: Snapshot ExecutionProfile + Mint ShiftToken + acquire(SandboxSpec)
  PROVISIONING --> SYNCING: Git clone/fetch /agent & /company via /v1/git/* + stage projections, /sdk, /tmp/prompt.md
  SYNCING --> EXECUTING: start_exec(ExecRequest) -> ExecHandle
  EXECUTING --> COMMITTING: Turn exits normally -> sync_back() (commit & push or conflict branch)
  EXECUTING --> INTERRUPTED: Pause / Retirement / Timeout -> Revoke ShiftToken -> ExecHandle.kill()
  PROVISIONING --> FAILED: Fail-closed runtime error / timeout
  SYNCING --> FAILED: Unrecoverable repo auth/transport error
  COMMITTING --> SETTLING: Revoke ShiftToken (finally) + cleanup /tmp/prompt.md
  INTERRUPTED --> SETTLING: Revoke ShiftToken (finally) + cleanup /tmp/prompt.md
  FAILED --> SETTLING: Revoke ShiftToken (finally)
  SETTLING --> COMPLETED: Persist JSONL session + record shift receipt & usage_records (+ api_usage Ledger post) + complete lease
  SETTLING --> QUEUED: Transient retry / Pause requeue (backoff)
```

### 9.2 Failure, Fencing & Startup Reconciliation Matrix

| Failure / Threat Scenario | Owning Boundary | Normative Recovery Contract |
|---|---|---|
| Unauthorized read of `company.sqlite`, `SecretStore`, `AgentStateDir`, or peer `/agent` | `SandboxRuntime` | Blocked at kernel/container filesystem boundary (`ENOENT`/`EACCES`). |
| Unauthorized outbound network connection | `SandboxRuntime` | Blocked by default-deny L7 egress policy (strictly one allowlisted endpoint: Plane 1's `advertised_url` Ingress). |
| Memory, PID, or scratch disk exhaustion | `SandboxRuntime` | Terminated deterministically by kernel cgroups and bounded `tmpfs`. |
| Mid-shift `Pause`, retirement, or deadline expiration | `Operational Pause` + `ShiftTokenRegistry` + `ExecHandle` | Synchronous `ShiftToken` revocation (immediate HTTP `401`) followed by `ExecHandle.kill()` and `finally` scratch cleanup. |
| Control Plane crash & restart mid-shift | `Control Plane` + `SandboxRuntime` | (1) Empty in-memory `ShiftTokenRegistry` invalidates 100% of pre-crash tokens; (2) `reclaim_expired_shifts()` increments `fencing_token` and requeues; (3) `reconcile_instance(instance_id)` cancels orphaned execs and deletes leaked ephemeral sandboxes strictly within this instance's scope. |
| Stale container or snapshot replaying old token | `ShiftTokenRegistry` + `ActionGateway` | Rejected immediately (`401` revoked/unknown token or `shift_fenced` obsolete `fencing_token`). |
| `acquire()` timeout or dropped gRPC channel | `OpenShellSandboxRuntime` | Idempotent `request_id` + deterministic sandbox name; retry inspects `get_session` prior to recreation and awaits `wait_deleted(expected_sandbox_id=...)` on replacement. |
| Restricted/untrusted shift audience | `SandboxSpec` | Configure `RepoMountSpec.access = "ro"` or omit `/agent` mount rather than applying userspace regex redaction. |

---

## 10. Falsifiable Qualification Matrix & Phased Delivery

Design conformance is proven only by objective execution evidence:

| Phase | Deliverable Scope | Mandatory Verification Oracle |
|---|---|---|
| **Phase 1: Core 6-Port Runtime & Packaging** *(Zero Client UI edits)* | Hash-locked dependencies (`mcp`, `uvicorn`, `httpx`, `sqlalchemy`, `alembic`, `croniter`, `structlog`, `opentelemetry-api`, extras `openshell`, `docker`, `github`, `postgres`, `nats`, `otel`); one-command `deploy/` OCI & two-network Compose packaging (restricted Docker socket proxy, dual-listener `:8000`/`:8080`, opt-in `--profile postgres`, `--profile nats`, `--profile otel`, `--profile trading`); `RuntimeConfig` (`llm.rate_cards`, `sandbox_proxy`, `admin_ingress`) + `config.get`/`config.patch`; `StateStore` Port (`SQLAlchemy 2.0 Core + Alembic`, 20-table zero-base Core OS schema); `SecretStore` (`runtime/secrets/`: `/run/secrets`, Env, Scoped Keychain); `EventTransport` (`SqlEventTransport` default, `NatsJetStreamTransport` opt-in); `SandboxRuntime` (`OpenShell` default, `Docker` fallback, fail-closed); `RepoStore` (`GitHub` default, `git_sync.py`, opt-in `LocalGit`); Dual-Listener Control Plane Proxy (`runtime/proxy/`: `:8000` Code Mode Python SDK + Stateless Streamable HTTP `/mcp` + per-provider LLM Proxy with OAuth refresh lock + Git Proxy; `:8080` Admin API + `/v1/webhooks/*` + `/v1/connectors/*/views/*`); strict DIP `foundation/contracts/connector.py` ↔ `external/` (`McpConnectorAdapter`, `HttpWebhookAdapter`) + `ConnectorService`; Dual-Plane Observability (`foundation/telemetry.py` OTel `gen_ai.*` + `scrub_secrets`) & append-only `audit_log`; Corporate General Ledger & shift `usage_records`; CLI-first headless adapters (`codex_cli`, `claude_cli`, `gemini_cli`); `AgentStateDir` + `consolidation.py` + `Startup Reconciliation`; CI import-boundary tests & Port/Adapter Contract Suites. | Deterministic offline CI suite (`$0` via `tests/fakes/` and `tests/contracts/`): verifies `REQ-CORE-01..04`, `REQ-AUTH-01..05`, `REQ-EVT-01..06`, `REQ-COL-01..06`, `REQ-CON-01..06`, `REQ-OBS-01..06`, `REQ-FIN-01..06`, `REQ-EXE-01..06`, `REQ-SBX-01..05`, `REQ-REPO-01..06`, `REQ-GW-01..05`, `REQ-STATE-01..03`, `REQ-SEC-01..02`, `REQ-CFG-01..05`, `REQ-AGENT-01..04`, `REQ-CO-01`, zero cross-layer import violations, shift recovery, and concurrent multi-instance isolation. |
| **Phase 2: Live Isolated Canaries & Shared `/company`** | Shared `/company` multi-agent branch collaboration, `company.publish`, `team.situation`. | Live canary execution deploying two co-located instances via `deploy/docker-compose.yml` against real `OpenShell` sandboxes: proves host DB denial, cross-instance & peer `/agent` denial, unauthorized L7 egress denial, cgroup enforcement, Code Mode + remote GitHub sync, and non-interference on sibling teardown. |
| **Phase 3: Optional Board Client UI** | Schema-driven `SettingsView` consuming `config.get`/`config.patch` and read-only `/agent` & `/company` Explorer consuming `RepoStore` APIs. | Frontend Vitest suite + live API contract tests confirming Data/Link state separation and CAS conflict handling. |
| **Phase 4: Cluster & Cloud IaC Packs** | Kubernetes Helm/manifests (`deploy/cloud/k8s/`) and Edge/Durable-Actor manifests (`deploy/cloud/edge/`). | Deployment qualification proving identical 6-port runtime behavior with zero business-logic changes. |
