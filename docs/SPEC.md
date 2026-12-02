# Sourdough System Architecture Specification (`SPEC.md`)

Document Class: **Normative Architecture Specification (v2)** · Conventions: RFC 2119 (`MUST`, `MUST NOT`, `SHALL`, `SHOULD`, `MAY`) · [Product Intent](intent.md) · [Documentation Index](README.md) · [Architecture Overview](architecture.md) · [Implementation Architecture](engineering/implementation-architecture.md) · [Glossary](glossary.md)

---

## 1. Scope, Objectives & Normative Conventions

### 1.1 System Objective
Sourdough is an autonomous operating system for an AI-staffed organization. The system MUST maintain durable institutional identity, authority boundaries, financial accounting, shared asset custody, and verifiable external obligations independently of any interactive client, model session, host process, or ephemeral compute container.

### 1.2 Terminology Stratification
To prevent conceptual leakage between business semantics and infrastructure mechanisms, all specifications, code interfaces, and wire schemas MUST observe a two-tier vocabulary boundary:

- **Domain Layer Vocabulary (Organizational Semantics):** `Company`, `Board`, `Principal`, `Employee (Agent)`, `Role`, `Grant`, `Pause`, `Desk`, `Workspace`, `Shift`, `Inbox`, `Channel`, `Message`, `Approval`, `Artifact`, `Ledger`, `Charter`, `Domain`.
- **Systems & Infrastructure Vocabulary (Execution Mechanisms):** `Control Plane`, `Orchestration Plane`, `Execution Plane`, `Repository Plane`, `Single-Writer Actor`, `Immutable OCI Artifact`, `Externalized Configuration`, `Zero Ambient Host State`, `Multi-Instance Isolation`, `Environment Parity`, `SandboxRuntime`, `RepoStore`, `StateStore`, `SecretStore`, `Capability Gateway`, `Unified ASGI Ingress`, `Progressive Capability Discovery`, `Programmatic Tool Invocation (Code Mode)`, `Streamable HTTP MCP`, `CQRS Derived Read-Model`, `Ephemeral Scoped Bearer Token`, `Monotonic Fencing Token`, `Work Lease`, `Transactional Outbox`, `Compare-And-Swap (CAS)`, `RFC 7396 Merge Patch`, `L7 Egress Policy`, `Startup Reconciliation`, `Fail-Closed`.

---

## 2. Architectural Decision Records (ADRs)

Every structural boundary in this specification derives from explicit operational requirements, failure forces, and accepted trade-offs.

### ADR-01: Single-Writer ACID Control Plane vs. Microservice Decomposition
- **Objective:** Guarantee linearizable authority enforcement, exact budget/capital accounting, and duplicate-free external effect admission under concurrent employee shifts.
- **Forces & Rejected Alternatives:** Decomposing identity, RBAC, pause holds, ledger reservations, inbox leasing, and external outbox recording into separate network services introduces distributed consensus overhead, partial-failure sagas, and split-brain races between policy evaluation and effect admission. Conversely, embedding untrusted agent code in the same process exposes the database and secret store to memory and filesystem compromise.
- **Decision:** Keep all authoritative Company OS state transitions inside **Plane 1 (`Control Plane`)** as a single-writer ACID modular monolith (`1 deployed instance = 1 Single-Writer Actor`). Keep **Plane 2 (`Orchestration Plane`)** logically decoupled behind DB-free contracts (embedded async worker pool by default; extractable into stateless worker processes when horizontal orchestration throughput requires it). Place all untrusted workload execution strictly across a network boundary in **Plane 3 (`Execution Plane`)**.
- **Consequences & Trade-Offs:**
  - *Gained:* Single-transaction atomicity (`BEGIN IMMEDIATE`) across Pause, single-Grant RBAC, cash/budget reservation, transactional outbox write, and event emission; 1:1 structural parity with single-threaded durable actors in distributed cloud deployments.
  - *Accepted Trade-Off:* Write throughput for a single company is bounded by one serialized writer; horizontal scaling across companies scales linearly via independent instances.

