# Sourdough System Architecture Specification (`SPEC.md`)

Document Class: **Normative Architecture Specification** · Conventions: RFC 2119 (`MUST`, `MUST NOT`, `SHALL`, `SHOULD`, `MAY`) · [Product Intent](intent.md) · [Documentation Index](README.md) · [Architecture Overview](architecture.md) · [Implementation Architecture](engineering/implementation-architecture.md) · [Glossary](glossary.md)

---

## 1. Scope, Objectives & Normative Conventions

### 1.1 System Objective
Sourdough is an autonomous operating system for an AI-staffed organization. The system MUST maintain durable institutional identity, authority boundaries, financial accounting, shared asset custody, and verifiable external obligations independently of any interactive client, model session, host process, or ephemeral compute container.

### 1.2 Terminology Stratification
To prevent conceptual leakage between business semantics and infrastructure mechanisms, all specifications, code interfaces, and wire schemas MUST observe a two-tier vocabulary boundary:

- **Domain Layer Vocabulary (Organizational Semantics):** `Company`, `Board`, `Principal`, `Employee (Agent)`, `Role`, `Grant`, `Pause`, `Desk`, `Workspace`, `Shift`, `Inbox`, `Channel`, `Message`, `Approval`, `Artifact`, `Ledger`, `Charter`, `Domain`.
- **Systems & Infrastructure Vocabulary (Execution Mechanisms):** `Three-Plane Architecture` (`Control Plane`, `Execution Plane`, `Repository Plane`), `Single-Writer Control Plane`, `Isolated Sandbox (Default-Deny Egress)`, `Proxy-Based Credential Injection`, `Git Proxy (Git Smart HTTP)`, `Harness-Managed Git Sync`, `Immutable OCI Image`, `Externalized Configuration`, `Zero Ambient Host State`, `Multi-Instance Isolation`, `Environment Parity`, `SandboxRuntime`, `RepoStore`, `StateStore`, `SecretStore`, `Capability Gateway`, `Control Plane Proxy`, `On-Demand Tool Discovery`, `Programmatic Tool Calling (Code Mode)`, `Streamable HTTP MCP`, `Derived Search Index`, `Short-Lived Scoped Token`, `Monotonic Fencing Token`, `Work Lease`, `Transactional Outbox`, `Compare-And-Swap (CAS)`, `RFC 7396 Merge Patch`, `L7 Egress Policy`, `Startup Reconciliation`, `Fail-Closed`.

---

## 2. Architectural Decision Records (ADRs)

Every structural boundary in this specification derives from explicit operational requirements, failure forces, and accepted trade-offs.

### ADR-01: Unified Single-Writer ACID Control Plane (Three-Plane Architecture) vs. Split-Worker Microservices
- **Objective:** Guarantee linearizable authority enforcement, exact budget/capital accounting, duplicate-free external effect admission, synchronous `ShiftToken` revocation, and **strict deployment-topology parity** between single-host workstations and cloud clusters.
- **Forces & Rejected Alternatives:** Decomposing identity, RBAC, pause holds, ledger reservations, inbox leasing, and shift orchestration into separate network services introduces distributed consensus overhead, extra internal server-to-worker auth/heartbeat/pause-propagation protocols, and split-brain races when an orchestrator and control plane restart independently. Splitting orchestration only in cloud deployments while embedding it locally breaks environment parity (`ADR-02`). Conversely, running untrusted agent code in the Control Plane process exposes `StateStore` and `SecretStore` to memory and filesystem compromise.
- **Decision:** Adopt one invariant **3-Plane Topology** across every deployment target (single host, dedicated server, Kubernetes, and cloud durable actors):
  1. **Plane 1 (`Control Plane`, `sourdough-server`):** Single-Writer Control Plane owning both authoritative Company OS state transitions and lightweight async shift orchestration (`CompanyDispatcher` + `AgentRunner`, kept behind DB-free internal module boundaries strictly for modularity and testability, never split into a separate deployment plane).
  2. **Plane 2 (`Execution Plane`, `SandboxRuntime` / `sourdough-agent`):** Separate-namespace, kernel-isolated compute plane executing all untrusted workloads and heavy CPU/RAM/disk work.
  3. **Plane 3 (`Repository Plane`, `RepoStore`):** Authoritative remote Git hosting for `/desk` and `/workspace`.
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

