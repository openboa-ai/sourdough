# Implementation Architecture

Document Class: **Normative Implementation Specification** · Conventions: RFC 2119 (`MUST`, `MUST NOT`, `SHALL`, `SHOULD`, `MAY`) · [System Specification (`SPEC.md`)](../SPEC.md) · [Core OS Zero-Base Design](core-os-design.md) · [Agent Internal Architecture](agent-design.md) · [Agent Interface & Admin API](interface-design.md) · [External Connectors & Data Sources](connector-design.md) · [AI-Native SDLC & Evals](eval-design.md) · [Architecture Overview](../architecture.md) · [Code Standards](code-standards.md) · [Glossary](../glossary.md)

This document maps [SPEC.md](../SPEC.md), [core-os-design.md](core-os-design.md), [agent-design.md](agent-design.md), and [interface-design.md](interface-design.md) onto Sourdough's strict Dependency Inversion (DIP) Python package topology, immutable OCI packaging layout (`deploy/`), hash-locked supply-chain dependencies, and storage transaction rules.

---

## 1. Repository & Package Topology (Strict 3-Tier DIP)

Every cross-layer Protocol lives under `src/sourdough/foundation/contracts/`. All three Core Tier 1 packages (`runtime/`, `agent/`, `company/`) are **100% mutually disjoint**—zero imports between any two Tier 1 packages—and are wired strictly at the Tier 2 Composition Root (`server.py` / `cli.py`). All external connector drivers and declarative service manifests live completely outside Core in the independent top-level `external/` package (`sourdough-external-connectors`), loaded strictly via `importlib.metadata.entry_points(group="sourdough.connectors")`:

