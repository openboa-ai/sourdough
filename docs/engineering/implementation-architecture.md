# Implementation Architecture

Document Class: **Normative Implementation Specification** · Conventions: RFC 2119 (`MUST`, `MUST NOT`, `SHALL`, `SHOULD`, `MAY`) · [System Specification (`SPEC.md`)](../SPEC.md) · [Core OS Zero-Base Design](core-os-design.md) · [Architecture Overview](../architecture.md) · [Code Standards](code-standards.md) · [Glossary](../glossary.md)

This document maps [SPEC.md](../SPEC.md) and [core-os-design.md](core-os-design.md) onto Sourdough's strict Dependency Inversion (DIP) Python package topology, immutable OCI packaging layout (`deploy/`), hash-locked supply-chain dependencies, and storage transaction rules.

---

## 1. Repository & Package Topology (Strict 3-Tier DIP)

Every cross-layer Protocol lives under `src/sourdough/foundation/contracts/`. All four Tier 1 packages (`runtime/`, `agent/`, `company/`, `external/`) are **100% mutually disjoint**—zero imports between any two Tier 1 packages—and are wired strictly at the Tier 2 Composition Root (`server.py` / `cli.py`):

```text
sourdough/
├── deploy/                               # Immutable OCI packaging & one-command deployment manifests
│   ├── control-plane.Dockerfile          # Plane 1 OCI image (sourdough-server: Core OS + Shift Orchestration + Dual-Listener Proxy)
│   ├── agent-sandbox.Dockerfile          # Plane 2 portable OCI image (sourdough-agent: acpx + ACP adapters + Codex/Claude/Gemini CLIs + git + python3)
│   ├── docker-compose.yml                # One-command local provisioning (two-network isolation, :8000/:8080, OpenShell / restricted Docker socket proxy, /data, /run/secrets, opt-in --profile postgres, --profile nats, --profile otel)
│   └── .env.example                      # Externalized deploy-time bindings (instance_id, ports, volume, secret paths, DATABASE_URL, NATS_URL)
├── src/sourdough/
│   ├── py.typed                          # PEP 561 strict typing marker
│   ├── foundation/                       # Tier 0: Pure cross-layer contracts, RuntimeConfig, errors, scrubbing, telemetry, Port 3 StateStore impl
│   │   ├── contracts/                    # ALL cross-layer Protocols & immutable DTOs (zero Tier 1 imports)
│   │   │   ├── sandbox.py                # Port 1: SandboxRuntime (7 compute-only methods), SandboxSpec, explicit-argv no-stdin ExecRequest
│   │   │   ├── repos.py                  # Port 2: RepoStore (remote-first Git management; zero host-path fields)
│   │   │   ├── state.py                  # Port 3: UnitOfWork composing bounded-context Stores (AgentStore, PolicyStore, SchedulerStore, CollabStore, ConnectorStore, AuditStore, LedgerStore)
│   │   │   ├── secrets.py                # Port 4: SecretStore (pure secret CRUD/resolve) & MaskedSecret
│   │   │   ├── events.py                 # Port 5: EventTransport & EventEnvelope (dot-delimited topics, dedupe_key)
│   │   │   ├── execution.py              # ShiftRunner, AgentAdapter, SessionStore (closes company/ ⊥ agent/ DIP)
│   │   │   ├── proxy.py                  # ActionDispatcher, PauseGuard, UsageSink, WebhookIngress, AdminHandler (closes runtime/proxy/ ⊥ company/ DIP)
│   │   │   └── connector.py              # ConnectorAdapter, HttpClient (SSRF-enforced), AuthContext, OAuthConfig, NormalizedInboundEvent, ConnectorViewSpec
│   │   ├── config.py                     # RuntimeConfig (Pydantic v2 extra="forbid", base_hash CAS, RFC 7396 Merge Patch, llm.rate_cards, sandbox_proxy, admin_ingress)
│   │   ├── errors.py                     # Typed SourdoughError domain exception hierarchy
│   │   ├── scrubbing.py                  # Shared secret redaction processor (scrub_text / scrub_value — decoupled from SecretStore backends)
│   │   ├── telemetry.py                  # OpenTelemetry API/SDK (OTLP + gen_ai.* SemConv) & structlog JSON bootstrap wired to scrubbing.py
│   │   └── storage/                      # Port 3 Impl: SQLAlchemy 2.0 Core + Alembic migrations (20 Core tables; SQLite WAL | PostgreSQL; WriterLease flock)
│   ├── runtime/                          # Tier 1A: Pluggable Infrastructure Drivers + Dual-Listener Proxy (imports foundation/ ONLY)
│   │   ├── sandbox/                      # Port 1 Impl: openshell.py (default), docker.py (restricted socket proxy), registry.py (fail-closed)
│   │   ├── repos/                        # Port 2 Impl: github.py (default), git_sync.py (env-only auth, bootstrap, conflict branch), local_git.py, registry.py
│   │   ├── secrets/                      # Port 4 Impl: file.py (/run/secrets/*), env.py, keychain.py (scoped), registry.py
│   │   ├── events/                       # Port 5 Impl: sql.py (transport-private event_stream), nats.py (nats-py + event_outbox relay), registry.py
│   │   └── proxy/                        # Dual-Listener Control Plane Proxy (Starlette + mcp + uvicorn + httpx — NOT a driver port)
│   │       ├── server.py                 # Dual ASGI entrypoints (:8000 sandbox_proxy on internal net | :8080 admin_ingress on egress net)
│   │       ├── tokens.py                 # In-memory ShiftTokenRegistry (CSPRNG 256-bit, SHA-256 digests, instant revoke)
│   │       ├── mcp_server.py             # Stateless Streamable HTTP POST /mcp (compact 3-tool discovery default | direct)
│   │       ├── llm.py                    # Per-provider transparent LLM Proxy (header normalization, API key / lock-serialized OAuth refresh, shift usage sink)
│   │       └── git.py                    # Git Proxy (Git Smart HTTP): ShiftToken auth, pkt-line ref/branch policy, SecretStore injection
│   ├── agent/                            # Tier 1B: Shift Execution & Adapters (imports foundation/ ONLY; zero DB or SecretStore imports)
│   │   ├── state_dir.py                  # AgentStateDir layout & Layer 1 global/system staging builders (outside /agent Git)
│   │   ├── sessions.py                   # Canonical JSONL SessionStore under <data_dir>/state/agents/<id>/sessions/
│   │   ├── consolidation.py              # Guardrailed Memory Consolidation (idle skip, 200-line/16KiB cap, >50% anti-wipeout guard)
│   │   ├── runner.py                     # ShiftRunner impl orchestrating SandboxRuntime, RepoStore, git_sync, & AgentAdapter (3-mode Steer)
│   │   └── adapters/                     # Unified AcpAdapter (acp.py via acpx --ttl 0 for codex/claude/gemini) + extensible AgentAdapter Protocol
│   ├── company/                          # Tier 1C: Core Company OS (1 Instance = 1 Company; imports foundation/ + croniter ONLY)
│   │   ├── agents.py                     # AI employee registry (agents table, fencing_token, execution_profile_ref)
│   │   ├── access/                       # Dynamic Policy Engine (policies, policy_statements, policy_bindings, Permissions Boundary, pure evaluator)
│   │   ├── pause.py                      # External Operational Pause / Kill Switch (PauseGuard impl, strictly separate from IAM)
│   │   ├── audit.py                      # Append-only security & governance AuditService (audit_log + W3C trace_id correlation)
│   │   ├── events/                       # EventRouter (above Port 5 EventTransport: event_subscriptions, loop_depth, rate-limit, idempotent inbox)
│   │   ├── scheduler/                    # TimerScheduler (croniter), InboxCoordinator (single-shift lock & batching), ShiftTracker
│   │   ├── gateway.py                    # ActionGateway (ActionDispatcher impl: Pause -> Policy -> internal handler or ConnectorService)
│   │   ├── handlers/                     # Focused domain action handler modules (zero monolithic god-files)
│   │   ├── connectors/                   # ConnectorService (SSRF-enforcing HttpClient, OAuth 2.1 / SecretStore injection, connector_outbox, webhooks, Read-Through views)
│   │   ├── dispatcher.py                 # Async shift dispatcher invoking ShiftRunner Protocol + Startup Reconciliation
│   │   ├── collab/                       # Domain-Neutral Collaboration Layer (channels, channel_members, messages, work_items, work_dependencies)
│   │   ├── ledger/                       # Corporate General Ledger & AI Usage (ledger_accounts, ledger_transactions, ledger_entries, usage_records, settlement schema)
│   │   └── admin/                        # AdminHandler impl (projections, commands, company.status, config.get/config.patch)
│   ├── external/                         # Tier 1D: Strictly Outside company/: Stateless ConnectorAdapter Implementations (mcp.py, http_webhook.py, custom adapters)
│   └── server.py / cli.py                # Tier 2: Single Composition Root wiring all Tier 1 packages + entry_points("sourdough.connectors")
├── templates/founding/                   # Role-free Day-0 Founding Starter Kit (Executive + Finance/Accounting SoD, 7 starter accounts, 2 channels)
├── apps/client/                          # Optional Board Client SPA (Phase 3 UI; consumes :8080 Admin API; external widgets under src/external/)
└── tests/
    ├── fakes/                            # Test-only doubles (FakeSandboxRuntime, FakeEventTransport, fake SDK clients — MUST NOT be imported by src/)
    ├── contracts/                        # Shared Contract Test Suites for all 5 Ports + ConnectorAdapter (StateStore, SecretStore, SandboxRuntime, RepoStore, EventTransport, ConnectorAdapter)
    ├── unit/                             # Deterministic offline unit suite + AST import-boundary guard (test_architecture.py)
    └── flows/                            # Connected end-to-end pytest flow suites
```