### ADR-04: Remote-First Git `RepoStore`, Git Proxy & Derived Search Index vs. Direct Sandbox Git / Shared Host FS
- **Objective:** Provide durable version history, auditable authorship attribution, multi-agent collaboration, and compute-location independence for `/desk` and `/workspace` without shared host mounts, without exposing upstream Git credentials to Plane 2, and without opening direct external Git-host egress from sandboxes.
- **Forces & Rejected Alternatives:** Mounting Control Plane host directories into sandboxes breaks separate-server and cloud portability. Giving Plane 2 direct HTTPS access to `github.com` with short-lived tokens or PATs widens the L7 egress perimeter (enabling data exfiltration to attacker-owned public repositories/gists), exposes raw PATs in deployments without GitHub Apps, and prevents 0ms revocation of in-flight pushes on `Pause`. Simultaneously permitting Control Plane mutations and sandbox filesystem mutations causes split-brain write conflicts; aborting headless pushes on merge conflicts permanently stalls unattended agents.
- **Decision:** Designate remote Git hosting behind `RepoStore` (**Port 2**, standard default: **`GitHubRepoStore`** via `githubkit`) as the **Single Source of Truth** for `/desk` and `/workspace`, with zero host-path fields in `RepoMountSpec`. Route **100% of Plane 2 Git traffic** through Plane 1's Control Plane Proxy (`/v1/git/{desk|workspace}.git/*`, **Git Proxy**) authenticated solely by the active `Bearer ShiftToken`—keeping upstream Git credentials strictly inside Plane 1 `SecretStore`, enforcing branch/ref policy (`agent/{agent_id}/*` on `/workspace`, zero `--force` pushes, zero `main` pushes) on `git-receive-pack`, and shrinking Plane 2's L7 egress allowlist to **one single endpoint (`advertised_url`)**. Enforce a **Single-Writer** rule during each shift (`Harness-Managed Git Sync` for `/desk`, native `git` CLI + Gateway `workspace.publish` for `/workspace`; Control Plane retains authoritative ownership over projected `AGENTS.md` and `skills/**`). Demote SQLite FTS5 (`MemoryIndex`) to a pure **Derived Search Index** keyed by `(agent_id, indexed_commit_sha)` updated strictly post-`sync_back`. Bootstrap empty repositories automatically and resolve headless non-fast-forward `/desk` conflicts non-destructively via `conflict/{agent_id}/{run_id}` without `--force`.
- **Consequences & Trade-Offs:**
  - *Gained:* Zero raw or short-lived upstream Git credentials inside Plane 2 (safe for both GitHub Apps and PATs); Plane 2 becomes a pure isolated sandbox with default-deny egress (`allow: advertised_url` only); synchronous `Pause`/`fencing_token` revocation blocks `git push` immediately (`HTTP 401`); swapping `GitHub` / `GitLab` / cloud Git / `LocalGit` requires zero changes to Plane 2 containers or firewall rules.
  - *Accepted Trade-Off:* Git pack streaming traverses Plane 1's ASGI proxy (negligible overhead for code and Markdown repositories; large binary assets belong in dedicated artifact storage, not `/desk`).

### ADR-05: Control Plane Proxy (Code Mode, Streamable HTTP MCP, LLM Proxy & Git Proxy)
- **Objective:** Scale safely from dozens to hundreds of company and domain capabilities without O(N) prompt-token overhead, multi-turn serialization latency, intermediate payload contamination, multiple ingress ports, or credential exposure in Plane 2.
- **Forces & Rejected Alternatives:** Serializing full JSON schemas for every authorized action into every model turn inflates context cost linearly with capability count and degrades tool selection precision. Returning large intermediate API/query payloads directly into model context consumes context budgets and forces unnecessary inference round-trips. Exposing separate host Unix sockets, MCP bridges, loopback LLM relays, and direct external Git egress multiplies network surfaces and breaks single-perimeter containment.
- **Decision:** Consolidate **100% of Execution-Plane-to-Control-Plane and external-dependency traffic** onto **one authenticated ASGI server** (`Starlette` + `mcp` + `uvicorn`, **Port 3**) per deployed instance, serving four cohesive route groups: (1) **Code Mode API** (`/v1/gateway/{capabilities,describe,sdk,call}`) for on-demand tool discovery and programmatic execution inside `SandboxRuntime`, (2) **Streamable HTTP MCP** (`/mcp`, defaulting to 3-tool `codemode` exposure with opt-in `direct` exposure), (3) **LLM Inference Proxy** (`/v1/llm/*`), and (4) **Git Proxy** (`/v1/git/{desk|workspace}.git/*`, Git Smart HTTP). Authenticate every route with one in-memory, constant-time verified **256-bit Short-Lived Scoped Token** (`ShiftTokenRegistry`, stored as SHA-256 digests). Separate listener binding (`bind_host`, `bind_port`) from sandbox callback addressing (`advertised_url`), enforcing `https://` fail-closed for non-local hosts.
- **Consequences & Trade-Offs:**
  - *Gained:* Constant O(1) baseline tool context footprint (~1,000 tokens); strictly **one** L7 egress allowlist rule for Plane 2 (`advertised_url`); unified 0ms token revocation across RPC, MCP, LLM, and Git on Pause/timeout/retirement/restart; zero vendor or Git secrets inside Plane 2.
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

---

## 3. Three-Plane Architecture