### ADR-02: Immutable OCI Packaging & Externalized Binding vs. Application Environment Modes
- **Objective:** Enable reproducible deployment across single-host workstations, dedicated servers, and cloud clusters—including concurrent co-location of independent instances on one host—with strict **environment parity**.
- **Forces & Rejected Alternatives:** Embedding deployment environment enums or hardcoded user-home paths (`~/Library/Application Support/...`, global Unix sockets, global Keychain service names) couples application code to host topology, creates configuration drift between local and clustered execution, and risks cross-instance state or credential contamination.
- **Decision:** Package Sourdough as immutable OCI artifacts (`deploy/control-plane.Dockerfile`, `deploy/agent-sandbox.Dockerfile`) and declarative deployment manifests (`deploy/docker-compose.yml` and cluster IaC). Externalize all instance state behind explicit deploy-time bindings (`SOURDOUGH_DATA_DIR`, mounted `config.json`, `SecretStore` binding, ingress route/port, repository targets, and `instance_id` / sandbox workspace). Enforce **zero ambient host state**.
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

### ADR-04: Remote-First Git `RepoStore` & CQRS Derived FTS5 Read-Model vs. Shared Host Filesystems
- **Objective:** Provide durable version history, auditable authorship attribution, multi-agent collaboration, and compute-location independence for `/desk` and `/workspace` without shared host mounts.
- **Forces & Rejected Alternatives:** Mounting Control Plane host directories into sandboxes breaks separate-server and cloud portability. Simultaneously permitting Control Plane tool mutations (`desk.write`) and sandbox filesystem mutations against separate copies introduces split-brain write conflicts. Headless automated Git workflows that abort on merge conflicts permanently stall unattended agents.
- **Decision:** Designate remote Git hosting behind `RepoStore` (**Port 2**, standard default: **`GitHubRepoStore`** via `githubkit`) as the **Single Source of Truth** for `/desk` and `/workspace`, with zero host-path fields in `RepoMountSpec`. Enforce a **Single-Writer** rule during each shift (only the Execution Plane mutates `/desk`; Control Plane retains authoritative ownership over projected `AGENTS.md` and `skills/**`). Demote SQLite FTS5 (`MemoryIndex`) to a pure **CQRS Derived Read-Model** keyed by `(agent_id, indexed_commit_sha)` and updated strictly post-`sync_back`. Inject ephemeral Git credentials exclusively via process environment variables (`GIT_CONFIG_*`), bootstrap empty repositories automatically, and resolve headless non-fast-forward conflicts non-destructively by pushing to `conflict/{agent_id}/{run_id}` without `--force`.
- **Consequences & Trade-Offs:**
  - *Gained:* Zero split-brain writes, zero shared disk between Control Plane and Execution Plane, native PR/review/CI workflows on `/workspace`, zero-migration compute portability, and guaranteed unattended liveness under Git conflicts.
  - *Accepted Trade-Off:* Shifts incur bounded Git fetch/push network latency and require short-lived repository tokens (mitigated via persistent sandbox reuse and incremental fetches).

### ADR-05: Unified ASGI Ingress with Progressive Discovery (Code Mode) & Streamable HTTP MCP
- **Objective:** Scale safely from dozens to hundreds of company and domain capabilities without O(N) prompt-token overhead, multi-turn serialization latency, intermediate payload contamination, or multiple ingress ports.
- **Forces & Rejected Alternatives:** Serializing full JSON schemas for every authorized action into every model turn inflates context cost linearly with capability count and degrades tool selection precision. Returning large intermediate API/query payloads directly into model context consumes context budgets and forces unnecessary inference round-trips. Exposing separate host Unix sockets, MCP bridges, and loopback LLM relays multiplies network surfaces and fails across separate-server boundaries.
- **Decision:** Consolidate all Execution-Plane-to-Control-Plane traffic onto **one authenticated ASGI server** (`Starlette` + `mcp` + `uvicorn`, **Port 3**) per deployed instance, serving: (1) **Code Mode RPC** (`/v1/gateway/{capabilities,describe,sdk,call}`) for progressive discovery and programmatic execution inside `SandboxRuntime`, (2) **Streamable HTTP MCP** (`/mcp`, defaulting to 3-tool `codemode` exposure with opt-in `direct` exposure), and (3) **LLM Inference Proxy** (`/v1/llm/*`). Authenticate every route with an in-memory, constant-time verified **256-bit Ephemeral Scoped Bearer Token** (`ShiftTokenRegistry`, stored as SHA-256 digests). Separate listener binding (`bind_host`, `bind_port`) from sandbox callback addressing (`advertised_url`), enforcing `https://` fail-closed for non-local hosts.
- **Consequences & Trade-Offs:**
  - *Gained:* Constant O(1) baseline tool context footprint (~1,000 tokens), single L7 egress allowlist rule per instance, unified token revocation on Pause/timeout/restart, and zero vendor secrets inside the Execution Plane.
  - *Accepted Trade-Off:* Adds core runtime dependencies (`mcp`, `starlette`, `uvicorn`, `pydantic`), governed strictly by hash-locked CI supply-chain verification (`requirements-dev.lock`).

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

