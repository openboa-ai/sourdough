# Implementation Architecture

Document Class: **Normative Implementation Specification** · Conventions: RFC 2119 (`MUST`, `MUST NOT`, `SHALL`, `SHOULD`, `MAY`) · [System Specification (`SPEC.md`)](../SPEC.md) · [Architecture Overview](../architecture.md) · [Glossary](../glossary.md)

This document maps [SPEC.md](../SPEC.md) onto Sourdough's Python package boundaries, immutable OCI packaging layout (`deploy/`), hash-locked supply-chain dependencies, storage transaction discipline, and retired legacy mechanisms.

---

## 1. Repository & Package Topology

```text
sourdough/
├── deploy/                               # Immutable OCI packaging & one-command deployment manifests
│   ├── control-plane.Dockerfile          # Plane 1 OCI image (sourdough-server: Core OS + Shift Orchestration + Control Plane Proxy)
│   ├── agent-sandbox.Dockerfile          # Plane 2 portable OCI image (sourdough-agent: Codex/Claude/Gemini CLIs + git + python3)
│   ├── docker-compose.yml                # One-command local provisioning (two-network isolation, OpenShell / restricted Docker socket proxy, /data, /run/secrets, opt-in --profile postgres & --profile trading)
│   └── .env.example                      # Externalized deploy-time bindings (instance_id, ports, volume, secret paths, DATABASE_URL)
├── src/sourdough/
│   ├── foundation/                       # Tier 0: Typed DTOs/Protocols, errors, scrubbing, StateStore (Port 4)
│   │   └── storage/                      # Port 4: StateStore Protocol + SQLAlchemy 2.0 Core + Alembic migrations (SQLite WAL | PostgreSQL)
│   ├── runtime/                          # Pluggable Infrastructure Ports (Zero sqlite3 / sqlalchemy / SecretStore internals)
│   │   ├── config.py                     # RuntimeConfig (Pydantic v2, base_hash CAS, RFC 7396, replace_paths, sentinel)
│   │   ├── tokens.py                     # In-memory ShiftTokenRegistry (CSPRNG 256-bit, SHA-256 digests, instant revoke)
│   │   ├── codemode.py                   # On-demand tool discovery (search/describe), .pyi/.d.ts stubs, sourdough_client.py
│   │   ├── llm_proxy.py                  # Per-provider transparent LLM Reverse Proxy (/v1/llm/{provider}/*: httpx passthrough, subscription OAuth & API key injection, usage metering)
│   │   ├── git_proxy.py                  # Git Proxy (Git Smart HTTP) (/v1/git/*): ShiftToken auth, pkt-line ref/branch policy, SecretStore injection
│   │   ├── gateway_http.py               # Control Plane Proxy (Starlette + mcp + uvicorn + httpx: /v1/gateway/*, /mcp, /v1/llm/*, /v1/git/*)
│   │   ├── sandbox/                      # Port 1: SandboxRuntime (REQ-SBX-01..05)
│   │   │   ├── protocol.py               # 8-method SandboxRuntime Protocol, SandboxSpec, explicit-argv no-stdin ExecRequest
│   │   │   ├── openshell.py              # OpenShellSandboxRuntime (openshell gRPC/Protobuf — default)
│   │   │   ├── docker.py                 # DockerSandboxRuntime (docker SDK via restricted socket proxy — hardened OCI fallback)
│   │   │   └── registry.py               # Isolated-only fail-closed SandboxRuntimeRegistry
│   │   └── repos/                        # Port 2: RepoStore (REQ-REPO-01..06)
│   │       ├── protocol.py               # Remote-first RepoStore Protocol (zero host-path fields)
│   │       ├── github.py                 # GitHubRepoStore (githubkit — standard default)
│   │       ├── git_sync.py               # Env-only GIT_CONFIG_* auth, empty-repo bootstrap, non-destructive conflict branches
│   │       ├── local_git.py              # Opt-in offline LocalGitRepoStore
│   │       └── registry.py               # RepoStoreRegistry (default: github)
│   ├── agent/                            # Plane 1 Shift Orchestration & Adapters (Internal DB-Free Boundary; Zero sqlite3 / sqlalchemy / SecretStore)
│   │   ├── desk.py                       # AgentStateDir layout, AGENTS.md/skills projection
│   │   ├── sessions.py                   # Canonical JSONL session store under <data_dir>/state/agents/<id>/sessions/
│   │   ├── dreamer.py                    # Consolidation Shift prompt & staged session reader (standard Sandbox+Git flow)
│   │   ├── runner.py                     # 10-step Shift state machine (SandboxRuntime + RepoStore + Control Plane Proxy)
│   │   └── adapters/                     # Thin CLI-first adapters (codex_cli, claude_cli, gemini_cli) + optional lightweight API adapter
│   ├── company/                          # Plane 1 Control Plane (Single-Writer Control Plane; StateStore Protocol only — zero direct DB driver imports)
│   │   ├── access.py                     # Principal, Role, Single-Grant RBAC, Fail-Closed Pause
│   │   ├── gateway.py                    # 5-stage CompanyGateway admission + Boundary A/B/C external outbox
│   │   ├── gateway_core_handlers.py      # Table-driven Core Gateway handlers (incl. desk.log/diff, workspace.*)
│   │   ├── vault.py                      # Port 5: Pluggable SecretStore (File / Env / Scoped Keychain / KMS)
│   │   ├── inbox.py                      # Single Actor Inbox + atomic sibling event batching + Work Lease
│   │   ├── dispatcher.py                 # Async worker pool + ShiftToken wiring + Startup Reconciliation
│   │   ├── events.py / timers.py         # Pure Event-first TimerScheduler & EventBus
│   │   ├── interactions.py / ledger.py   # Channels, Messages, Approvals, Artifacts, Double-Entry Journal
│   │   ├── memory_index.py               # Derived FTS5 Search Index keyed by (agent_id, indexed_commit_sha)
│   │   └── control_plane/                # Versioned Board Admin API (projections, commands, config.get/config.patch)
│   ├── external/                         # External Zone: Secret-less Connectors, declarative DomainPlugin packs, external engine adapters
│   └── resident.py / cli.py              # Composition Root wiring SOURDOUGH_DATA_DIR & 5 Infrastructure Ports
├── apps/client/                          # Optional Board Client SPA (Phase 3 UI; consumes Control Plane API only)
└── tests/
    ├── fakes/                            # Test-only doubles (FakeSandboxRuntime, fake SDK clients — MUST NOT be imported by src/)
    ├── contracts/                        # Shared Port Contract Test Suites (StateStore, SecretStore, SandboxRuntime, RepoStore)
    ├── unit/                             # Deterministic offline unit suite + CI import-boundary tests (test_architecture.py)
    └── flows/                            # Connected end-to-end flow suites
```