---

## 2. Package Dependency & Boundary Enforcement

All package import boundaries below MUST be enforced automatically in CI (`tests/unit/test_architecture.py`), and every driver or connector adapter MUST pass its backend-agnostic contract test suite under `tests/contracts/`.

| Package | Permitted Imports | Prohibited Dependencies |
|---|---|---|
| `foundation/` | Python stdlib, `pydantic`, `structlog`, `opentelemetry-api`; `foundation/storage/` ONLY MAY import `sqlalchemy` and `alembic`; `foundation/telemetry.py` ONLY MAY lazily import `opentelemetry-sdk` / OTLP exporters | `runtime/`, `agent/`, `company/`, `external/`, `server`, `cli` |
| `runtime/` | `foundation/`, core ASGI/MCP/HTTP packages (`mcp`, `starlette`, `uvicorn`, `httpx`), lazy optional SDKs (`openshell`, `docker`, `githubkit`, `nats-py`) | `agent/`, `company/`, `external/`, `server`, `cli`, `sqlite3`, `sqlalchemy`, raw secret persistence |
| `agent/` | `foundation/` (excluding `foundation/storage/` and `foundation/contracts/secrets`) | `runtime/`, `company/`, `external/`, `server`, `cli`, `sqlite3`, `sqlalchemy`, `SecretStore`, ambient host paths |
| `company/` | `foundation/` (excluding `foundation/storage/`), `croniter` | `runtime/`, `agent/`, **`external/` (100% prohibited)**, `server`, `cli`, `sqlite3`, `sqlalchemy`, hardcoded domain logic, direct sandbox/Git/MQ-broker/external-service SDK imports |
| `external/` | `foundation/contracts/connector`, `foundation/errors`, `pydantic`, protocol SDKs (e.g., `mcp`) | `runtime/`, `agent/`, **`company/` (100% prohibited)**, `server`, `cli`, raw unguarded `httpx` outbound sockets (MUST use injected SSRF-enforcing `HttpClient`), `SecretStore`, `MaskedSecret`, `sqlite3`, `sqlalchemy` |
| `server`, `cli` | All tiers (Composition Root + `importlib.metadata.entry_points("sourdough.connectors")`) | Business authorization decisions, hardcoded deployment-environment mode switches, ambient host directories |