```text
sourdough/
├── deploy/                               # Immutable OCI packaging & one-command deployment manifests
│   ├── control-plane.Dockerfile          # Plane 1 OCI image (sourdough-server: Core OS + Shift Orchestration + Dual-Listener Proxy)
│   ├── agent-sandbox.Dockerfile          # Plane 2 portable OCI image (sourdough-agent: acpx + ACP adapters + Codex/Claude/Gemini CLIs + sd CLI + sourdough_client + git + python3)
│   ├── docker-compose.yml                # One-command local provisioning (two-network isolation, :8000/:8080, OpenShell / restricted Docker socket proxy, /data, /run/secrets, opt-in --profile postgres, --profile nats, --profile otel)
│   └── .env.example                      # Externalized deploy-time bindings (instance_id, ports, volume, secret paths, DATABASE_URL, NATS_URL)
├── src/sourdough/
│   ├── py.typed                          # PEP 561 strict typing marker
│   ├── foundation/                       # Tier 0: Pure cross-layer contracts, RuntimeConfig, errors, scrubbing, telemetry, Port 3 StateStore impl
│   │   ├── contracts/                    # ALL cross-layer Protocols & immutable DTOs (zero Tier 1 imports)
│   │   │   ├── sandbox.py                # Port 1: SandboxRuntime (7 compute-only methods), SandboxSpec, explicit-argv no-stdin ExecRequest
│   │   │   ├── repos.py                  # Port 2: RepoStore (single-repo LocalGit default | GitHub swappable; zero host-path fields in RepoMountSpec)
│   │   │   ├── state.py                  # Port 3: UnitOfWork composing bounded-context Stores (AgentStore, PolicyStore, SchedulerStore, CollabStore, ConnectorStore, AuditStore, LedgerStore, BoardStateStore)
│   │   │   ├── state_models.py           # Canonical StateStore record DTOs and input models
│   │   │   ├── secrets.py                # Port 4: SecretStore (pure secret CRUD/resolve) & MaskedSecret
│   │   │   ├── events.py                 # Port 5: EventTransport & EventEnvelope (dot-delimited topics, dedupe_key)
│   │   │   ├── execution.py              # ShiftRunner, AgentAdapter, SessionStore (closes company/ ⊥ agent/ DIP)
│   │   │   ├── admin.py                  # Frozen :8080 Admin response DTOs (REQ-REF-13)
│   │   │   ├── proxy.py                  # ActionDispatcher, PauseGuard, UsageSink, WebhookIngress, AdminHandler (closes runtime/proxy/ ⊥ company/ DIP)
│   │   │   ├── connector.py              # ConnectorAdapter, HttpClient (SSRF-enforced), AuthContext, OAuthConfig, NormalizedInboundEvent, ConnectorViewSpec
│   │   │   └── types.py                  # Canonical AGENT_ID_PATTERN / AGENT_ID_RE identifier validation
│   │   ├── config.py                     # RuntimeConfig (Pydantic v2 extra="forbid", single repo block, base_hash CAS, RFC 7396 Merge Patch, llm.rate_cards, sandbox_proxy, admin_ingress)
│   │   ├── config_patch.py               # RFC 7396 JSON Merge Patch & replace_paths guard helpers
│   │   ├── errors.py                     # Typed SourdoughError domain exception hierarchy & 11 canonical action error codes
│   │   ├── inbox_payload.py              # Canonical Tier 0 inbox payload envelope codec & bucket classifier (REQ-REF-13)
│   │   ├── work_branches.py              # Canonical Tier 0 work/* branch-link & directional alias normalizer (REQ-REF-13)
│   │   ├── scrubbing.py                  # Shared secret redaction processor (scrub_text / scrub_value — decoupled from SecretStore backends)
│   │   ├── telemetry.py                  # OpenTelemetry API/SDK (OTLP + gen_ai.* SemConv) & structlog JSON bootstrap wired to scrubbing.py
│   │   ├── topics.py                     # Dot-delimited topic matcher & wildcard validator
│   │   └── storage/                      # Port 3 Impl: SQLAlchemy 2.0 Core + Alembic migrations (19 Core tables; SQLite WAL | PostgreSQL; WriterLease flock)
│   ├── sdk/                              # Plane 2 Agent-Native Toolkit (stdlib-only; zero Plane 1/DB imports; installed inside sourdough-agent OCI image)
│   │   ├── cli.py                        # `sd` binary (`sd actions`, `sd describe`, `sd call --json|--file|--stdin --dry-run --fields`; pure JSON stdout)
│   │   ├── client.py                     # `sourdough_client` (~50-line stdlib HTTP client for Native Python Code Mode)
│   │   └── verify.py                     # `sd verify` deterministic Plane 2 `.sourdough/checks.json` check runner (`shell=False`, 16 KiB cap)
│   ├── runtime/                          # Tier 1A: Pluggable Infrastructure Drivers + Dual-Listener Proxy (imports foundation/ ONLY)
│   │   ├── sandbox/                      # Port 1 Impl: openshell.py (default), docker.py (restricted socket proxy), docker_exec.py, docker_http.py, registry.py (fail-closed)
│   │   │   ├── openshell.py
│   │   │   ├── docker.py
│   │   │   ├── docker_exec.py
│   │   │   ├── docker_http.py
│   │   │   └── registry.py
│   │   ├── repos/                        # Port 2 Impl: local_git.py, github.py, branches.py, git_sync.py, git_reconcile.py, pre_receive.py, skill_gate.py, registry.py
│   │   │   ├── local_git.py
│   │   │   ├── github.py
│   │   │   ├── branches.py
│   │   │   ├── git_sync.py
│   │   │   ├── git_reconcile.py
│   │   │   ├── pre_receive.py
│   │   │   ├── skill_gate.py
│   │   │   └── registry.py
│   │   ├── secrets/                      # Port 4 Impl: file.py (/run/secrets/*), env.py, keychain.py (scoped), registry.py
│   │   ├── events/                       # Port 5 Impl: sql.py (transport-private event_stream), nats.py (nats-py + event_outbox relay), registry.py
│   │   └── proxy/                        # Dual-Listener Control Plane Proxy (Starlette + uvicorn + httpx — NOT a driver port)
│   │       ├── server.py                 # Dual ASGI entrypoints (:8000 sandbox_proxy on internal net | :8080 admin_ingress on egress net, RFC 9457, SSE)
│   │       ├── tokens.py                 # In-memory ShiftTokenRegistry (CSPRNG 256-bit, SHA-256 digests, instant revoke)
│   │       ├── actions.py                # Stateless :8000 JSON Action routes (GET /v1/actions, GET /v1/actions/{action}, POST /v1/actions/call)
│   │       ├── body.py                   # Bounded HTTP body reader & dataclass_to_json_response serializer
│   │       ├── llm.py                    # Per-provider transparent LLM Proxy (header normalization, API key / lock-serialized OAuth refresh, shift usage sink)
│   │       ├── llm_codec.py              # LLM proxy header normalization & token extraction codecs
│   │       ├── llm_usage.py              # Shift LLM usage & peak_context_tokens accumulator
│   │       ├── git.py                    # Single-Repo Git Proxy (/v1/git/repo.git/*): ShiftToken auth, native pre-receive path/size gate, SecretStore upstream auth
│   │       ├── admin.py                  # :8080 Admin API core routes (/v1/admin/status, config, bootstrap, export, actions/call, SSE)
│   │       ├── admin_audit.py            # :8080 /v1/admin/{audit,outbox,ledger,usage,repos} routes
│   │       ├── admin_connectors.py       # :8080 /v1/admin/connectors*, /v1/webhooks/*, /v1/connectors/*/views/* routes
│   │       ├── admin_production.py       # :8080 /v1/admin/{overview,digest,board/ack,briefings,inbox,shifts,work/approve} routes
│   │       └── admin_security.py         # :8080 CORS, bearer token auth & AdminActorGuardMiddleware
│   ├── agent/                            # Tier 1B: Shift Execution & Adapters (imports foundation/ ONLY; zero DB or SecretStore imports)
│   │   ├── state_dir.py                  # AgentStateDir layout & Layer 1 global/system + 4 SKILL.md staging builders (outside /repo Git)
│   │   ├── sessions.py                   # Canonical JSONL SessionStore under <data_dir>/state/agents/<id>/sessions/
│   │   ├── consolidation.py              # Guardrailed Memory Consolidation (idle skip, 200-line/16KiB cap, >50% anti-wipeout guard)
│   │   ├── receipt.py                    # Boundary ACP NDJSON parser & ShiftReceipt builder (ParsedAgentOutput, parse_acp_ndjson)
│   │   ├── runner.py                     # ShiftRunner impl orchestrating SandboxRuntime, RepoStore, git_sync, & AgentAdapter (3-mode Steer)
│   │   └── adapters/                     # Unified AcpAdapter (acp.py via acpx --ttl 2 + drain, zero --mcp-config, for codex/claude/gemini) + extensible AgentAdapter Protocol
│   ├── company/                          # Tier 1C: Core Company OS (1 Instance = 1 Company; imports foundation/ + croniter ONLY)
│   │   ├── agents.py                     # AI employee registry (agents table incl. agent_dir, mission, immutable adapter/provider, fencing_token)
│   │   ├── access/                       # Dynamic Policy Engine (policies, policy_statements, policy_bindings, Permissions Boundary, pure evaluator)
│   │   ├── pause.py                      # External Operational Pause / Kill Switch (PauseGuard impl, strictly separate from IAM)
│   │   ├── audit.py                      # Append-only security & governance AuditService (audit_log + W3C trace_id correlation)
│   │   ├── events/                       # EventRouter (above Port 5 EventTransport: event_subscriptions, loop_depth, rate-limit, idempotent inbox)
│   │   ├── scheduler/                    # TimerScheduler (croniter), InboxCoordinator (single-shift lock & batching), ShiftTracker
│   │   ├── gateway.py                    # ActionGateway (ActionDispatcher impl: Pause -> Policy -> Tool-Repeat Guard -> 25 Core actions or ConnectorService, fuzzy hints)
│   │   ├── handlers/                     # Focused domain action handler modules (25 workflow-consolidated actions; zero monolithic god-files)
│   │   ├── connectors/                   # ConnectorService (atomic resolve-and-pin SSRF HttpClient, OAuth 2.1, connector_outbox + request_hash, webhooks, bounded LRU+TTL Read-Through cache, untrusted_external framing)
│   │   ├── context_vm.py                 # Work-scoped session lifecycle & context-pressure rollover tracker
│   │   ├── dispatch_consolidation.py     # Effectful consolidation digest/outcome/feedback loader & cursor advancer
│   │   ├── dispatch_inputs.py            # Pure shift input & consolidation threshold builders
│   │   ├── dispatcher.py                 # Async shift dispatcher invoking ShiftRunner Protocol + Startup Reconciliation
│   │   ├── identity_catalog.py           # Neutral 15-family x 26-color employee identity allocator (backed by identity_catalog_data.json)
│   │   ├── loop.py                       # ControlPlaneOrchestrator async run loop & periodic watchdog/reclaim sweeps
│   │   ├── wake_context.py               # Bounded <= 12 KiB State-Carrying Wake Context & Company Actionable Radar builder
│   │   ├── watchdog.py                   # Periodic $0 read-only HealthWatchdog emitting deduplicated company.health_alert events
│   │   ├── collab/                       # Work-Centric Collaboration Layer (work_items, work_entries, work_relations, elicitation, outcomes, PublishCoordinator)
│   │   ├── ledger/                       # Corporate General Ledger & AI Usage (ledger_accounts, ledger_transactions, ledger_entries, usage_records, settlement schema & guards)
│   │   └── admin/                        # AdminHandler impl (RFC 9457, SSE stream, bootstrap/export, config.get/patch, Board action reuse, projections)
│   └── server.py / server_wiring.py / cli.py # Tier 2: Single Composition Root (server.py + server_wiring.py, loading plugins via entry_points) & thin operator CLI
├── external/                             # Independent Top-Level Connector Package (sourdough-external-connectors; one-way DIP -> Tier 0 contracts/errors/ids ONLY)
│   ├── pyproject.toml                    # Declares [project.entry-points."sourdough.connectors"] (http_webhook, mcp, manifests)
│   ├── sdk/webhook_verify.py             # Shared raw-body HMAC & replay-window verification helpers (standard_webhooks, stripe_v1, github_sha256, hmac_sha256_header)
│   ├── drivers/http_webhook/             # Lean protocol driver (models.py, adapter.py, plugin.py — <= 300 LOC each)
│   ├── drivers/mcp/                      # Streamable HTTP MCP driver (protocol.py, transport.py, adapter.py, plugin.py — <= 300 LOC each)
│   └── connectors/                       # Declarative per-service manifests (github, nautilus_trader, mcp, http_webhook/manifest.json + loader.py)
├── templates/founding/                   # External Role-Free Day-0 Starter Bundle (team.yaml + starter CHARTER/AGENTS/agents/{ceo,finance}; never duplicated in live /repo)
├── apps/client/                          # Optional Board Client SPA (Phase 3 UI; consumes :8080 Admin API & SSE; connector UI under src/connectors/ & components/SchemaFormFields.tsx)
├── apps/desktop/                         # Attach-First Native SDK Zig WebView host (app.zon, build.zig, src/main.zig, src/watcher.zig)
├── tests/
│   ├── fakes/                            # Test-only doubles (FakeSandboxRuntime, FakeEventTransport, fake SDK clients — MUST NOT be imported by src/)
│   ├── contracts/                        # Shared Contract Test Suites for all 5 Ports + ConnectorAdapter (StateStore, SecretStore, SandboxRuntime, RepoStore, EventTransport, ConnectorAdapter)
│   ├── unit/                             # Deterministic offline unit suite + AST import-boundary guard (test_architecture.py)
│   └── flows/                            # Connected end-to-end pytest flow suites
└── evals/                                # Phase 2 external black-box async North-Star eval workbench (0 imports from src/sourdough/; simulators/, scenarios/, runs/report.json; never PR-blocking)
```

