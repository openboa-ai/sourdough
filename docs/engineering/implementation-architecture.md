# Implementation Architecture

Document Class: **Normative Implementation Specification** · Conventions: RFC 2119 (`MUST`, `MUST NOT`, `SHALL`, `SHOULD`, `MAY`) · [System Specification (`SPEC.md`)](../SPEC.md) · [Core OS Zero-Base Design](core-os-design.md) · [Architecture Overview](../architecture.md) · [Glossary](../glossary.md)

This document maps [SPEC.md](../SPEC.md) and [core-os-design.md](core-os-design.md) onto Sourdough's Python package boundaries, immutable OCI packaging layout (`deploy/`), hash-locked supply-chain dependencies, storage transaction discipline, and retired legacy mechanisms.

---

## 1. Repository & Package Topology

```text
sourdough/
├── deploy/                               # Immutable OCI packaging & one-command deployment manifests
│   ├── control-plane.Dockerfile          # Plane 1 OCI image (sourdough-server: Core OS + Shift Orchestration + Control Plane Proxy)
│   ├── agent-sandbox.Dockerfile          # Plane 2 portable OCI image (sourdough-agent: Codex/Claude/Gemini CLIs + git + python3)
│   ├── docker-compose.yml                # One-command local provisioning (two-network isolation, dual-listener :8000/:8080, OpenShell / restricted Docker socket proxy, /data, /run/secrets, opt-in --profile postgres, --profile nats, --profile otel & --profile trading)
│   └── .env.example                      # Externalized deploy-time bindings (instance_id, ports, volume, secret paths, DATABASE_URL, NATS_URL)
├── src/sourdough/
│   ├── foundation/                       # Tier 0: Cross-layer contracts, typed DTOs, errors, scrubbing, telemetry bootstrap, StateStore (Port 4)
│   │   ├── contracts/                    # Pure interfaces owned by Core (zero external/company/runtime imports)
│   │   │   ├── state.py                  # Port 4: StateStore & UnitOfWork Protocols
│   │   │   ├── secrets.py                # Port 5: SecretStore & MaskedSecret Protocols
│   │   │   └── connector.py              # ConnectorAdapter, NormalizedInboundEvent, FinancialSettlementPayload, ConnectorViewSpec Protocols
│   │   ├── telemetry.py                  # OpenTelemetry API/SDK (OTLP + gen_ai.* SemConv) & structlog JSON bootstrap + mandatory scrub_secrets processor
│   │   └── storage/                      # Port 4 Impl: SQLAlchemy 2.0 Core + Alembic migrations (SQLite WAL | PostgreSQL)
│   ├── runtime/                          # Pluggable Infrastructure Ports (1:1 symmetric port directories; zero sqlite3 / sqlalchemy)
│   │   ├── config.py                     # RuntimeConfig (Pydantic v2, company guardrails, ExecutionProfile presets, base_hash CAS, RFC 7396)
│   │   ├── sandbox/                      # Port 1: SandboxRuntime (REQ-SBX-01..05)
│   │   │   ├── protocol.py               # 8-method SandboxRuntime Protocol, SandboxSpec, explicit-argv no-stdin ExecRequest
│   │   │   ├── openshell.py              # OpenShellSandboxRuntime (openshell gRPC/Protobuf — default)
│   │   │   ├── docker.py                 # DockerSandboxRuntime (docker SDK via restricted socket proxy — hardened OCI fallback)
│   │   │   └── registry.py               # Isolated-only fail-closed SandboxRuntimeRegistry
│   │   ├── repos/                        # Port 2: RepoStore (REQ-REPO-01..06)
│   │   │   ├── protocol.py               # Remote-first RepoStore Protocol (zero host-path fields)
│   │   │   ├── github.py                 # GitHubRepoStore (githubkit — standard default)
│   │   │   ├── git_sync.py               # Env-only GIT_CONFIG_* auth, empty-repo bootstrap, non-destructive conflict branches
│   │   │   ├── local_git.py              # Opt-in offline LocalGitRepoStore
│   │   │   └── registry.py               # RepoStoreRegistry (default: github)
│   │   ├── proxy/                        # Port 3: Dual-Listener Control Plane Proxy (Starlette + mcp + uvicorn + httpx)
│   │   │   ├── server.py                 # Dual ASGI entrypoints (:8000 sandbox_proxy on internal net | :8080 admin_ingress on egress net)
│   │   │   ├── tokens.py                 # In-memory ShiftTokenRegistry (CSPRNG 256-bit, SHA-256 digests, instant revoke)
│   │   │   ├── codemode.py               # On-demand tool discovery (search/describe), Python .pyi stubs, sourdough_client.py, Stateless Streamable HTTP /mcp
│   │   │   ├── llm.py                    # Per-provider transparent LLM Proxy (header normalization, API key / lock-serialized OAuth refresh, shift usage accumulation)
│   │   │   └── git.py                    # Git Proxy (Git Smart HTTP): ShiftToken auth, pkt-line ref/branch policy, SecretStore injection
│   │   ├── secrets/                      # Port 5: SecretStore implementations (File / Env / Scoped Keychain / KMS)
│   │   └── events/                       # Port 6: EventTransport (Pure MQ — Zero AI Company OS domain logic, REQ-EVT-02..03)
│   │       ├── protocol.py               # EventEnvelope (dot-delimited topics, dedupe_key) & EventTransport Protocol
│   │       ├── sql.py                    # SqlEventTransport (local default, zero extra infra)
│   │       ├── nats.py                   # NatsJetStreamTransport (nats-py, JetStream Stream, Nats-Msg-Id, durable pull consumer)
│   │       └── registry.py               # EventTransportRegistry (default: sql; opt-in: nats)
│   ├── agent/                            # Plane 1 Shift Orchestration & Adapters (Internal DB-Free Boundary; Zero sqlite3 / sqlalchemy / SecretStore)
│   │   ├── state_dir.py                  # AgentStateDir layout, /agent projections (AGENTS.md/skills)
│   │   ├── sessions.py                   # Canonical JSONL session store under <data_dir>/state/agents/<id>/sessions/
│   │   ├── consolidation.py              # Scheduled Memory Consolidation (Dreaming) helper (memory.consolidation_due -> standard Shift flow)
│   │   ├── runner.py                     # Shift execution state machine (SandboxRuntime + RepoStore + Control Plane Proxy)
│   │   └── adapters/                     # Thin headless CLI-first adapters (codex_cli, claude_cli, gemini_cli) — zero Phase 1 custom tool-loop adapter
│   ├── company/                          # Plane 1 Control Plane (1 Instance = 1 Company; ZERO imports from external/ or DB drivers)
│   │   ├── agents.py                     # AI employee registry (agents table, fencing_token, execution_profile_ref)
│   │   ├── access/                       # Dynamic Policy Engine (policies, policy_statements, policy_bindings, Permissions Boundary, pure evaluator)
│   │   ├── pause.py                      # External Operational Pause / Kill Switch (strictly separate from IAM)
│   │   ├── audit.py                      # Append-only security & governance AuditService (audit_log + W3C trace_id correlation)
│   │   ├── events/                       # EventRouter (above Port 6 EventTransport: event_subscriptions, loop_depth, rate-limit, idempotent inbox enqueue)
│   │   ├── scheduler/                    # TimerScheduler (croniter), InboxCoordinator (single-shift lock & batching), ShiftTracker
│   │   ├── gateway.py                    # ActionGateway admission pipeline (Pause -> Policy -> internal handler or ConnectorService)
│   │   ├── handlers/                     # Focused domain action handler modules (zero monolithic gateway god-files)
│   │   ├── connectors/                   # ConnectorService (OAuth 2.1 / SecretStore injection, SSRF allowlist, connector_outbox, webhook & Read-Through view dispatch)
│   │   ├── dispatcher.py                 # Async shift dispatcher + ShiftToken wiring + Startup Reconciliation
│   │   ├── collab/                       # Domain-Neutral Collaboration Layer (channels, channel_members, messages, work_items, work_dependencies)
│   │   ├── ledger/                       # Corporate General Ledger & AI Usage (ledger_accounts, ledger_transactions, ledger_entries, usage_records)
│   │   └── control_plane/                # Versioned Board Admin API (projections, commands, config.get/config.patch)
│   ├── external/                         # Strictly Outside company/: Stateless ConnectorAdapter Implementations (mcp.py, http_webhook.py, custom adapters)
│   └── resident.py / cli.py              # Composition Root wiring 6 Infrastructure Ports + external/ & entry_points("sourdough.connectors")
├── apps/client/                          # Optional Board Client SPA (Phase 3 UI; consumes Control Plane API; custom external widgets under src/external/)
└── tests/
    ├── fakes/                            # Test-only doubles (FakeSandboxRuntime, FakeEventTransport, fake SDK clients — MUST NOT be imported by src/)
    ├── contracts/                        # Shared Port & Adapter Contract Test Suites (StateStore, SecretStore, SandboxRuntime, RepoStore, EventTransport, ConnectorAdapter)
    ├── unit/                             # Deterministic offline unit suite + CI import-boundary tests (test_architecture.py)
    └── flows/                            # Connected end-to-end flow suites
```