## 3. Distributed Four-Plane System Topology

```mermaid
flowchart TB
  subgraph STACK["Deployable Runtime Instance (Immutable OCI Packaging · Zero Ambient Host State)"]
    subgraph P1["Plane 1: Control Plane (sourdough-server — Single-Writer ACID Actor)"]
      CORE["Core Company OS (16 STRICT Tables + Opt-In Domain Packs)\nIdentity · RBAC · Pause · Outbox · Actor Inbox · Timers · Event Bus · Interactions · Ledger"]
      STATE["Port 4: StateStore\nSQLite WAL/STRICT (/data/company.sqlite) | Durable Actor SQLite | PostgreSQL"]
      SECRETS["Port 5: SecretStore\nFileSecretStore (/run/secrets/*) | EnvSecretStore | Scoped Keychain | Cloud KMS"]
      CFG["RuntimeConfig (/data/config.json)\nPydantic v2 · base_hash CAS · RFC 7396 · replace_paths · SecretRef"]
      ASTATE["AgentStateDir (/data/state/agents/<agent_id>/)\nCanonical JSONL Sessions · Offloaded Logs · Consolidation Cursor (Never Mounted in Plane 3)"]
      FTS["CQRS Derived Read-Model: MemoryIndex (FTS5)\nKeyed by (agent_id, indexed_commit_sha) · Updated Post-sync_back"]
      INGRESS["Port 3: Unified ASGI Ingress (Single Port :8000 -> Operator-Bound Port/Ingress)\n• /v1/gateway/{capabilities,describe,sdk,call}  [Code Mode RPC]\n• /mcp                                          [Streamable HTTP MCP: codemode | direct]\n• /v1/llm/*                                     [LLM Inference Proxy]\nAuth: In-Memory ShiftTokenRegistry (CSPRNG 256-bit, SHA-256 Digest, Constant-Time Verify)"]
      CORE --- STATE
      CORE --- SECRETS
      CORE --- CFG
      CORE --- ASTATE
      CORE --- FTS
      CORE --- INGRESS
    end

    subgraph P2["Plane 2: Orchestration Plane (Embedded Async Pool · Extractable Stateless Worker)"]
      WORKER["CompanyDispatcher + AgentRunner\nZero SQLite Imports in Runner · Zero Host-Path Dependencies"]
    end

    subgraph P3["Plane 3: Execution Plane — Network-Isolated Sandbox Server (Port 1: SandboxRuntime)"]
      RT["OpenShellSandboxRuntime (Default: gRPC/Protobuf, Scoped Workspace)\nDockerSandboxRuntime (OCI Fallback) | Cloud Sandbox Backends"]
      subgraph BOX["Isolated OCI Sandbox (sourdough-agent)"]
        DESK["/desk (Git Working Tree — Single Writer During Shift)"]
        WS["/workspace (Shared Company Git Checkout — Feature Branches Only)"]
        SDK["/sdk (sourdough_client.py + capabilities.pyi)"]
        AGENT["Employee Workload (CLI / Code-Mode Executor)"]
        AGENT --- DESK
        AGENT --- WS
        AGENT --- SDK
      end
      RT --- BOX
    end
  end

  subgraph P4["Plane 4: Repository Plane (Port 2: Remote-First RepoStore)"]
    REPO["GitHubRepoStore (Standard Default via githubkit)\nSwappable: GenericGit | Cloud Artifact Git | Opt-In LocalGit"]
  end

  EXT["External Services (Connectors & Domain Venues)"]

  CORE <-->|"Work Lease · Ephemeral Token Lifecycle · Settlement"| P2
  P2 -->|"Control RPC (gRPC / OCI API / Cloud HTTP)"| RT
  AGENT -->|"HTTP/HTTPS + Bearer ShiftToken to advertised_url ONLY\n(Single L7 Allowlisted Egress Endpoint)"| INGRESS
  BOX -.->|"git fetch / commit / push\n(Ephemeral Env-Only GIT_CONFIG_* Auth)"| REPO
  P1 -.->|"Remote Read/Log/Diff & Gateway-Gated PR Publish"| REPO
  CORE -->|"Authorized MaskedSecret-Injected Connector Calls"| EXT
```

