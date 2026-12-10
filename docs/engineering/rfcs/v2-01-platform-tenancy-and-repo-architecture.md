# RFC v2-01: Platform Architecture, Multi-Org Tenancy, PostgreSQL 100% Schema & Open-Core Repo Layout

- **Status:** Proposed
- **Target Delivery:** Milestone 1 (Surgical Deletion & Multi-Tenant Spine)
- **Depends On:** None (Root Specification)
- **Owning Wiki Pages (on merge):** `docs/README.md`, `docs/product/overview.md`, `docs/architecture/system-topology.md`, `docs/architecture/tenancy-and-data.md`

---

## 1. Purpose & Design Principles

Sourdough v1 assumed a single local daemon process owning a single company over a single SQLite file guarded by `flock`, paired with a local bare Git server, a double-entry accounting ledger, a native WebView desktop wrapper, and a custom black-box evaluation runner. Those premises prevent operating Sourdough as a true multi-organization autonomous company platform.

Sourdough v2 replaces that foundation around five non-negotiable architectural invariants:

1. **Multi-Tenant Organization Platform:** One human Account owns or participates in `0..N` independent autonomous Companies (Organizations). The client always focuses on **one active Company at a time** via a top-left Company Switcher (`/<company-slug>/*`), with zero cross-company blended screens and zero cross-tenant cache or event leakage.
2. **PostgreSQL 100% Single Database Engine:** PostgreSQL is the sole database engine across production, local development, and storage/API tests. Every tenant-owned table carries `company_id UUID NOT NULL` enforced by **PostgreSQL Row-Level Security (RLS)**. Durable trigger/outbox queues use `FOR UPDATE SKIP LOCKED`, real-time multi-replica SSE fan-out uses `LISTEN/NOTIFY`, and historical session recall uses native `tsvector` full-text search. SQLite, SQL dialect shims, and OS file locks are deleted completely.
3. **Vendor-Neutral Core with Open-Core Extension Seams:** Core architecture (`src/sourdough/`) follows pure system-design boundaries—never coupling domain logic to a single cloud host or commercial billing system. Production deployment targets (such as a Cloudflare reference deployment under `deploy/cloudflare/`) and optional commercial/enterprise extensions (`ee/` hook interfaces) plug cleanly into explicit Tier 0 Ports.
4. **Ruthless Deletion Before Addition:** Obsolete single-tenant, local-Git, SQL double-entry accounting, native desktop wrapper, and legacy evaluation subsystems are removed in Milestone 1 before building v2 features on top.
5. **Zero-Ratchet Quality Continuity:** Existing Python (Ruff, strict `mypy`, `pydantic.mypy`, 5-Port exception translation) and frontend (Biome v2, strict TypeScript with `noUncheckedIndexedAccess` and `exactOptionalPropertyTypes`, `@openboa/yogurt`, OpenAPI codegen) gates remain unconditionally enforced throughout v2.

---

## 2. Open-Core Monorepo & Package Topology

Sourdough adopts a **Single Open-Core Monorepo** layout so core engineering, migrations, OpenAPI generation, and end-to-end tests stay unified without multi-repo synchronization drift.