---

## 2. Package Dependency & Boundary Enforcement

All package import boundaries below MUST be enforced automatically in CI (`tests/unit/test_architecture.py`), and every pluggable port or connector adapter MUST pass its corresponding backend-agnostic contract test suite under `tests/contracts/`.

| Package | Permitted Internal Imports | Prohibited Dependencies |
|---|---|---|
| `foundation/` | Python standard library, `structlog`, `opentelemetry-api`, `pydantic`; `foundation/storage/` ONLY MAY import `sqlalchemy` and `alembic`; `foundation/telemetry.py` ONLY MAY lazily import `opentelemetry-sdk` / OTLP exporters | `runtime/`, `agent/`, `company/`, `external/`, `resident`, `cli` |
| `runtime/` | `foundation/` (incl. `foundation/contracts/`), `errors`, core ASGI/MCP/HTTP/config packages (`mcp`, `starlette`, `uvicorn`, `httpx`, `pydantic`), lazy optional SDKs (`openshell`, `docker`, `githubkit`, `nats-py`) | `company/`, `external/`, `resident`, `cli`, `sqlite3`, `sqlalchemy`, raw secret persistence |
| `agent/` | `foundation/`, `runtime/`, `errors` | `company/`, `external/`, `resident`, `cli`, `sqlite3`, `sqlalchemy`, `SecretStore`, ambient host paths |
| `company/` | `foundation/` (`foundation/contracts/` Protocols & DTOs only), `runtime/` (protocols/config/proxy/events), `croniter`, `errors` | `agent/`, **`external/` (100% prohibited)**, `resident`, `cli`, `sqlite3`, `sqlalchemy`, hardcoded domain logic, direct sandbox/Git/MQ-broker/external-service SDK imports |
| `external/` | `foundation/contracts/connector`, `errors`, protocol client packages (`mcp`, `httpx`, `pydantic`) | `runtime/`, `agent/`, **`company/` (100% prohibited)**, `resident`, `cli`, `SecretStore`, policy evaluation, schedulers, `sqlite3`, `sqlalchemy` |
| `resident`, `cli` | All tiers (Composition Root + `importlib.metadata.entry_points("sourdough.connectors")`) | Business authorization decisions, hardcoded deployment-environment mode switches, ambient host directories |