---

## 3. Verified Dependency Stack & Hash-Locked Supply-Chain Contract

Sourdough targets **Python >= 3.14** and enforces hash-verified CI installation (`.github/workflows/repository.yml`: `pip install --require-hashes -r requirements-dev.lock` followed by `pip install --no-build-isolation --no-deps .`).

### 3.1 Core & Optional Extras (`pyproject.toml`)

| Group | Pinned Constraints | License | Role |
|---|---|---|---|
| **Core (`[project.dependencies]`)** | `mcp>=2.3.0,<3` (includes `starlette`, `pydantic`, `httpx`), `uvicorn>=0.55.0,<1`, `sqlalchemy>=2.0,<3`, `alembic>=1.14,<2`, `croniter>=6.0,<7`, `structlog>=25.1,<26`, `opentelemetry-api>=1.30,<2` | MIT / BSD / Apache-2.0 | Dual-Listener Control Plane Proxy (Stateless Streamable HTTP `/mcp`, LLM Proxy, Git Proxy, `/v1/webhooks/*`, `/v1/admin/*`), Pydantic v2 `RuntimeConfig`, `StateStore` (`SQLAlchemy 2.0 Core + Alembic`), deterministic cron scheduling (`TimerScheduler`), structured JSON logging, and OpenTelemetry instrumentation API |
| **Extra `openshell`** | `openshell>=0.1.11,<1` | Apache-2.0 | Default `SandboxRuntime` backend (gRPC `SandboxClient`, typed Protobuf `SandboxPolicy`, local Docker & Kubernetes drivers) |
| **Extra `docker`** | `docker>=7.2.0,<8` | Apache-2.0 | Hardened OCI fallback `SandboxRuntime` backend (connects via restricted Docker socket proxy) |
| **Extra `github`** | `githubkit>=0.17.1,<1` | MIT | Standard remote `RepoStore` backend (`AppInstallationAuthStrategy` / `TokenAuthStrategy`, REST & Git Data APIs) |
| **Extra `postgres`** | `psycopg[binary]>=3.2,<4` | LGPL-3.0 | PostgreSQL driver for `SQLAlchemy 2.0 Core` `StateStore` (AWS RDS/Aurora, local `--profile postgres`, Kubernetes) |
| **Extra `nats`** | `nats-py>=2.9,<3` | Apache-2.0 | High-burst `NatsJetStreamTransport` backend for Port 5 `EventTransport` (`--profile nats` in Compose, standard on Kubernetes) |
| **Extra `otel`** | `opentelemetry-sdk>=1.30,<2`, `opentelemetry-exporter-otlp-proto-http>=1.30,<2` | Apache-2.0 | Optional OTLP trace/metric exporter when `OTEL_EXPORTER_OTLP_ENDPOINT` is configured (local zero-infra fallback uses `structlog` JSON + `AgentStateDir` JSONL) |
| **Extra `all`** | `sourdough[openshell,docker,github,postgres,nats,otel]` | — | Full packaged runtime extras bundle |