```text
sourdough/
├── src/sourdough/                    # Apache-2.0 / MIT Core — 100% functional self-host & local dev
│   ├── foundation/                   # Tier 0: Pure contracts, Ports, errors, scrubbing, WIdP crypto, config
│   │   ├── contracts/                # Pydantic / dataclass DTOs & Port protocols
│   │   ├── ports/                    # ComputeTarget, BlobStore, RelayTransport, BillingHook, IdentityProvider
│   │   ├── storage/                  # PostgreSQL engine, RLS session context, Alembic migrations, schema DDL
│   │   ├── workload_identity.py      # ES256 WIdP, IETF WAG, Cloud OIDC, GitHubAppTokenBroker
│   │   └── scrubbing.py              # Secret, URL userinfo/query, and prompt-injection detectors
│   ├── platform/                     # Tier 1: Accounts, OAuth/OIDC sessions, Companies (Orgs), Memberships, API keys
│   ├── integrations/                 # Tier 1: GitHub App custody, Capability Broker, 3-way projection manifests
│   │   ├── github/                   # Multi-repo registry, webhooks, Contents/PR API, pre-push gate
│   │   └── broker/                   # Upstream Remote MCP, OpenAPI/REST, OAuth 2.1, WAG token broker, SSRF
│   ├── company/                      # Tier 1: Domain-neutral Autonomous Company Engine
│   │   ├── governance/               # Dynamic IAM, Permissions Boundary, Bidirectional Hard Controls, Pause, Approvals
│   │   ├── finance/                  # AI/Compute usage metering, budget thermostat, financial pre-exec limits, FinancialPosture
│   │   ├── memory/                   # Bounded memory_blocks, Frozen Snapshot projector, PG FTS search, Dreaming
│   │   ├── sensory/                  # $0 Sensory Mesh, Channel Gateway, trigger dedupe, pace caps, 5-fail auto-pause
│   │   ├── execution/                # Automations, Workstreams, Missions, validation contracts, 2-stage verification
│   │   └── intelligence/             # 2-tier Company Readiness (L1-L5), Effectiveness, Qualitative Signals
│   ├── runtime/                      # Tier 1: Stateless ASGI API, SSE hub, Relay server, LLM proxy, Compute adapters
│   │   ├── api/                      # FastAPI routers (/api/v1/*, /webhooks/*, /relay/v1/*, /broker/v1/*, /llm/v1/*)
│   │   ├── compute/                  # DockerComputeTarget, ByomRelayComputeTarget, IsolationDrivers, ACP adapter
│   │   ├── llm/                      # Cache-aware session-sticky router, stream-silence guard, provider failover
│   │   └── secrets/                  # Encrypted DB envelope SecretStore + pluggable vault resolvers
│   ├── cli/                          # `sourdough` CLI (login, dev, org, compute connect, mission, status, widp)
│   └── server.py                     # Tier 2 Composition Root (wires Core + optional registered extensions)
├── apps/
│   └── client/                       # React 19 + TanStack Router/Query + @openboa/yogurt 4-Surface Living Web UI
├── deploy/                           # Thin, swappable deployment adapters (zero core imports!)
│   ├── local/                        # docker-compose.yml (PostgreSQL + local dev stack)
│   └── cloudflare/                   # Reference edge deployment (Workers Static Assets, Containers, DO Relay, Sandbox, R2)
├── ee/                               # Optional commercial/enterprise seam (never imported unconditionally by Core)
│   └── README.md                     # Interface contract for SAML/SCIM SSO, custom RBAC, compliance export, SaaS billing hooks
├── docs/                             # Evergreen wiki + active Proposed specs
├── scripts/                          # verify.py, export_openapi.py
└── tests/                            # Pure memory unit tests, real PostgreSQL rollback integration, loopback twins
```

### Extension Boundary Rules (Open-Core Discipline)
- **Strict One-Way Dependency:** `src/sourdough/` MUST NEVER statically import from `ee/` or `deploy/`. Extensions register solely through entry-point hooks (`BillingHook`, `EnterpriseAuthProvider`, `AuditExporter`, `ComputeTarget`) wired at `server.py` startup when present.
- **Zero Artificial Self-Host Cripping:** All core autonomous company capabilities—multi-org management, GitHub multi-repo custody, WIdP/WAG, Managed Docker + BYOM Relay, 3-mode execution, Readiness/Effectiveness/Signals, and the full 4-surface web UI—run completely unlocked under self-hosting and local development.
- **Commercial Separation:** Managed Cloud operations (hosted infrastructure automation, subscription billing, compute/inference credit metering) live either in a dedicated deployment repository importing this core image or behind `BillingHook`; enterprise compliance features (SAML/SCIM, custom RBAC policies, external immutable compliance sinks) live behind `ee/` seams.

---

## 3. Account Authentication & Organization RBAC

### 3.1 Identity Model
Sourdough eliminates password-storage liability by authenticating humans strictly through delegated external identity providers plus an explicit dev-only session mechanism:

| Auth Mode | Scope | Mechanism |
|---|---|---|
| **GitHub OAuth** *(Day-1 Default)* | Production & Local | OAuth 2.0 PKCE login via the Sourdough OAuth / GitHub App; minimizes friction between user sign-in and GitHub repository connection. |
| **Standard OIDC** *(Extensible)* | Production / Self-Host | Generic `user_identities(provider, provider_subject)` table supporting Google OIDC or enterprise OIDC issuers without schema changes. |
| **Dev-Local Login** | Development Only | Enabled ONLY when `SOURDOUGH_DEV_AUTH=true` AND bound to loopback (`127.0.0.1`/`localhost`); fails closed at startup if enabled in production mode. |