---

## 3. Verified Dependency Stack & Hash-Locked Supply-Chain Contract

Sourdough targets **Python >= 3.14** and enforces hash-verified CI installation (`.github/workflows/repository.yml`: `pip install --require-hashes -r requirements-dev.lock` followed by `pip install --no-build-isolation --no-deps .`).

### 3.1 Core & Optional Extras (`pyproject.toml`)

| Group | Pinned Constraints | License | Role |
|---|---|---|---|
| **Core (`[project.dependencies]`)** | `mcp>=2.3.0,<3` (includes `starlette`, `pydantic`, `httpx`), `uvicorn>=0.55.0,<1`, `sqlalchemy>=2.0,<3`, `alembic>=1.14,<2`, `croniter>=6.0,<7`, `structlog>=25.1,<26`, `opentelemetry-api>=1.30,<2` | MIT / BSD / Apache-2.0 | Control Plane Proxy (`Port 3`: Code Mode, Streamable HTTP MCP, per-provider transparent LLM Proxy, Git Proxy, `/v1/webhooks/*`), Pydantic v2 `RuntimeConfig`, `StateStore` (`Port 4`: SQLAlchemy 2.0 Core + Alembic), deterministic cron scheduling (`TimerScheduler`), structured JSON logging, and vendor-neutral OpenTelemetry instrumentation API |
| **Extra `openshell`** | `openshell>=0.1.11,<1` | Apache-2.0 | Default `SandboxRuntime` backend (gRPC `SandboxClient`, typed Protobuf `SandboxPolicy`, local Docker & Kubernetes drivers) |
| **Extra `docker`** | `docker>=7.2.0,<8` | Apache-2.0 | Hardened OCI fallback `SandboxRuntime` backend (connects via restricted Docker socket proxy) |
| **Extra `github`** | `githubkit>=0.17.1,<1` | MIT | Standard remote `RepoStore` backend (`AppInstallationAuthStrategy` / `TokenAuthStrategy`, REST & Git Data APIs) |
| **Extra `postgres`** | `psycopg[binary]>=3.2,<4` | LGPL-3.0 | PostgreSQL driver for `SQLAlchemy 2.0 Core` `StateStore` (AWS RDS/Aurora, local `--profile postgres`, Kubernetes) |
| **Extra `nats`** | `nats-py>=2.9,<3` | Apache-2.0 | High-burst `NatsJetStreamTransport` backend for Port 6 `EventTransport` (`--profile nats` in Compose, standard on Kubernetes) |
| **Extra `otel`** | `opentelemetry-sdk>=1.30,<2`, `opentelemetry-exporter-otlp-proto-http>=1.30,<2` | Apache-2.0 | Optional OTLP trace/metric exporter when `OTEL_EXPORTER_OTLP_ENDPOINT` is configured (local zero-infra fallback uses `structlog` JSON + `AgentStateDir` JSONL) |
| **Extra `all`** | `sourdough[openshell,docker,github,postgres,nats,otel]` | — | Full packaged runtime extras bundle |