```mermaid
flowchart TB
  subgraph STACK["Deployable Runtime Instance (Immutable OCI Packaging · Identical Locally & in Cloud)"]
    subgraph P1["Plane 1: Control Plane (sourdough-server — Single-Writer Control Plane)"]
      CORE["Core Company OS (16 STRICT Tables + Opt-In Domain Packs)\nIdentity · RBAC · Pause · Outbox · Actor Inbox · Timers · Event Bus · Interactions · Ledger"]
      ORCH["Shift Orchestration Module (CompanyDispatcher + AgentRunner)\nInternal DB-Free Boundary · Lease, Token & Sandbox Lifecycle"]
      STATE["Port 4: StateStore (Protocol)\nSQLAlchemy 2.0 Core + Alembic (SQLite WAL | PostgreSQL) | Swappable Durable Actor SQLite"]
      SECRETS["Port 5: SecretStore\nFileSecretStore (/run/secrets/*) | EnvSecretStore | Scoped Keychain | Cloud KMS"]
      CFG["RuntimeConfig (/data/config.json)\nPydantic v2 · base_hash CAS · RFC 7396 · replace_paths · SecretRef"]
      ASTATE["AgentStateDir (/data/state/agents/<agent_id>/)\nCanonical JSONL Sessions · Offloaded Logs · Consolidation Cursor (Never Mounted in Plane 2)"]
      FTS["Derived Search Index: MemoryIndex (FTS5)\nKeyed by (agent_id, indexed_commit_sha) · Updated Post-sync_back"]
      INGRESS["Port 3: Control Plane Proxy (Single Port :8000 — ONLY Egress Endpoint Allowed for Plane 2)\n• /v1/gateway/{capabilities,describe,sdk,call}  [Code Mode RPC]\n• /mcp                                          [Streamable HTTP MCP: codemode | direct]\n• /v1/llm/{provider}/*                          [Transparent LLM Proxy: Subscription OAuth & API Keys]\n• /v1/git/{desk|workspace}.git/*                [Git Proxy (Git Smart HTTP) + Ref Policy]\nAuth: In-Memory ShiftTokenRegistry (CSPRNG 256-bit, SHA-256 Digest, Constant-Time Verify)"]
      CORE --- ORCH
      CORE --- STATE
      CORE --- SECRETS
      CORE --- CFG
      CORE --- ASTATE
      CORE --- FTS
      CORE --- INGRESS
    end

    subgraph P2["Plane 2: Execution Plane — Isolated Sandbox (Default-Deny Egress) (Port 1: SandboxRuntime)"]
      RT["OpenShellSandboxRuntime (Default: gRPC/Protobuf, Scoped Workspace)\nDockerSandboxRuntime (OCI Fallback via Restricted Socket Proxy) | Cloud Sandbox Backends"]
      subgraph BOX["Isolated OCI Sandbox (sourdough-agent — Zero Upstream Secrets, Zero Direct Internet)"]
        DESK["/desk (Git Working Tree — Harness Sync via /v1/git/desk.git)"]
        WS["/workspace (Shared Checkout — Native git CLI via /v1/git/workspace.git)"]
        SDK["/sdk (sourdough_client.py + capabilities.pyi)"]
        AGENT["Employee Workload (CLI-First Coding Agents | Optional Lightweight API Adapter)"]
        AGENT --- DESK
        AGENT --- WS
        AGENT --- SDK
      end
      RT --- BOX
    end
  end

  subgraph P3["Plane 3: Repository Plane (Port 2: Remote-First RepoStore)"]
    REPO["GitHubRepoStore (Standard Default via githubkit)\nSwappable: GenericGit | Cloud Artifact Git | Opt-In LocalGit"]
  end

  EXT["External Zone (Secret-Less Connectors & Isolated Domain Execution Engines)"]

  ORCH -->|"Control RPC (gRPC / OCI API / Cloud HTTP)"| RT
  AGENT -->|"HTTP/HTTPS + Bearer ShiftToken to advertised_url ONLY\n(Code Mode · MCP · LLM · Git Smart HTTP — Single L7 Egress Rule)"| INGRESS
  P1 <-->|"Git Smart HTTP Upstream (SecretStore-Injected Auth)\n+ Remote Read/Diff & Gateway-Gated PR Publish"| REPO
  CORE -->|"Authorized MaskedSecret-Injected Connector Calls"| EXT
```

---

## 4. Packaging, Storage Layout & Multi-Instance Isolation

### 4.1 Immutable Deployment Artifacts (`deploy/`)
- `deploy/control-plane.Dockerfile` builds the immutable `sourdough-server` OCI image (Plane 1: Core Company OS, Shift Orchestration, Alembic schema migrations, and Control Plane Proxy).
- `deploy/agent-sandbox.Dockerfile` builds the immutable `sourdough-agent` OCI image (Plane 2 portable workload container pre-packaging supported coding agent CLIs, `git`, `python3`, and `/sdk`, shared across `OpenShell`, `Docker`, Kubernetes, and managed cloud container runtimes).
- `deploy/docker-compose.yml` and `deploy/.env.example` provide **one-command local infrastructure provisioning** (`docker compose -f deploy/docker-compose.yml up -d`) wiring:
  1. **Two strictly separated networks:** `sourdough_egress` (outbound internet permitted — Plane 1 only) and `sourdough_sandbox_internal` (`internal: true` — zero direct internet; Plane 2 sandboxes attach exclusively here with Plane 1 `:8000` as their sole reachable endpoint).
  2. **Plane 1 (`sourdough-server`):** Mounted `SOURDOUGH_DATA_DIR=/data` volume, `/run/secrets/*` mounts, automatic schema migration on startup, and `/healthz` readiness healthcheck.
  3. **Sandbox Backend:** Default `OpenShell` gateway (Docker driver) OR hardened `Docker` fallback via a **restricted Docker socket proxy sidecar** (`CONTAINERS`/`NETWORKS`/`IMAGES` only; `PRIVILEGED=0`, `VOLUMES=0`, `HOST=0` — raw `/var/run/docker.sock` MUST NOT be mounted directly into `sourdough-server`).
  4. **Opt-In Compose Profiles:** `--profile postgres` (local PostgreSQL matching cloud deployments) and `--profile trading` (external isolated trading execution engine container in the External Zone, zero coupling to Core OS).

### 4.2 Mounted Data Volume Layout (`SOURDOUGH_DATA_DIR`, default `/data`)
Control Plane processes MUST store all persistent local state strictly inside `SOURDOUGH_DATA_DIR` (`0o700`) and MUST NOT read or write ambient host directories (`~/Library/Application Support/Sourdough`, `~/.sourdough`, `/tmp/sourdough.sock`):