### 3.2 Session & Token Separation (Strict Plane Boundary)
Four completely distinct credential classes exist—none may ever substitute for another:
1. **Human Web Session (`sessions`):** Opaque 256-bit cryptographically random session ID stored hashed (`SHA-256`) in PostgreSQL, delivered as `HttpOnly; Secure; SameSite=Lax` cookie. Valid only on `/api/v1/*`.
2. **Company CLI / CI API Key (`api_keys`):** Scoped strictly to a single `(company_id, scopes_json)`, prefixed `sd_live_...`, stored hashed, revocable immediately.
3. **Compute Node Credential (`compute_nodes`):** Issued during `sourdough compute connect` enrollment; valid ONLY on `/relay/v1/*` WebSocket handshake for its owning `company_id`.
4. **Ephemeral Run Token (`run_token`):** Short-lived signed token bound to `(company_id, run_id, actor_workload_sub, compute_node_id, lease_epoch)` valid ONLY on `/broker/v1/*`, `/llm/v1/*`, and `/git-broker/v1/*`. Revoked in `0ms` upon run completion, heartbeat timeout, employee pause, or company pause.

### 3.3 Organization Human Roles (`company_memberships.role`)
- **`owner`:** Full organization control—modify Hard Controls, budgets, `COMPANY.md`, GitHub installations, delete company, manage members.
- **`board`:** Approve/reject high-impact exceptions, trigger `Operational Pause`, edit budgets/autonomy dials, direct Workstreams/Missions.
- **`operator`:** Steer Workstreams/Missions/Automations, inspect traces, manage compute nodes and non-privileged connectors; cannot relax Hard Controls or expand financial limits.
- **`viewer`:** Read-only access to `Live`, `Work`, `Intelligence`, and sanitized audit summaries.

---

## 4. PostgreSQL 100% Multi-Tenant Data Model

### 4.1 Multi-Tenant Isolation & PostgreSQL Primitives
Every request entering a company-scoped endpoint opens a PostgreSQL transaction and executes:

```sql
SET LOCAL app.company_id = '<uuid>';
SET LOCAL app.actor_type = 'human' | 'workload' | 'system';
```

Every tenant table enforces **PostgreSQL Row-Level Security**:

```sql
ALTER TABLE <tenant_table> ENABLE ROW LEVEL SECURITY;
ALTER TABLE <tenant_table> FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON <tenant_table>
    USING (company_id = current_setting('app.company_id', true)::uuid)
    WITH CHECK (company_id = current_setting('app.company_id', true)::uuid);
```

- **Cross-Tenant Defense-in-Depth:** Even if an application query omits `WHERE company_id = ...`, PostgreSQL returns zero rows and rejects cross-tenant writes at the storage engine boundary.
- **Zero-Broker Durable Queues:** `sensory_events` and `broker_outbox` use `SELECT ... FROM ... WHERE status = 'pending' AND available_at <= now() ORDER BY priority DESC, created_at ASC FOR UPDATE SKIP LOCKED LIMIT $1`—allowing safe horizontal scaling across multiple Control Plane replicas without Redis or RabbitMQ.
- **Zero-Broker Real-Time Fan-Out:** State transitions execute `SELECT pg_notify('company_events_' || replace(company_id::text, '-', ''), payload_json)` inside the committing transaction, ensuring SSE listeners only emit committed state and scale across replicas.

### 4.2 Complete Table Inventory (26 Focused PostgreSQL Tables)

#### Platform Plane (Global / Non-RLS — 6 Tables)
| Table | Key Columns | Purpose |
|---|---|---|
| `users` | `id UUID PK`, `email TEXT UNIQUE`, `display_name TEXT`, `avatar_url TEXT`, `created_at TIMESTAMPTZ` | Human accounts |
| `user_identities` | `id UUID PK`, `user_id FK`, `provider TEXT`, `provider_subject TEXT`, `UNIQUE(provider, provider_subject)` | GitHub OAuth / OIDC links |
| `sessions` | `id UUID PK`, `user_id FK`, `token_hash BYTEA UNIQUE`, `expires_at TIMESTAMPTZ`, `revoked_at TIMESTAMPTZ` | Human web sessions |
| `companies` | `id UUID PK`, `slug TEXT UNIQUE`, `name TEXT`, `status TEXT`, `hq_repo_id UUID NULL`, `hq_root_path TEXT NOT NULL DEFAULT '.sourdough'`, `starter_blueprint TEXT`, `operational_pause BOOLEAN NOT NULL DEFAULT false`, `pause_reason TEXT`, `hard_controls_json JSONB NOT NULL DEFAULT '{}'`, `created_at TIMESTAMPTZ` | Autonomous company organizations (orgs) |
| `company_memberships` | `company_id FK`, `user_id FK`, `role TEXT CHECK (role IN ('owner','board','operator','viewer'))`, `PK(company_id, user_id)` | Human RBAC per company |
| `api_keys` | `id UUID PK`, `company_id FK`, `created_by FK`, `name TEXT`, `key_prefix TEXT`, `key_hash BYTEA UNIQUE`, `scopes_json JSONB`, `expires_at TIMESTAMPTZ`, `revoked_at TIMESTAMPTZ` | Scoped CLI/CI credentials |