### 3.2 Lazy Optional SDK Imports & Lockfile Discipline
- Optional backend modules (`openshell.py`, `docker.py`, `github.py`, `nats.py`, `telemetry.py` OTLP exporter, PostgreSQL driver) MUST import third-party SDKs lazily inside the adapter class or factory so installing one extra never breaks imports for unrelated backends.
- Selecting a backend in `config.json` whose extra is absent MUST cause `is_available()` to return `(False, "<diagnostic install hint>")` and fail closed (`REQ-SBX-01`).
- Every dependency addition or version update MUST regenerate `requirements-dev.lock` with SHA-256 wheel and source hashes prior to merge.

---

## 4. Storage Kernel & Transactional Concurrency Contract

- **Bounded-Context `StateStore` Port (`SQLAlchemy 2.0 Core + Alembic`, `REQ-STATE-01..03`):**
  - Core Company OS modules interact exclusively through bounded-context Store Protocols under `UnitOfWork` (`foundation/contracts/state.py`); direct `sqlite3` or `sqlalchemy` imports outside `foundation/storage/` fail CI.
  - The standard Python implementation uses **`SQLAlchemy 2.0 Core`** (explicit typed `Table` definitions and SQL expressions; no implicit ORM lazy-loading) with **`Alembic`** versioned schema migrations supporting both `SQLite` (local base) and `PostgreSQL` (AWS EKS / server deployments), while allowing non-SQLAlchemy cloud actor stores (such as Durable Object SQLite) to swap in behind the identical bounded-context Protocols.
  - Single-writer SQLite deployments MUST acquire an exclusive `WriterLease` (`flock` at `<SOURDOUGH_DATA_DIR>/run/writer.lock`) prior to opening the single-writer engine, and apply `PRAGMA busy_timeout`, `PRAGMA journal_mode=WAL`, `PRAGMA synchronous=FULL`, `PRAGMA foreign_keys=ON`, `PRAGMA trusted_schema=OFF`, `STRICT` SQLite dialect tables, and explicit `BEGIN IMMEDIATE` / `COMMIT` / `ROLLBACK` transactions. All timestamps and minor-unit amounts MUST use `BigInteger` (`int64`) across SQLite and PostgreSQL.
  - Read-only projections MUST open independent read-only connections (`mode=ro`, `PRAGMA query_only=ON` on SQLite; `READ ONLY` transactions on PostgreSQL).
- **I/O Exclusion From Write Transactions:**
  - Write transactions MUST NOT remain open across model inference, sandbox `start_exec`, remote Git network I/O, or external connector dispatch.
  - External side effects marked `outbox_required` MUST follow Transactional Outbox (`Prepare`: commit `connector_outbox` `pending` -> `Dispatch`: invoke `ConnectorAdapter` outside transaction via SSRF-enforcing `HttpClient` and opaque `AuthContext` -> `Finalize / Reconcile`: new transaction committing outcome and emitting domain events).