```text
/data/                           # Dedicated persistent volume per deployed instance (0o700)
├── config.json                  # Authoritative non-secret RuntimeConfig (0o600)
├── company.sqlite               # Control Plane StateStore (SQLite deployment)
├── artifacts/                   # Published durable company artifacts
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
5. `RepoStore` targets (`repos.workspace`, `repos.desk`) MUST be explicitly bound per instance in `config.json`.
6. Each instance MAY pin an independent immutable OCI image digest (`@sha256:...`), isolating release rollouts across instances.

---

## 5. Core Company OS Primitives & Authoritative Schema

Sourdough retains its industry-neutral **7-Primitive Core Company OS** persisted across **16 `STRICT` Core tables** (`src/sourdough/foundation/storage/core.sql`), extended by pure declarative `Domain` plugins owning isolated domain-prefixed tables:

| # | Primitive | Authoritative Tables | Core Invariants |
|---|---|---|---|
| 1 | **Identity & Policy** | `principal`, `role`, `grant`, `pause` | Monotonic `next_fencing_token` per principal; single-Grant RBAC evaluation (no combining permissions across separate grants); optional JIT `expires_at_ns` and live `revoked_at_ns`; unconditional fail-closed `company:all` and scoped `Pause`. |
| 2 | **Capability Gateway** | `gateway_call` | Sole 5-stage admission enforcement point: (1) Principal authentication, run fencing & `(company_id, call_id)` idempotency; (2) Fail-closed `Pause`; (3) Default-deny single-Grant RBAC; (4) Secret scrubbing & budget verification; (5) Atomic local Core/Domain commit or Boundary A/B/C transactional outbox dispatch. |
| 3 | **Actor Inbox** | `inbox` | Strictly one inbound mailbox per employee (`FK(company_id, event_id)`, `UNIQUE(company_id, agent_id, event_id)`, partial unique index on `state = 'running'`). Atomic co-claiming of up to `max_batch_size` sibling due events under one `(run_id, fencing_token, lease_expires_at_ns)`. |
| 4 | **Timer & Event Bus** | `timer`, `event`, `subscription` | Pure Event-first wake pipeline: one-shot `follow_up` and recurring `schedule` timers (with automatic Pause catch-up coalescing) publish `timer:due` to the append-only `event` log. `EventBus.route()` advances one `principal.last_event_seq` offset per agent, enforces anti-self-wake and `loop_depth < 6`, and routes `target_ids` or authorized stateless `subscription` matches (bare `*` prohibited) into `inbox`. |
| 5 | **Interaction** | `channel`, `message`, `approval`, `artifact` | Unified `Message` stream (`channel.post` -> `message:posted`; DM auto-addressing & `@mention` extraction); governance-only `Approval` (`permission` JIT Grant + `board_approval` with `deferred_action`/`deferred_args` and `request_payload` echo on `approval:decided`); Copy-on-Publish `Artifact` with `owner_epoch` CAS transfer. |
| 6 | **Ledger** | `journal` | Double-entry balanced accounting (`SUM(amount_minor) = 0` per `tx_id`) for inference spend, connector fees, capital, and settlements. |
| 7 | **External Plugin** | `connector`, `domain_plugin` | Secret-less pure protocol `Connector` adapters receiving ephemeral `MaskedSecret` strictly from `CompanyGateway`; pure declarative `Domain` packs (`schema_pack`, `actions`, `skills`, `event_topics`, `projections`) with zero RBAC, zero LLM loops, and zero schedulers. Specialized domain execution engines (such as an isolated external trading engine for the opt-in `trading` plugin) run strictly in the **External Zone** as separate processes/containers behind `Connector` + Boundary A/B/C idempotency with zero imports or host coupling inside Core Company OS. |

---

## 6. Five Pluggable Infrastructure Ports (Normative Interfaces)

All infrastructure implementations reside under `src/sourdough/runtime/` (plus `company/vault.py` and `foundation/storage/`) behind narrow Python `Protocol` contracts. Core business modules in `company/` MUST NOT import sandbox, Git-host, or cloud SDKs directly.

### 6.1 Port Portability Matrix

| Port | Local Base (`Docker Compose`) | AWS EKS (`Kubernetes`) | Cloudflare (`Workers + Containers`) |
|---|---|---|---|
| **Port 1: `SandboxRuntime`** | `OpenShell` (Docker driver) or `Docker` (restricted socket proxy + `internal: true` network) | `OpenShell` (Kubernetes driver) or Kubernetes Agent Sandbox CRD + `gVisor`/`Kata` + `Cilium` L7 Policy | Managed Cloud OCI Containers / Sandbox SDK (`no-stdin` exec) |
| **Port 2: `RepoStore`** | `GitHubRepoStore` (`githubkit`; opt-in `LocalGitRepoStore` for offline deployments) | `GitHubRepoStore` or `GenericGitRepoStore` (GitLab / Forgejo / Gitea) | `GitHubRepoStore` or Cloud Git-Compatible Artifact Store |
| **Port 3: `Control Plane Proxy`** | Plane 1 ASGI (`Starlette` + `mcp` + `uvicorn` + `httpx`) | Plane 1 ASGI Pod + HTTPS/mTLS Ingress + L7 Policy | Edge Worker / Durable Object implementing the identical HTTP/MCP/LLM/Git Proxy contract |
| **Port 4: `StateStore`** | `SQLAlchemy 2.0 Core + Alembic` -> `SQLite` (WAL, `BEGIN IMMEDIATE`) or `--profile postgres` | Identical `SQLAlchemy 2.0 Core + Alembic` -> `PostgreSQL` (Amazon RDS / Aurora) | Swappable `StateStore` adapter -> Durable Object SQLite (or Hyperdrive + PostgreSQL) |
| **Port 5: `SecretStore`** | `FileSecretStore` (`/run/secrets/*`) / `EnvSecretStore` / Scoped `KeychainSecretStore` | AWS Secrets Manager + External Secrets Operator / IRSA (`/run/secrets/*` mount, zero code change) | Cloud Worker Secrets / Secrets Store adapter |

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
    writable_paths: tuple[str, ...] = ("/desk", "/workspace", "/tmp")
    read_only_paths: tuple[str, ...] = ("/usr", "/lib", "/etc")
    allow_network: bool = False  # Default-deny egress
    allowed_endpoints: tuple[NetworkEndpointRule, ...] = ()
    limits: SandboxResourceLimits = SandboxResourceLimits()
    frozen: bool = True

@dataclass(frozen=True)
class RepoMountSpec:
    """Proxy-mediated Git synchronization descriptor (MUST NOT carry host paths or upstream secrets)."""
    mount_path: str                # "/desk" | "/workspace"
    repo_id: str
    proxy_url: str                 # "{advertised_url}/v1/git/{desk|workspace}.git" (authenticated via ShiftToken)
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
- `REQ-SBX-03`: `OpenShellSandboxRuntime` MUST connect via the official `openshell` gRPC SDK, scope sandboxes to the configured workspace (`sourdough.instance_id`, `sourdough.company_id`, `sourdough.agent_id`, `sourdough.policy_sha` labels), map `SandboxPolicy` to typed Protobuf `SandboxPolicy` (`FilesystemPolicy`, `LandlockPolicy`, non-root `ProcessPolicy`, default-deny `NetworkPolicyRule`), and await `wait_deleted(expected_sandbox_id=...)` before replacing a policy-divergent sandbox.
- `REQ-SBX-04`: `DockerSandboxRuntime` MUST connect through a restricted Docker socket proxy (limiting operations strictly to container/network/image lifecycle with `PRIVILEGED=0` and host bind mounts disabled; never mounting raw `/var/run/docker.sock` directly into Plane 1), attach Plane 2 containers exclusively to an `internal: true` network with Plane 1 as the sole reachable gateway, and enforce `read_only=True`, `cap_drop=["ALL"]`, `security_opt=["no-new-privileges:true"]`, `pids_limit`, `mem_limit`, `nano_cpus`, bounded `/tmp` `tmpfs`, and `sourdough.instance_id` labels using `deploy/agent-sandbox.Dockerfile`.
- `REQ-SBX-05`: `ExecHandle.kill()` MUST terminate the remote sandbox process group, not merely cancel local wait loops.

### 6.3 Port 2: `RepoStore` (`src/sourdough/runtime/repos/`)

**Interface Methods:** `is_available`, `ensure_repo`, `resolve_upstream_auth`, `list_files`, `read_file`, `log`, `diff`, `rollback`, `publish_change`.

**Normative Requirements:**
- `REQ-REPO-01`: `RepoStore` contracts MUST NOT assume shared Control-Plane-to-Execution-Plane local directories and MUST NOT pass upstream Git credentials (`PAT`, GitHub App installation tokens, or SSH keys) into Plane 2.
- `REQ-REPO-02`: `GitHubRepoStore` (default backend via `githubkit`) MUST resolve credentials exclusively from Plane 1 `SecretStore`, preferring `AppInstallationAuthStrategy` for single-repository short-lived upstream tokens (`<= 15m`) while keeping PAT deployments equally isolated inside Plane 1. Default `/desk` layout MUST be `repo_per_agent` (`<org>/<prefix>-desk-{agent_id}` private repository); `branch_per_agent` MAY be selected via `config.json`.
- `REQ-REPO-03`: Plane 2 Git clients MUST point `origin` exclusively to Plane 1's Git Proxy (Git Smart HTTP) (`{advertised_url}/v1/git/{desk|workspace}.git`) and authenticate strictly with the active `Bearer ShiftToken` via ephemeral per-invocation env (`GIT_TERMINAL_PROMPT=0`, `GIT_CONFIG_COUNT=1`, `GIT_CONFIG_KEY_0=http.<origin>.extraheader`, `GIT_CONFIG_VALUE_0=AUTHORIZATION: Bearer <shift_token>`) or a helper reading `SOURDOUGH_SHIFT_TOKEN`. Tokens MUST NEVER persist in `.git/config` or command `argv`.
- `REQ-REPO-04`: Empty repositories (`git ls-remote --heads` empty) MUST bootstrap `main` deterministically with projected `AGENTS.md`, `skills/`, and empty `MEMORY.md`.
- `REQ-REPO-05`: On non-fast-forward `/desk` push rejection, `git_sync.py` MUST fetch and attempt `git rebase origin/<branch>`. On merge conflict, it MUST abort the rebase, MUST NOT invoke `git push --force`, MUST push the shift commit to `conflict/{agent_id}/{run_id}`, and MUST emit `desk:sync_conflict`.
- `REQ-REPO-06`: Plane 1's Git Proxy (Git Smart HTTP) (`/v1/git/*`) MUST inspect Git pkt-line ref-update advertisements on `git-receive-pack` prior to forwarding upstream: rejecting `--force`/non-fast-forward updates on protected refs, rejecting any push to `/workspace` `main` (permitting solely `agent/{agent_id}/*`), enforcing `access="ro"` mounts (`git-receive-pack` denied `403`), and blocking all Git operations immediately (`HTTP 401`) upon `ShiftToken` revocation, `Pause`, or stale `fencing_token`.

### 6.4 Port 3: Control Plane Proxy (`src/sourdough/runtime/gateway_http.py`, `codemode.py`, `git_proxy.py`, `tokens.py`)

A single `Starlette` + `mcp` + `uvicorn` ASGI server per deployed instance consolidates **100%** of Plane 2 callbacks behind one port, one L7 egress rule, and one authenticator:

| Route | Protocol | Normative Semantics |
|---|---|---|
| `GET /v1/gateway/capabilities?q=&domain=&limit=20` | Code Mode Discovery | Returns compact action names, single-line summaries, and hints filtered strictly to the caller's authorized `CapabilityCatalog`. |
| `GET /v1/gateway/describe/{action}` | Code Mode Inspection | Returns full input JSON Schema plus generated Python and TypeScript call signatures for one authorized action; returns `403` for unauthorized actions. |
| `GET /v1/gateway/sdk/{python\|typescript}` | Code Mode Stubs | Generates typed `.pyi` / `.d.ts` stubs scoped strictly to authorized actions, cached by `capability_digest`. |
| `POST /v1/gateway/call` | Code Mode RPC | Executes `{"action", "args", "call_id", "idempotency_key"}` through `CompanyGateway.call()`'s 5-stage pipeline. |
| `POST /mcp` | Streamable HTTP MCP (`mcp` SDK) | Authenticated via `TokenVerifier`. `exposure="codemode"` (default) exposes 3 fixed tools (`gateway__search_actions`, `gateway__describe_action`, `gateway__call_action`); `exposure="direct"` exposes individual authorized actions. |
| `POST /v1/llm/{provider}/*` | Per-Provider Transparent LLM Reverse Proxy (`httpx`) | Transparently forwards native provider API payloads and SSE streams without cross-provider format translation (preserving provider-native features), supporting subscription OAuth CLI credentials (default) and API keys / external LLM gateways (opt-in via `config.json` upstream URL & `SecretStore` ref). Enforces `ShiftToken`, `Pause`, and `fencing_token` prior to upstream dispatch and records usage telemetry to `Ledger`. |
| `GET\|POST /v1/git/{desk\|workspace}.git/*` | Git Proxy (Git Smart HTTP) (`info/refs`, `git-upload-pack`, `git-receive-pack`) | Verifies `ShiftToken`, `fencing_token`, `Pause`, mount `access` (`ro`/`rw`), and ref/branch policy before streaming upstream to `RepoStore` with Plane 1 `SecretStore` credentials (or serving `LocalGitRepoStore` directly). |

**Normative Requirements:**
- `REQ-GW-01` (**CLI-First Execution & SDK Staging**): Primary execution adapters MUST run unmodified frontier coding agent CLIs inside Plane 2 (`codex_cli`, `claude_cli`, `gemini_cli`) rather than re-implementing custom tool loops or custom context compaction in Sourdough, staging `/sdk/sourdough_client.py` (stdlib-only, reading strictly `SOURDOUGH_GATEWAY_URL` and `SOURDOUGH_SHIFT_TOKEN`) and `/sdk/capabilities.pyi` inside the sandbox.
- `REQ-GW-02` (**Optional Lightweight API Adapter**): Opt-in lightweight API execution adapters MAY wrap a minimal external agent core when CLI execution is not selected, exposing at most 3 fixed Code Mode tools (`gateway_search_actions`, `gateway_describe_action`, `sandbox_execute_python`) when `codemode_enabled=true`. `sandbox_execute_python` MUST execute inside `SandboxRuntime` (`["python3", "-I", "/tmp/run_<call_id>.py"]`) and bound returned stdout/stderr to `<= 16_384` bytes (head+tail truncation), persisting untruncated output strictly to `AgentStateDir/logs/<run_id>/`.
- `REQ-GW-03`: `ShiftTokenRegistry` MUST mint 256-bit CSPRNG Bearer tokens (`secrets.token_urlsafe(32)`), store ONLY SHA-256 digests in memory bound to `(instance_id, company_id, agent_id, run_id, fencing_token, expires_at_ns)`, verify via `hmac.compare_digest`, and revoke synchronously on shift completion, timeout, `Pause`, or retirement.
- `REQ-GW-04`: `GatewayConfig` MUST separate listener binding (`bind_host`, `bind_port`) from sandbox callback addressing (`advertised_url`). Startup MUST fail closed if `advertised_url` uses plaintext `http://` for any host outside local container-gateway addresses (`localhost`, `127.0.0.1`, `control-plane`, `host.docker.internal`, `host.openshell.internal`).
- `REQ-GW-05` (**Transparent Per-Provider LLM Proxy & Sentinel Substitution**): Plane 2 MUST NEVER receive raw subscription OAuth refresh tokens or provider API keys; CLIs inside Plane 2 authenticate to `/v1/llm/{provider}/*` using only the ephemeral sentinel `ShiftToken`, and Plane 1 substitutes the provider's active credential from `SecretStore` strictly outside Plane 2 without translating provider wire formats.

### 6.5 Port 4: `StateStore` (`src/sourdough/foundation/storage/`)
- `REQ-STATE-01` (**Port Isolation & Standard `SQLAlchemy 2.0 Core + Alembic` Backend**): All authoritative persistence MUST sit behind a narrow `StateStore` Port Protocol so Core Company OS modules remain completely database-agnostic across local SQLite, cloud PostgreSQL (AWS RDS/Aurora, Neon, Cloud SQL), and swappable cloud actor stores (e.g., Cloudflare Durable Object SQLite). The standard Python implementation MUST use **`SQLAlchemy 2.0 Core`** (explicit typed tables and SQL expressions, zero ORM lazy-loading magic) paired with **`Alembic`** versioned migrations. Single-writer SQLite instances MUST acquire exclusive `flock` (`<SOURDOUGH_DATA_DIR>/run/writer.lock`) and enforce `PRAGMA busy_timeout`, `PRAGMA journal_mode=WAL`, `PRAGMA synchronous=FULL`, `PRAGMA foreign_keys=ON`, `PRAGMA trusted_schema=OFF`, `STRICT` tables, and explicit `BEGIN IMMEDIATE` transactions.
- `REQ-STATE-02` (**Strict Import Boundary Guardrail**): Packages `src/sourdough/company/`, `src/sourdough/runtime/`, and `src/sourdough/agent/` MUST NOT import `sqlite3` or `sqlalchemy` directly or read database files outside `foundation/storage/` (enforced automatically by CI architecture tests).
- `REQ-STATE-03`: Write transactions MUST NOT remain open across model inference, sandbox execution, remote Git I/O, or external connector calls.

### 6.6 Port 5: `SecretStore` (`src/sourdough/company/vault.py`)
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

---

## 7. `RuntimeConfig` (`<SOURDOUGH_DATA_DIR>/config.json`) Specification

All non-secret runtime settings are validated by Pydantic v2 (`extra="forbid"`):

```json
{
  "instance_id": "sourdough-main",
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
    "workspace": {
      "backend": "github",
      "org": "",
      "repo": "",
      "remote_url": "",
      "default_branch": "main",
      "publish_mode": "pr",
      "auth_secret_ref": "file:github_token"
    },
    "desk": {
      "backend": "github",
      "org": "",
      "repo_pattern": "{company_id}-desk-{agent_id}",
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
  "gateway": {
    "bind_host": "0.0.0.0",
    "bind_port": 8000,
    "advertised_url": "http://control-plane:8000",
    "codemode_enabled": true,
    "mcp_exposure": "codemode",
    "shift_token_ttl_seconds": 900
  },
  "runtime_defaults": {
    "max_parallel_agents": 4,
    "default_provider": "openai_codex",
    "default_model": "gpt-6.2-sol",
    "default_adapter": "codex_cli",
    "agent_daily_inference_quota_minor": 5000,
    "company_daily_inference_quota_minor": 20000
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

## 8. Single-Writer `/desk`, Derived Search Index, Consolidation & `/workspace`

- **Single-Writer Authority (`REQ-DESK-01`):** Remote `RepoStore` `commit_sha` is the sole authoritative version of `/desk`. During a shift, only the Execution Plane sandbox mutates `/desk`. Control Plane deterministically projects `AGENTS.md` and `skills/**` before execution and discards any agent edits to those projected paths prior to commit during `sync_back`.
- **Physical Harness State Separation (`REQ-DESK-02`):** JSONL session transcripts, offloaded execution logs, consolidation cursors, and locks MUST reside strictly in `<SOURDOUGH_DATA_DIR>/state/agents/<agent_id>/` (`AgentStateDir`) and MUST NEVER be mounted into a sandbox. Legacy `<desk_root>/.harness/` directories MUST migrate losslessly on startup.
- **Derived Search Index (`REQ-DESK-03`):** `MemoryIndex` (SQLite FTS5) MUST track `(agent_id, indexed_commit_sha)` and rebuild/update strictly post-`sync_back` from the committed Git tree.
- **Asynchronous Memory Consolidation (`REQ-DESK-04`):** Scheduled `system:dream_due` consolidation MUST execute as a standard shift through `SandboxRuntime` + `RepoStore`, staging redacted session summaries read-only under `/tmp/dream_input/` via `write_file()` and committing updates via standard Git (`RepoStore.rollback(target_sha)` replaces `.harness/versions/` copy snapshots).
- **Shared `/workspace` Collaboration (`REQ-WS-01`):** Shared company repositories mount at `/workspace` with canonical employee Git authorship (`{display_name} <{agent_id}@{company_id}.sourdough>`). Agents push exclusively to feature branches (`agent/{agent_id}/{slug}`); `main` promotion flows strictly through Gateway-authorized `workspace.publish` (PR creation or verified merge + `workspace:published` event).

---

## 9. Deterministic Shift Execution Lifecycle & Recovery Semantics

### 9.1 Formal State Machine

```mermaid
stateDiagram-v2
  [*] --> QUEUED: EventBus routes due event
  QUEUED --> CLAIMED: Atomic Work Lease + fencing_token++
  CLAIMED --> PROVISIONING: Snapshot config + Mint ShiftToken + acquire(SandboxSpec)
  PROVISIONING --> SYNCING: Git clone/fetch /desk & /workspace via /v1/git/* + stage AGENTS.md, skills/, /sdk, /tmp/prompt.md
  SYNCING --> EXECUTING: start_exec(ExecRequest) -> ExecHandle
  EXECUTING --> COMMITTING: Turn exits normally -> sync_back() (commit & push or conflict branch)
  EXECUTING --> INTERRUPTED: Pause / Retirement / Timeout -> Revoke ShiftToken -> ExecHandle.kill()
  PROVISIONING --> FAILED: Fail-closed runtime error / timeout
  SYNCING --> FAILED: Unrecoverable repo auth/transport error
  COMMITTING --> SETTLING: Revoke ShiftToken (finally) + cleanup /tmp/prompt.md
  INTERRUPTED --> SETTLING: Revoke ShiftToken (finally) + cleanup /tmp/prompt.md
  FAILED --> SETTLING: Revoke ShiftToken (finally)
  SETTLING --> COMPLETED: Persist JSONL session + update FTS5 + settle Ledger + complete lease
  SETTLING --> WAITING: Yield waiting on approval:decided (release running slot)
  SETTLING --> QUEUED: Transient retry / Pause requeue (backoff)
```

### 9.2 Failure, Fencing & Startup Reconciliation Matrix

| Failure / Threat Scenario | Owning Boundary | Normative Recovery Contract |
|---|---|---|
| Unauthorized read of `company.sqlite`, `SecretStore`, `AgentStateDir`, or peer `/desk` | `SandboxRuntime` | Blocked at kernel/container filesystem boundary (`ENOENT`/`EACCES`). |
| Unauthorized outbound network connection | `SandboxRuntime` | Blocked by default-deny L7 egress policy (strictly one allowlisted endpoint: Plane 1's `advertised_url` Ingress). |
| Memory, PID, or scratch disk exhaustion | `SandboxRuntime` | Terminated deterministically by kernel cgroups and bounded `tmpfs`. |
| Mid-shift `Pause`, retirement, or deadline expiration | `ShiftTokenRegistry` + `ExecHandle` | Synchronous `ShiftToken` revocation (immediate HTTP `401`) followed by `ExecHandle.kill()` and `finally` scratch cleanup. |
| Control Plane crash & restart mid-shift | `Control Plane` + `SandboxRuntime` | (1) Empty in-memory `ShiftTokenRegistry` invalidates 100% of pre-crash tokens; (2) `reclaim_expired_runs()` increments `fencing_token` and requeues; (3) `reconcile_instance(instance_id)` cancels orphaned execs and deletes leaked ephemeral sandboxes strictly within this instance's scope. |
| Stale container or snapshot replaying old token | `ShiftTokenRegistry` + `CompanyGateway` | Rejected immediately (`401` revoked/unknown token or `run_fenced` obsolete `fencing_token`). |
| `acquire()` timeout or dropped gRPC channel | `OpenShellSandboxRuntime` | Idempotent `request_id` + deterministic sandbox name; retry inspects `get_session` prior to recreation and awaits `wait_deleted(expected_sandbox_id=...)` on replacement. |
| Restricted/untrusted shift audience | `SandboxSpec` | Configure `RepoMountSpec.access = "ro"` or omit `/desk` mount rather than applying userspace regex redaction. |

---

## 10. Falsifiable Qualification Matrix & Phased Delivery

Design conformance is proven only by objective execution evidence:

| Phase | Deliverable Scope | Mandatory Verification Oracle |
|---|---|---|
| **Phase 1: Core 5-Port Runtime & Packaging** *(Zero Client UI edits)* | Hash-locked dependencies (`mcp`, `uvicorn`, `httpx`, `sqlalchemy`, `alembic`, extras `openshell`, `docker`, `github`, `postgres`); one-command `deploy/` OCI & two-network Compose packaging (with restricted Docker socket proxy and opt-in `--profile postgres`); `RuntimeConfig` + `config.get`/`config.patch`; `StateStore` Port (`SQLAlchemy 2.0 Core + Alembic`, 16 Core tables); `SecretStore` (`/run/secrets`, Env, Scoped Keychain); `SandboxRuntime` (`OpenShell` default, `Docker` fallback, fail-closed); `RepoStore` (`GitHub` default, `git_sync.py`, opt-in `LocalGit`); Control Plane Proxy (Code Mode + MCP + per-provider transparent LLM Proxy + Git Proxy + `ShiftTokenRegistry`); CLI-first adapters (`codex_cli`, `claude_cli`, `gemini_cli`); `AgentStateDir` + Derived `MemoryIndex` + Consolidation Shift + `Startup Reconciliation`; CI import-boundary tests & Port Contract Test Suites. | Deterministic offline CI suite (`$0` via `tests/fakes/` and `tests/contracts/`): verifies `REQ-SBX-01..05`, `REQ-REPO-01..06`, `REQ-GW-01..05`, `REQ-STATE-01..03`, `REQ-SEC-01..02`, `REQ-CFG-01..05`, `REQ-DESK-01..04`, zero cross-layer import violations, 10-step recovery, and concurrent multi-instance isolation. |
| **Phase 2: Live Isolated Canaries & Shared `/workspace`** | Shared `/workspace` multi-agent branch collaboration, `workspace.publish`, `team.situation`. | Live canary execution deploying two co-located instances via `deploy/docker-compose.yml` against real `OpenShell` sandboxes: proves host DB denial, cross-instance & peer `/desk` denial, unauthorized L7 egress denial, cgroup enforcement, Code Mode + remote GitHub sync, and non-interference on sibling teardown. |
| **Phase 3: Optional Board Client UI** | Schema-driven `SettingsView` consuming `config.get`/`config.patch` and read-only Desk/Workspace Explorer consuming `RepoStore` APIs. | Frontend Vitest suite + live API contract tests confirming Data/Link state separation and CAS conflict handling. |
| **Phase 4: Cluster & Cloud IaC Packs** | Kubernetes Helm/manifests (`deploy/cloud/k8s/`) and Edge/Durable-Actor manifests (`deploy/cloud/edge/`). | Deployment qualification proving identical 5-port runtime behavior with zero business-logic changes. |