#### Tenant Plane (Every Table Has `company_id UUID NOT NULL REFERENCES companies(id) ON DELETE CASCADE` + RLS — 20 Tables)
| Group | Tables | Core Columns & Purpose |
|---|---|---|
| **GitHub Custody (2)** | `github_installations`, `github_repos` | GitHub App `installation_id`, account login, `repo_full_name`, `default_branch`, `role` (`hq`, `product`, `both`), `webhook_secret_ref`, `rulesets_snapshot_json`, `last_synced_sha` |
| **Employees & Identity (2)** | `employees`, `widp_keys` | Persistent employees (`id`, `slug`, `display_name`, `role_title`, `avatar_spec_json`, `workload_sub TEXT UNIQUE` immutable `wl_*`, `identity_claims_json`, `status`, `model_tier`); per-company active/retiring ES256 JWK key ring refs |
| **Governance & Approvals (3)** | `policies`, `approval_requests`, `audit_log` | Dynamic IAM / Permissions Boundaries (`effect`, `actions`, `resources`, `conditions_json`, `test_cases_json`), irreducible exception approvals (`kind`, `effect_class`, `semantic_diff_json`, `status`, `decision_note`), append-only scrubbed audit trail |
| **Integrations & Capabilities (3)** | `connectors`, `broker_outbox`, `compute_nodes` | Connected MCP/OpenAPI/Financial/Channel integrations (`kind`, `auth_kind`, `target_binding_json`, `effect_policies_json`, `financial_limits_json`, `allowed_hosts`, `allowed_auth_hosts`, `status`); transactional idempotent outbox (`SKIP LOCKED`); registered Docker pools & BYOM relay nodes (`node_id`, `isolation_mode`, `labels_json`, `role_hint`, `heartbeat_at`, `state`) |
| **Memory & Knowledge (2)** | `memory_blocks`, `session_index` | Bounded editable blocks (`scope`=`company`/`employee`/`workstream`, `owner_id`, `block_key`, `content_md`, `line_count`, `token_estimate`, `version` optimistic lock); PostgreSQL `tsvector` GIN-indexed searchable summaries & transcripts for `session_search` |
| **Sensory & Execution (5)** | `sensory_events`, `automations`, `workstreams`, `missions`, `execution_runs` | Deduplicated inbound triggers (`source`, `external_id`, `payload_json`, `status`, `available_at` with `SKIP LOCKED`); scheduled/reactive routines (`trigger_json`, `pace_cap_json`, `consecutive_failures`, `last_failure_reason`, `paused_reason`, `status`); persistent lead-owned workstreams (`lead_employee_id`, `presence_state`, `anchored_summary_json`); validation-first missions (`objective`, `validation_contract_md`, `features_json`, `milestones_json`, `status`); individual compute runs (`mode`, `parent_id`, `employee_id`, `is_ephemeral_worker`, `compute_node_id`, `model_profile`, `router_reason`, `active_tool_badge`, `status`, `lease_expires_at`, `trace_summary_json`) |
| **Artifacts, Economics & Intelligence (3)** | `work_artifacts`, `usage_records`, `intelligence_snapshots` | Deterministic artifact trail (`kind`=`github_pr`/`connector_effect`/`document`/`report`/`ledger_reconciliation`, `external_ref`, `verification_status`, `validator_report_json`, `rollback_ref`); AI/Compute cost & token attribution (`run_id`, `workstream_id`, `mission_id`, `employee_id`, `provider`, `model`, `input_tokens`, `cached_input_tokens`, `output_tokens`, `cost_usd`, `intent_category`, `router_reason`); versioned `readiness` (`L1–L5` + criteria results for previous-report grounding), `effectiveness`, `signals`, and normalized `financial_posture` snapshots |