### 3.2 Lazy Optional SDK Imports & Lockfile Discipline
- Optional backend modules (`openshell.py`, `docker.py`, `github.py`, `nats.py`, `telemetry.py` OTLP exporter, PostgreSQL driver) MUST import third-party SDKs lazily inside the adapter class or factory so installing one extra never breaks imports for unrelated backends.
- Selecting a backend in `config.json` whose extra is absent MUST cause `is_available()` to return `(False, "<diagnostic install hint>")` and fail closed (`REQ-SBX-01`).
- Every dependency addition or version update MUST regenerate `requirements-dev.lock` with SHA-256 wheel and source hashes prior to merge.

---

## 4. Storage Kernel & Transactional Concurrency Contract

- **`StateStore` Port (`SQLAlchemy 2.0 Core + Alembic`, `REQ-STATE-01..03`):**
  - Core Company OS modules interact exclusively through the `StateStore` Protocol; direct `sqlite3` or `sqlalchemy` imports outside `foundation/storage/` fail CI.
  - The standard Python implementation uses **`SQLAlchemy 2.0 Core`** (explicit typed `Table` definitions and SQL expressions; no implicit ORM lazy-loading) with **`Alembic`** versioned schema migrations supporting both `SQLite` (local base) and `PostgreSQL` (AWS EKS / server deployments), while allowing non-SQLAlchemy cloud actor stores (such as Durable Object SQLite) to swap in behind the identical `StateStore` Protocol.
  - Single-writer SQLite deployments MUST acquire an exclusive `WriterLease` (`flock` at `<SOURDOUGH_DATA_DIR>/run/writer.lock`) prior to opening the single-writer engine, and apply `PRAGMA busy_timeout`, `PRAGMA journal_mode=WAL`, `PRAGMA synchronous=FULL`, `PRAGMA foreign_keys=ON`, `PRAGMA trusted_schema=OFF`, `STRICT` SQLite dialect tables, and explicit `BEGIN IMMEDIATE` / `COMMIT` / `ROLLBACK` transactions. All timestamps and minor-unit amounts MUST use `BigInteger` (`int64`) across SQLite and PostgreSQL.
  - Read-only projections MUST open independent read-only connections (`mode=ro`, `PRAGMA query_only=ON` on SQLite; `READ ONLY` transactions on PostgreSQL).