---

## 2. Package Dependency & Boundary Enforcement

All package import boundaries below MUST be enforced automatically in CI (`tests/unit/test_architecture.py`), and every driver or connector adapter MUST pass its backend-agnostic contract test suite under `tests/contracts/`.

| Package | Permitted Imports | Prohibited Dependencies |
|---|---|---|
| `foundation/` | Python stdlib, `pydantic`, `structlog`, `opentelemetry-api`; `foundation/storage/` ONLY MAY import `sqlalchemy` and `alembic`; `foundation/telemetry.py` ONLY MAY lazily import `opentelemetry-sdk` / OTLP exporters | `sdk/`, `runtime/`, `agent/`, `company/`, `external/`, `server`, `cli` |
| `sdk/` | Python stdlib ONLY (`urllib.request`, `json`, `argparse`, `os`, `sys`) | Any third-party package, `foundation/`, `runtime/`, `agent/`, `company/`, `external/`, `server`, `cli` |
| `runtime/` | `foundation/`, core ASGI/HTTP packages (`starlette`, `uvicorn`, `httpx`), lazy optional SDKs (`openshell`, `docker`, `githubkit`, `nats-py`) | `sdk/`, `agent/`, `company/`, `external/`, `server`, `cli`, `sqlite3`, `sqlalchemy`, raw secret persistence |
| `agent/` | `foundation/` (excluding `foundation/storage/` and `foundation/contracts/secrets`) | `sdk/`, `runtime/`, `company/`, `external/`, `server`, `cli`, `sqlite3`, `sqlalchemy`, `SecretStore`, ambient host paths |
| `company/` | `foundation/` (excluding `foundation/storage/`), `croniter` | `sdk/`, `runtime/`, `agent/`, **`external/` (100% prohibited)**, `server`, `cli`, `sqlite3`, `sqlalchemy`, hardcoded domain logic, direct sandbox/Git/MQ-broker/external-service SDK imports |
| `external/` (top-level package) | Python stdlib (no raw net/subprocess/sqlite), `pydantic`, `external.*`, `sourdough.foundation.{contracts (except secrets), errors, ids}` | `sdk/`, `runtime/`, `agent/`, **`company/` (100% prohibited)**, `foundation.storage`, `foundation.config`, `server`, `cli`, raw unguarded `httpx`/`urllib`/`socket`/`http.client` outbound sockets, `subprocess`, `SecretStore`, `MaskedSecret`, `sqlite3`, `sqlalchemy` |
| `server`, `cli` | `server.py`: Core tiers + `company/connectors/plugin_loader.py` (`importlib.metadata.entry_points("sourdough.connectors")`, **ZERO direct `external` imports**); `cli.py`: `:8080` Admin HTTP / `control.sock` client only (zero direct writable SQLite connections, `REQ-API-08`) | Direct `external` imports, business authorization decisions, hardcoded deployment-environment mode switches, ambient host directories, `evals/` |
| `evals/` | Python stdlib, HTTP/CLI test helpers, loopback service simulators (`evals/simulators/`) interacting strictly via public CLI / `:8080` Admin API / Git / read-only DB inspection (`REQ-EVAL-01`) | **Any `src/sourdough/` import (100% prohibited)**; conversely `src/sourdough/` MUST NEVER import `evals/` |