---

## 2. Package Dependency & Boundary Enforcement

All package import boundaries below MUST be enforced automatically in CI (`tests/unit/test_architecture.py`), and every pluggable port adapter MUST pass its corresponding backend-agnostic contract test suite under `tests/contracts/`.

| Package | Permitted Internal Imports | Prohibited Dependencies |
|---|---|---|
| `foundation/` | Python standard library; `foundation/storage/` ONLY MAY import `sqlalchemy` and `alembic` | `runtime/`, `agent/`, `company/`, `external/`, `resident`, `cli` |
| `runtime/` | `foundation/`, `errors`, core ASGI/MCP/HTTP/config packages (`mcp`, `starlette`, `uvicorn`, `httpx`, `pydantic`), lazy optional SDKs (`openshell`, `docker`, `githubkit`) | `company/`, `external/`, `resident`, `cli`, `sqlite3`, `sqlalchemy`, raw secret persistence |
| `agent/` | `foundation/`, `runtime/`, `errors` | `company/`, `external/`, `resident`, `cli`, `sqlite3`, `sqlalchemy`, `SecretStore`, ambient host paths |
| `company/` | `foundation/` (`StateStore` Protocol & DTOs only), `runtime/` (protocols/config/tokens/proxy), `errors` | `agent/`, `external/`, `resident`, `cli`, `sqlite3`, `sqlalchemy`, hardcoded domain logic, direct sandbox/Git/trading engine SDK imports |
| `external/` | `foundation/`, `errors` | `runtime/`, `agent/`, `company/`, `resident`, `cli`, `SecretStore`, RBAC evaluation, schedulers |
| `resident`, `cli` | All tiers (Composition Root) | Business authorization decisions, hardcoded deployment-environment mode switches, ambient host directories |