*(Note: 6 Platform + 20 Tenant = **26 canonical PostgreSQL tables** total, replacing v1's 22 single-tenant SQLite tables while natively modeling Accounts, Multi-Org, Multi-Repo GitHub, Hybrid Compute, Bounded Memory, and 3-Mode Execution.)*

---

## 5. Switch-Only Multi-Company Routing & Isolation Contract

- **URL Contract:**
  - Unauthenticated: `/login`, `/oauth/callback`
  - Account-level (outside company context): `/account`, `/orgs/new`
  - Company-scoped (strictly single active org): `/<company-slug>` (`Live`), `/<company-slug>/work`, `/<company-slug>/intelligence`, `/<company-slug>/company`
- **API Contract:** All company-scoped HTTP endpoints live under `/api/v1/companies/{company_id}/...` (or resolve `{company_slug}` via validated membership middleware before opening the RLS-bound DB transaction).
- **Frontend Cache & Stream Isolation:**
  - Every TanStack Query key prefixes `["sourdough", companyId, ...]`.
  - Switching active company via the top-left Company Switcher (`Cmd+Shift+O`) closes the previous company's `EventSource`, clears non-account query namespaces, updates the active route to `/<new-slug>`, and establishes a fresh org-scoped SSE stream—guaranteeing zero stale cross-company state in memory or DOM.

---

## 6. Explicit v1 Deletion Manifest (Executed in Milestone 1)

Every single item below is **permanently deleted** in Milestone 1 rather than deprecated or hidden behind flags:

| Category | Exact Paths / Assets Deleted | Replacement in v2 |
|---|---|---|
| **SQL Double-Entry Ledger** | `src/sourdough/company/ledger/`, `src/sourdough/foundation/storage/schema_ledger.py` (`ledger_accounts`, `ledger_transactions`, `ledger_entries`), `stores_ledger.py`, `apps/client/src/workspaces/finance/CorporateLedger.tsx`, GAAP hero views | `company/finance/` (AI/Compute metering + budget thermostat + financial pre-exec limits + `FinancialPosture`) + external accounting/venue connectors (`v2-03`) |
| **Local Bare Git Custody** | `src/sourdough/runtime/repos/{local_git.py,direct_write.py,git_reconcile.py,git_sync.py,branches.py,verify_branch.py,registry.py}`, `runtime/proxy/git.py`, `apps/client/src/workspaces/repo/*` | `integrations/github/` 100% GitHub multi-repo custody (`v2-02`) |
| **SQLite & Single-Writer Lock** | `src/sourdough/foundation/storage/{writer_lease.py,dialect.py}`, SQLite engine branches & single-file DB configs | PostgreSQL 100% + RLS + `SKIP LOCKED` + `LISTEN/NOTIFY` (`v2-01`) |
| **Legacy Witness Evals** | `evals/` (`run_evals.py`, `witness.py`, simulators), `.github/workflows/evals-live.yml`, `tests/unit/test_evals_witness_and_harness.py`, `docs/engineering/testing-and-evals.md`, `D-11` | Clean v2 deterministic memory unit tests + real PostgreSQL rollback integration + loopback twins (`v2-06`) |
| **Native Desktop Wrapper** | `apps/desktop/` (Zig + WebView wrapper) | Web App (`apps/client`) + CLI (`sourdough`) |
| **Legacy Single-Company & Bloat UI** | `ConnectionScreen.tsx`, `localStorage` multi-URL switcher, `ExternalAppWorkspace.tsx` (custom JSON widget engine), `LivingFleetWorkspace.tsx` Spatial Floor (`floor`/`grid`) + `DeskMiniVisual.tsx`, exposed raw admin plumbing tabs (`AppsOutboxTab`, `SystemBackupTab`, `SystemPoliciesRecoveryTab`), 24 legacy query-param route shims | Account Auth + Top-Left Company Switcher + 4-Surface Living Company UI (`v2-06`) |

---

## 7. Acceptance Oracles (Milestone 1 Gate)

1. **PostgreSQL RLS Isolation Proof:** Creating two companies `acme` and `beta` under one account (and a third `gamma` under a second user) proves via real PostgreSQL integration tests that:
   - Setting `app.company_id = acme` can never read, update, or delete any row belonging to `beta` or `gamma` even with unscoped SQL queries;
   - User A receives `403`/`404` on every `/api/v1/companies/{gamma_id}/*` endpoint and SSE stream.
2. **Switch-Only Frontend Zero-Bleed Proof:** Switching from `acme` to `beta` via the Company Switcher closes `acme`'s SSE connection, flushes `acme` query state, and renders `beta` with zero stale payload leakage.
3. **Zero Deleted-Subsystem Footprints:** `git ls-files` confirms zero remaining files under `company/ledger/`, `evals/`, `apps/desktop/`, `writer_lease.py`, `dialect.py`, `local_git.py`, `ConnectionScreen.tsx`, and `ExternalAppWorkspace.tsx`, while `scripts/verify.py` passes 100% with Zero-Ratchet CI green.