---

## 4. Packaging, Storage Layout & Multi-Instance Isolation

### 4.1 Immutable Deployment Artifacts (`deploy/`)
- `deploy/control-plane.Dockerfile` builds the immutable `sourdough-server` OCI image (Plane 1 + embedded Plane 2).
- `deploy/agent-sandbox.Dockerfile` builds the immutable `sourdough-agent` OCI image (Plane 3 portable workload container shared across `OpenShell`, `Docker`, Kubernetes, and managed cloud container runtimes).
- `deploy/docker-compose.yml` and `deploy/.env.example` provide declarative single-host stack orchestration wiring persistent data volume, secret mounts, isolated bridge network, ingress port mapping, and sandbox runtime connectivity.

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
| 1 | **Identity & Policy** | `principal`, `role`, `grant`, `pause` | Monotonic `next_fencing_token` per principal; single-Grant RBAC evaluation (`zero cross-grant splicing`); optional JIT `expires_at_ns` and live `revoked_at_ns`; unconditional fail-closed `company:all` and scoped `Pause`. |
| 2 | **Capability Gateway** | `gateway_call` | Sole 5-stage admission choke point: (1) Principal authentication, run fencing & `(company_id, call_id)` idempotency; (2) Fail-closed `Pause`; (3) Default-deny single-Grant RBAC; (4) Secret scrubbing & budget verification; (5) Atomic local Core/Domain commit or Boundary A/B/C transactional outbox dispatch. |
| 3 | **Actor Inbox** | `inbox` | Strictly one inbound mailbox per employee (`FK(company_id, event_id)`, `UNIQUE(company_id, agent_id, event_id)`, partial unique index on `state = 'running'`). Atomic co-claiming of up to `max_batch_size` sibling due events under one `(run_id, fencing_token, lease_expires_at_ns)`. |
| 4 | **Timer & Event Bus** | `timer`, `event`, `subscription` | Pure Event-first wake pipeline: one-shot `follow_up` and recurring `schedule` timers (with automatic Pause catch-up coalescing) publish `timer:due` to the append-only `event` log. `EventBus.route()` advances one `principal.last_event_seq` offset per agent, enforces anti-self-wake and `loop_depth < 6`, and routes `target_ids` or authorized stateless `subscription` matches (bare `*` prohibited) into `inbox`. |
| 5 | **Interaction** | `channel`, `message`, `approval`, `artifact` | Unified `Message` stream (`channel.post` -> `message:posted`; DM auto-addressing & `@mention` extraction); governance-only `Approval` (`permission` JIT Grant + `board_approval` with `deferred_action`/`deferred_args` and `request_payload` echo on `approval:decided`); Copy-on-Publish `Artifact` with `owner_epoch` CAS transfer. |
| 6 | **Ledger** | `journal` | Double-entry balanced accounting (`SUM(amount_minor) = 0` per `tx_id`) for inference spend, connector fees, capital, and settlements. |
| 7 | **External Plugin** | `connector`, `domain_plugin` | Secret-less pure protocol `Connector` adapters receiving ephemeral `MaskedSecret` strictly from `CompanyGateway`; pure declarative `Domain` packs (`schema_pack`, `actions`, `skills`, `event_topics`, `projections`) with zero RBAC, zero LLM loops, and zero schedulers. |

---

## 6. Five Pluggable Infrastructure Ports (Normative Interfaces)

All infrastructure implementations reside under `src/sourdough/runtime/` (plus `company/vault.py` and `foundation/storage/`) behind narrow Python `Protocol` contracts. Core business modules in `company/` MUST NOT import sandbox, Git-host, or cloud SDKs directly.

### 6.1 Port Portability Matrix