---

## 3. Verified Dependency Stack & Hash-Locked Supply-Chain Contract

Sourdough targets **Python >= 3.14** and enforces hash-verified CI installation (`.github/workflows/repository.yml`: `pip install --require-hashes -r requirements-dev.lock` followed by `pip install --no-build-isolation --no-deps .`).

### 3.1 Core & Optional Extras (`pyproject.toml`)

| Group | Pinned Constraints | License | Role |
|---|---|---|---|
| **Core (`[project.dependencies]`)** | `mcp>=2.3.0,<3` (includes `starlette`, `pydantic`, `httpx`), `uvicorn>=0.55.0,<1`, `sqlalchemy>=2.0,<3`, `alembic>=1.14,<2` | MIT / BSD | Control Plane Proxy (`Port 3`: Code Mode, Streamable HTTP MCP, per-provider transparent LLM Proxy, Git Proxy), Pydantic v2 `RuntimeConfig`, `StateStore` (`Port 4`: SQLAlchemy 2.0 Core + Alembic migrations) |
| **Extra `openshell`** | `openshell>=0.1.11,<1` | Apache-2.0 | Default `SandboxRuntime` backend (gRPC `SandboxClient`, typed Protobuf `SandboxPolicy`, local Docker & Kubernetes drivers) |
| **Extra `docker`** | `docker>=7.2.0,<8` | Apache-2.0 | Hardened OCI fallback `SandboxRuntime` backend (connects via restricted Docker socket proxy) |
| **Extra `github`** | `githubkit>=0.17.1,<1` | MIT | Standard remote `RepoStore` backend (`AppInstallationAuthStrategy` / `TokenAuthStrategy`, REST & Git Data APIs) |
| **Extra `postgres`** | `psycopg[binary]>=3.2,<4` | LGPL-3.0 | PostgreSQL driver for `SQLAlchemy 2.0 Core` `StateStore` (AWS RDS/Aurora, local `--profile postgres`, Kubernetes) |
| **Extra `all`** | `sourdough[openshell,docker,github,postgres]` | — | Full packaged runtime extras bundle |

### 3.2 Lazy Optional SDK Imports & Lockfile Discipline
- Optional backend modules (`openshell.py`, `docker.py`, `github.py`, PostgreSQL driver) MUST import third-party SDKs lazily inside the adapter class or factory so installing one extra never breaks imports for unrelated backends.
- Selecting a backend in `config.json` whose extra is absent MUST cause `is_available()` to return `(False, "<diagnostic install hint>")` and fail closed (`REQ-SBX-01`).
- Every dependency addition or version update MUST regenerate `requirements-dev.lock` with SHA-256 wheel and source hashes prior to merge.

---

## 4. Storage Kernel & Transactional Concurrency Contract