---

## 3. Verified Dependency Stack & Hash-Locked Supply-Chain Contract

Sourdough targets **Python >= 3.14** and enforces hash-verified CI installation (`.github/workflows/repository.yml`: `pip install --require-hashes -r requirements-dev.lock` followed by `pip install --no-build-isolation --no-deps .`).

### 3.1 Core & Optional Extras (`pyproject.toml`)

| Group | Pinned Constraints | License | Role |
|---|---|---|---|
| **Core (`[project.dependencies]`)** | `starlette>=1.0,<2`, `pydantic>=2.10,<3`, `httpx>=0.28,<1`, `uvicorn>=0.55.0,<1`, `sqlalchemy>=2.0,<3`, `alembic>=1.14,<2`, `croniter>=6.0,<8`, `structlog>=25.1,<27`, `opentelemetry-api>=1.30,<2` | MIT / BSD / Apache-2.0 | Dual-Listener Control Plane Proxy (`:8000` `/v1/actions*`, LLM Proxy, Git Proxy; `:8080` Admin API/SSE/Webhooks), Pydantic v2 `RuntimeConfig` & action schemas, `StateStore` (`SQLAlchemy 2.0 Core + Alembic`), deterministic cron scheduling (`TimerScheduler`), structured JSON logging, and OpenTelemetry instrumentation API |
| **Extra `openshell`** | `openshell>=0.1.11,<1` | Apache-2.0 | Default `SandboxRuntime` backend (gRPC `SandboxClient`, typed Protobuf `SandboxPolicy`, local Docker & Kubernetes drivers) |
| **Extra `docker`** | `docker>=7.2.0,<8` | Apache-2.0 | Hardened OCI fallback `SandboxRuntime` backend (connects via restricted Docker socket proxy) |
| **Extra `github`** | `githubkit>=0.17.1,<1` | MIT | Optional remote `RepoStore` backend (`AppInstallationAuthStrategy` / `TokenAuthStrategy`, REST & PR APIs; shares Plane 1 bare cache & native `pre-receive` gate) |
| **Extra `mcp`** | `mcp>=2.3.0,<3` | MIT | Optional MCP protocol helper extra (top-level `external/drivers/mcp/` uses Core's injected `HttpClient` with zero raw socket SDKs) |
| **Extra `postgres`** | `psycopg[binary]>=3.2,<4` | LGPL-3.0 | PostgreSQL driver for `SQLAlchemy 2.0 Core` `StateStore` (AWS RDS/Aurora, local `--profile postgres`, Kubernetes) |
| **Extra `nats`** | `nats-py>=2.9,<3` | Apache-2.0 | High-burst `NatsJetStreamTransport` backend for Port 5 `EventTransport` (`--profile nats` in Compose, standard on Kubernetes) |
| **Extra `otel`** | `opentelemetry-sdk>=1.30,<2`, `opentelemetry-exporter-otlp-proto-http>=1.30,<2` | Apache-2.0 | Optional OTLP trace/metric exporter when `OTEL_EXPORTER_OTLP_ENDPOINT` is configured (local zero-infra fallback uses `structlog` JSON + `AgentStateDir` JSONL) |
| **Extra `all`** | `sourdough[openshell,docker,github,mcp,postgres,nats,otel]` | — | Full packaged runtime extras bundle |

### 3.2 Lazy Optional SDK Imports & Lockfile Discipline
- Optional backend modules (`openshell.py`, `docker.py`, `github.py`, `external/mcp.py`, `nats.py`, `telemetry.py` OTLP exporter, PostgreSQL driver) MUST import third-party SDKs lazily inside the adapter class or factory so installing one extra never breaks imports for unrelated backends.
- Selecting a backend in `config.json` whose extra is absent MUST cause `is_available()` to return `(False, "<diagnostic install hint>")` and fail closed (`REQ-SBX-01`).
- Every dependency addition or version update MUST regenerate `requirements-dev.lock` with SHA-256 wheel and source hashes prior to merge.

---

## 4. Storage Kernel & Transactional Concurrency Contract

- **Bounded-Context `StateStore` Port (`SQLAlchemy 2.0 Core + Alembic`, `REQ-STATE-01..03`):**
  - Core Company OS modules interact exclusively through bounded-context Store Protocols under `UnitOfWork` (`foundation/contracts/state.py`); direct `sqlite3` or `sqlalchemy` imports outside `foundation/storage/` fail CI.
  - The standard Python implementation uses **`SQLAlchemy 2.0 Core`** (explicit typed `Table` definitions and SQL expressions; no implicit ORM lazy-loading) with **`Alembic`** versioned schema migrations supporting both `SQLite` (local base) and `PostgreSQL` (AWS EKS / server deployments), while allowing non-SQLAlchemy cloud actor stores (such as Durable Object SQLite) to swap in behind the identical bounded-context Protocols.
  - Single-writer SQLite deployments MUST acquire an exclusive `WriterLease` (`flock` at `<SOURDOUGH_DATA_DIR>/run/writer.lock`) prior to opening the single-writer engine, and apply `PRAGMA busy_timeout`, `PRAGMA journal_mode=WAL`, `PRAGMA synchronous=FULL`, `PRAGMA foreign_keys=ON`, `PRAGMA trusted_schema=OFF`, `STRICT` SQLite dialect tables, explicit `BEGIN IMMEDIATE` / `COMMIT` / `ROLLBACK` write transactions, and explicit `BEGIN DEFERRED` read-only transactions. All timestamps and minor-unit amounts MUST use `BigInteger` (`int64`) across SQLite and PostgreSQL.
  - Read-only projections MUST open independent read-only connections (`mode=ro`, `PRAGMA query_only=ON` on SQLite; `READ ONLY` transactions on PostgreSQL).
- **I/O Exclusion From Write Transactions:**
  - Write transactions MUST NOT remain open across model inference, sandbox `start_exec`, remote Git network I/O, or external connector dispatch.
  - External side effects marked `outbox_required` MUST follow Transactional Outbox (`Prepare`: commit `connector_outbox` `pending` -> `Dispatch`: invoke `ConnectorAdapter` outside transaction via SSRF-enforcing `HttpClient` and opaque `AuthContext` -> `Finalize / Reconcile`: new transaction committing outcome and emitting domain events).