| Port | Default Packaged Stack | Distributed Edge / Durable-Actor Target | Kubernetes Cluster Target |
|---|---|---|---|
| **Port 1: `SandboxRuntime`** | `OpenShellSandboxRuntime` (`openshell` gRPC; `DockerSandboxRuntime` OCI fallback) | Managed Cloud OCI Sandbox Containers (`no-stdin` exec) | `OpenShellSandboxRuntime` (`cluster=<k8s-gateway>`) |
| **Port 2: `RepoStore`** | `GitHubRepoStore` (`githubkit`; opt-in `LocalGitRepoStore` for air-gapped stacks) | `GitHubRepoStore` or Cloud Git-Compatible Artifact Store | `GitHubRepoStore` or `GenericGitRepoStore` (GitLab / Forgejo / Gitea) |
| **Port 3: `Capability Gateway / Ingress`** | Unified ASGI Ingress (`Starlette` + `mcp` + `uvicorn`) | Edge Worker Code Mode Isolate/RPC + Streamable HTTP MCP | HTTPS Unified ASGI Ingress + mTLS / OpenShell L7 Policy |
| **Port 4: `StateStore`** | `SQLite` (WAL, `STRICT`, `BEGIN IMMEDIATE`) | Durable Actor SQLite (1 Actor per Instance) | `PostgreSQL` (Dedicated Schema/Database per Instance) |
| **Port 5: `SecretStore`** | `FileSecretStore` (`/run/secrets/*`) / `EnvSecretStore` / Scoped `KeychainSecretStore` | Cloud Worker Secrets / KMS | Kubernetes Mounted Secrets / Cloud KMS / HashiCorp Vault |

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
    """Remote Git synchronization descriptor (MUST NOT carry host filesystem paths)."""
    mount_path: str                # "/desk" | "/workspace"
    repo_id: str
    remote_url: str                # Remote HTTPS Git URL
    branch: str = "main"
    access: Literal["ro", "rw"] = "rw"
    git_author_name: str = ""
    git_author_email: str = ""
    repo_token: str | None = None  # Ephemeral scoped token injected via process env only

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
- `REQ-SBX-04`: `DockerSandboxRuntime` MUST enforce `read_only=True`, `cap_drop=["ALL"]`, `security_opt=["no-new-privileges:true"]`, `pids_limit`, `mem_limit`, `nano_cpus`, bounded `/tmp` `tmpfs`, and `sourdough.instance_id` labels using `deploy/agent-sandbox.Dockerfile`.
- `REQ-SBX-05`: `ExecHandle.kill()` MUST terminate the remote sandbox process group, not merely cancel local wait loops.

### 6.3 Port 2: `RepoStore` (`src/sourdough/runtime/repos/`)

**Interface Methods:** `is_available`, `ensure_repo`, `mint_token`, `list_files`, `read_file`, `log`, `diff`, `rollback`, `publish_change`.

**Normative Requirements:**
- `REQ-REPO-01`: `RepoStore` contracts MUST NOT assume shared Control-Plane-to-Execution-Plane local directories.
- `REQ-REPO-02`: `GitHubRepoStore` (default backend via `githubkit`) MUST resolve credentials exclusively from `SecretStore`, preferring `AppInstallationAuthStrategy` for single-repository short-lived tokens (<= 15 minutes). Default `/desk` layout MUST be `repo_per_agent` (`<org>/<prefix>-desk-<agent_id>` private repository) so one employee's token cannot read another employee's Desk; `branch_per_agent` MAY be selected via `config.json`.
- `REQ-REPO-03`: `git_sync.py` MUST NOT persist tokens into `.git/config`, shell history, or command `argv`. Credentials MUST be supplied solely via per-invocation environment variables (`GIT_TERMINAL_PROMPT=0`, `GIT_CONFIG_COUNT=1`, `GIT_CONFIG_KEY_0=http.<origin>.extraheader`, `GIT_CONFIG_VALUE_0=AUTHORIZATION: basic <b64>`).
- `REQ-REPO-04`: Empty repositories (`git ls-remote --heads` empty) MUST bootstrap `main` deterministically with projected `AGENTS.md`, `skills/`, and empty `MEMORY.md`.
- `REQ-REPO-05`: On non-fast-forward `/desk` push rejection, `git_sync.py` MUST fetch and attempt `git rebase origin/<branch>`. On merge conflict, it MUST abort the rebase, MUST NOT invoke `git push --force`, MUST push the shift commit to `conflict/{agent_id}/{run_id}`, and MUST emit `desk:sync_conflict`.

### 6.4 Port 3: `Capability Gateway` & Unified ASGI Ingress (`src/sourdough/runtime/gateway_http.py`, `codemode.py`, `tokens.py`)

A single `Starlette` + `mcp` + `uvicorn` ASGI server per deployed instance consolidates all Execution-Plane callbacks behind one port and one authenticator:

| Route | Protocol | Normative Semantics |
|---|---|---|
| `GET /v1/gateway/capabilities?q=&domain=&limit=20` | Code Mode Discovery | Returns compact action names, single-line summaries, and hints filtered strictly to the caller's authorized `CapabilityCatalog`. |
| `GET /v1/gateway/describe/{action}` | Code Mode Inspection | Returns full input JSON Schema plus generated Python and TypeScript call signatures for one authorized action; returns `403` for unauthorized actions. |
| `GET /v1/gateway/sdk/{python\|typescript}` | Code Mode Stubs | Generates typed `.pyi` / `.d.ts` stubs scoped strictly to authorized actions, cached by `capability_digest`. |
| `POST /v1/gateway/call` | Code Mode RPC | Executes `{"action", "args", "call_id", "idempotency_key"}` through `CompanyGateway.call()`'s 5-stage pipeline. |
| `POST /mcp` | Streamable HTTP MCP (`mcp` SDK) | Authenticated via `TokenVerifier`. `exposure="codemode"` (default) exposes 3 fixed tools (`gateway__search_actions`, `gateway__describe_action`, `gateway__call_action`); `exposure="direct"` exposes individual authorized actions. |
| `POST /v1/llm/*` | LLM Inference Proxy | Injects provider API keys solely from Plane 1 `SecretStore` and enforces `Pause` and `fencing_token` prior to upstream inference. |

**Normative Requirements:**
- `REQ-GW-01`: CLI/sandbox-native adapters MUST stage `/sdk/sourdough_client.py` (stdlib-only, reading strictly `SOURDOUGH_GATEWAY_URL` and `SOURDOUGH_SHIFT_TOKEN`) and `/sdk/capabilities.pyi` inside the sandbox.
- `REQ-GW-02`: HTTP API adapters (`CompanyProxyAdapter`) MUST expose at most 3 fixed Code Mode tools (`gateway_search_actions`, `gateway_describe_action`, `sandbox_execute_python`) when `codemode_enabled=true`. `sandbox_execute_python` MUST execute inside `SandboxRuntime` (`["python3", "-I", "/tmp/run_<call_id>.py"]`) and bound returned stdout/stderr to `<= 16_384` bytes (head+tail truncation), persisting untruncated output strictly to `AgentStateDir/logs/<run_id>/`.
- `REQ-GW-03`: `ShiftTokenRegistry` MUST mint 256-bit CSPRNG Bearer tokens (`secrets.token_urlsafe(32)`), store ONLY SHA-256 digests in memory bound to `(instance_id, company_id, agent_id, run_id, fencing_token, expires_at_ns)`, verify via `hmac.compare_digest`, and revoke synchronously on shift completion, timeout, `Pause`, or retirement.
- `REQ-GW-04`: `GatewayConfig` MUST separate listener binding (`bind_host`, `bind_port`) from sandbox callback addressing (`advertised_url`). Startup MUST fail closed if `advertised_url` uses plaintext `http://` for any host outside local container-gateway addresses (`localhost`, `127.0.0.1`, `control-plane`, `host.docker.internal`, `host.openshell.internal`).

### 6.5 Port 4: `StateStore` (`src/sourdough/foundation/storage/`)
- `REQ-STATE-01`: Single-writer SQLite instances MUST acquire exclusive `flock` (`<SOURDOUGH_DATA_DIR>/run/writer.lock`) and enforce `PRAGMA busy_timeout`, `PRAGMA journal_mode=WAL`, `PRAGMA synchronous=FULL`, `PRAGMA foreign_keys=ON`, `PRAGMA trusted_schema=OFF`, `STRICT` tables, and explicit `BEGIN IMMEDIATE` transactions.
- `REQ-STATE-02`: Packages `src/sourdough/runtime/` and `src/sourdough/agent/` MUST NOT import `sqlite3` or read `StateStore` files directly.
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

## 8. Single-Writer `/desk`, CQRS `MemoryIndex`, Consolidation & `/workspace`