- **`StateStore` Port (`SQLAlchemy 2.0 Core + Alembic`, `REQ-STATE-01..03`):**
  - Core Company OS modules interact exclusively through the `StateStore` Protocol; direct `sqlite3` or `sqlalchemy` imports outside `foundation/storage/` fail CI.
  - The standard Python implementation uses **`SQLAlchemy 2.0 Core`** (explicit typed `Table` definitions and SQL expressions; no implicit ORM lazy-loading) with **`Alembic`** versioned schema migrations supporting both `SQLite` (local base) and `PostgreSQL` (AWS EKS / server deployments), while allowing non-SQLAlchemy cloud actor stores (such as Durable Object SQLite) to swap in behind the identical `StateStore` Protocol.
  - Single-writer SQLite deployments MUST acquire an exclusive `WriterLease` (`flock` at `<SOURDOUGH_DATA_DIR>/run/writer.lock`) prior to opening the single-writer engine, and apply `PRAGMA busy_timeout`, `PRAGMA journal_mode=WAL`, `PRAGMA synchronous=FULL`, `PRAGMA foreign_keys=ON`, `PRAGMA trusted_schema=OFF`, `STRICT` tables across all 16 Core tables, and explicit `BEGIN IMMEDIATE` / `COMMIT` / `ROLLBACK` transactions.
  - Read-only projections MUST open independent read-only connections (`mode=ro`, `PRAGMA query_only=ON` on SQLite; `READ ONLY` transactions on PostgreSQL).
- **I/O Exclusion From Write Transactions:**
  - Write transactions MUST NOT remain open across model inference, sandbox `start_exec`, remote Git network I/O, or external connector dispatch.
  - External effects MUST follow Boundary A (`in_flight` `gateway_call` + reservation commit) -> Boundary B (outside transaction: secret-less `Connector` invocation with single-consumption `MaskedSecret`) -> Boundary C (new transaction: ledger settlement, domain event emission, receipt completion).
- **Derived Search Index (`MemoryIndex`, `REQ-DESK-03`):**
  - SQLite FTS5 indexing tracks `(agent_id, indexed_commit_sha)` and MUST update strictly after `RepoStore` `sync_back` completes; it MUST NEVER serve as a competing write authority for `/desk`.

---

## 5. Retired Legacy Mechanisms & Architectural Replacements

Consolidating isolation, repository custody, secret custody, and ingress into five pluggable infrastructure ports permanently retires legacy host-coupled mechanisms:

| Retired Legacy Mechanism | Authoritative Replacement | Governing ADR |
|---|---|---|
| Per-run `AF_UNIX` `UdsGatewayBridgeServer` & `mcp_bridge.py` stdio relay | Single per-instance Control Plane Proxy (`gateway_http.py`: `/v1/gateway/*`, `/mcp`, `/v1/llm/*`, `/v1/git/*`) | `ADR-05` |
| Per-adapter OS confinement (Seatbelt `.sb` generation, `_UdsToTcpRelayServer` in `gemini_cli.py`, TOML path restrictions in `codex_cli.py`) | Kernel-enforced `SandboxRuntime` (`OpenShellSandboxRuntime` default; `DockerSandboxRuntime` OCI fallback) | `ADR-03` |
| `.harness/` nested inside `/desk` & `.harness/versions/` file-copy snapshots | Physical `AgentStateDir` (`<SOURDOUGH_DATA_DIR>/state/agents/<id>/`) + remote Git `RepoStore` (`rollback(target_sha)`) | `ADR-04` |
| Hardcoded `~/Library/Application Support/Sourdough` & global OS Keychain service name | Mounted `SOURDOUGH_DATA_DIR` (`/data`) + pluggable `SecretStore` (`/run/secrets/*`, Env, Scoped Keychain, KMS) | `ADR-02`, `ADR-06` |
| Custom userspace filesystem policing, `scope_manifest.json`, quarantine folders, or polling watchdogs | Kernel/container confinement in `SandboxRuntime` + Single-Writer `/desk` + `RepoMountSpec.access = "ro"` when restricted | `ADR-03`, `ADR-04` |
| Monolithic `52`-table legacy schema, `WorkKernel`, `DutyRegistry`, `work_items`/`work_runs`, and `NautilusTrader` host coupling | 7-Primitive / 16-`STRICT`-table Core Company OS (`inbox`, `timer`, `event`, `subscription`, `gateway_call`) + declarative `DomainPlugin` packs | `ADR-01` |