- **I/O Exclusion From Write Transactions:**
  - Write transactions MUST NOT remain open across model inference, sandbox `start_exec`, remote Git network I/O, or external connector dispatch.
  - External side effects marked `outbox_required` MUST follow Transactional Outbox (`Prepare`: commit `connector_outbox` `pending` + optional ledger hold -> `Dispatch`: invoke `ConnectorAdapter` outside transaction with single-consumption `MaskedSecret` -> `Finalize / Reconcile`: new transaction committing outcome, settling ledger, and emitting domain events).

---

## 5. Retired Legacy Mechanisms & Architectural Replacements

Consolidating isolation, repository custody, secret custody, event transport, and ingress into six pluggable infrastructure ports alongside a zero-base Core OS permanently retires legacy host-coupled and pre-reboot mechanisms:

| Retired Legacy Mechanism | Authoritative Replacement | Governing ADR |
|---|---|---|
| Per-run `AF_UNIX` `UdsGatewayBridgeServer`, stateful SSE MCP, `mcp_bridge.py` stdio relay, & shared single-port admin/sandbox exposure | Dual-Listener Control Plane Proxy (`runtime/proxy/server.py`: `:8000` `sandbox_proxy` with Stateless Streamable HTTP `/mcp` on internal net; `:8080` `admin_ingress` on external net) | `ADR-05`, `ADR-13`, `ADR-16` |
| Per-adapter OS confinement (Seatbelt `.sb` generation, `_UdsToTcpRelayServer` in `gemini_cli.py`, TOML path restrictions in `codex_cli.py`) | Kernel-enforced `SandboxRuntime` (`OpenShellSandboxRuntime` default; `DockerSandboxRuntime` OCI fallback) | `ADR-03` |
| `.harness/` nested inside `/desk`, `.harness/versions/` file-copy snapshots, Plane 1 SQLite FTS5 `MemoryIndex`, and `/desk` + `/workspace` naming | Physical `AgentStateDir` (`<SOURDOUGH_DATA_DIR>/state/agents/<id>/`) + remote Git `/agent` & `/company` (`RepoStore.rollback(target_sha)`) searched natively by Plane 2 CLIs | `ADR-04`, `ADR-09` |
| Hardcoded `~/Library/Application Support/Sourdough`, global OS Keychain service name, & `company/vault.py` | Mounted `SOURDOUGH_DATA_DIR` (`/data`) + symmetric Port 5 `SecretStore` (`foundation/contracts/secrets.py` + `runtime/secrets/`: `/run/secrets/*`, Env, Scoped Keychain, KMS) | `ADR-02`, `ADR-06` |
| Custom userspace filesystem policing, `scope_manifest.json`, quarantine folders, or polling watchdogs | Kernel/container confinement in `SandboxRuntime` + Single-Writer `/agent` + `RepoMountSpec.access = "ro"` when restricted | `ADR-03`, `ADR-04` |
| Multi-tenant `company_id`, legacy `principals`, fixed role enums, `artifact` table + `/data/artifacts/`, legacy `16`-table `core.sql`, per-agent `event_cursors`, dedicated `approvals` workflow engine, shadow `channel_members.role`, `DomainPlugin` schema injection, Phase 1 custom HTTP API tool-loop adapter, and unenforced `daily_budget_minor` | Single-company instance (`ADR-08`), strict Git vs. ACID DB partition (`ADR-09`), 3-table dynamic Policy Engine (`ADR-10`), external `Operational Pause (Kill Switch)`, Port 6 `EventTransport` below `Event Router` & `Scheduler` (`ADR-11`), 5-table domain-neutral Collaboration Layer (`ADR-12`), strict DIP `foundation/contracts/connector.py` ↔ `external/` + `ConnectorService` (`ADR-13`), Dual-Plane OpenTelemetry + append-only `audit_log` (`ADR-14`), 4-table Corporate General Ledger & `usage_records` (`ADR-15`), and Dual-Listener Proxy + CLI-First Execution Parity (`ADR-16`) | `ADR-08`..`ADR-16` |