- **Single-Writer Authority (`REQ-DESK-01`):** Remote `RepoStore` `commit_sha` is the sole authoritative version of `/desk`. During a shift, only the Execution Plane sandbox mutates `/desk`. Control Plane deterministically projects `AGENTS.md` and `skills/**` before execution and discards any agent edits to those projected paths prior to commit during `sync_back`.
- **Physical Harness State Separation (`REQ-DESK-02`):** JSONL session transcripts, offloaded execution logs, consolidation cursors, and locks MUST reside strictly in `<SOURDOUGH_DATA_DIR>/state/agents/<agent_id>/` (`AgentStateDir`) and MUST NEVER be mounted into a sandbox. Legacy `<desk_root>/.harness/` directories MUST migrate losslessly on startup.
- **CQRS Derived Read-Model (`REQ-DESK-03`):** `MemoryIndex` (SQLite FTS5) MUST track `(agent_id, indexed_commit_sha)` and rebuild/update strictly post-`sync_back` from the committed Git tree.
- **Asynchronous Memory Consolidation (`REQ-DESK-04`):** Scheduled `system:dream_due` consolidation MUST execute as a standard shift through `SandboxRuntime` + `RepoStore`, staging redacted session summaries read-only under `/tmp/dream_input/` via `write_file()` and committing updates via standard Git (`RepoStore.rollback(target_sha)` replaces `.harness/versions/` copy snapshots).
- **Shared `/workspace` Collaboration (`REQ-WS-01`):** Shared company repositories mount at `/workspace` with canonical employee Git authorship (`{display_name} <{agent_id}@{company_id}.sourdough>`). Agents push exclusively to feature branches (`agent/{agent_id}/{slug}`); `main` promotion flows strictly through Gateway-authorized `workspace.publish` (PR creation or verified merge + `workspace:published` event).

---

## 9. Deterministic Shift Execution Lifecycle & Recovery Semantics

### 9.1 Formal State Machine

```mermaid
stateDiagram-v2
  [*] --> QUEUED: EventBus routes due event
  QUEUED --> CLAIMED: Atomic Work Lease + fencing_token++
  CLAIMED --> PROVISIONING: Snapshot config + Mint ShiftToken & RepoToken + acquire(SandboxSpec)
  PROVISIONING --> SYNCING: Git clone/fetch /desk & /workspace + stage AGENTS.md, skills/, /sdk, /tmp/prompt.md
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
| Unauthorized outbound network connection | `SandboxRuntime` | Blocked by default-deny L7 egress policy (only `advertised_url` Ingress and allowed Git remote permitted). |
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
| **Phase 1: Core 5-Port Runtime & Packaging** *(Zero Client UI edits)* | Hash-locked dependencies (`mcp`, `uvicorn`, extras `openshell`, `docker`, `github`); `deploy/` OCI & Compose packaging; `RuntimeConfig` + `config.get`/`config.patch`; `SandboxRuntime` (`OpenShell` default, `Docker` fallback, fail-closed); `RepoStore` (`GitHub` default, `git_sync.py`, opt-in `LocalGit`); Unified ASGI Ingress (Code Mode + MCP + LLM Proxy + `ShiftTokenRegistry`); `SecretStore` (`/run/secrets`, Env, Scoped Keychain); `AgentStateDir` + CQRS `MemoryIndex` + Consolidation Shift + `Startup Reconciliation`. | Deterministic offline CI suite (`$0` via `tests/fakes/`): verifies `REQ-SBX-01..05`, `REQ-REPO-01..05`, `REQ-GW-01..04`, `REQ-STATE-01..03`, `REQ-SEC-01..02`, `REQ-CFG-01..05`, `REQ-DESK-01..04`, 10-step recovery, and concurrent multi-instance isolation. |
| **Phase 2: Live Isolated Canaries & Shared `/workspace`** | Shared `/workspace` multi-agent branch collaboration, `workspace.publish`, `team.situation`. | Live canary execution deploying two co-located instances via `deploy/docker-compose.yml` against real `OpenShell` sandboxes: proves host DB denial, cross-instance & peer `/desk` denial, unauthorized L7 egress denial, cgroup enforcement, Code Mode + remote GitHub sync, and non-interference on sibling teardown. |
| **Phase 3: Optional Board Client UI** | Schema-driven `SettingsView` consuming `config.get`/`config.patch` and read-only Desk/Workspace Explorer consuming `RepoStore` APIs. | Frontend Vitest suite + live API contract tests confirming Data/Link state separation and CAS conflict handling. |
| **Phase 4: Cluster & Cloud IaC Packs** | Kubernetes Helm/manifests (`deploy/cloud/k8s/`) and Edge/Durable-Actor manifests (`deploy/cloud/edge/`). | Deployment qualification proving identical 5-port runtime behavior with zero business-logic changes. |
