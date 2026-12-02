# Core Company OS Zero-Base Design Specification

Document Class: **Normative Domain & Runtime Design Specification** · Conventions: RFC 2119 (`MUST`, `MUST NOT`, `SHALL`, `SHOULD`, `MAY`) · [System Specification (`SPEC.md`)](../SPEC.md) · [Implementation Architecture](implementation-architecture.md) · [Code & Agentic SDLC Standards](code-standards.md) · [Design Conventions](../conventions.md) · [Glossary](../glossary.md)

This specification defines Sourdough's zero-base Core Company OS architecture, relational data contracts, authorization engine, and event-driven execution spine. Legacy schemas and pre-reboot tables are retired completely; every component below is designed from first principles for an autonomous AI-staffed company running on a Three-Plane architecture (`Control Plane`, `Execution Plane`, `Repository Plane`) with strict environment parity across local Docker Compose, Kubernetes, and cloud durable actors.

---

## Design Review Status & Roadmap Context

Design proceeds top-down, one bounded context at a time. Implementation MUST NOT begin until component boundaries and contracts are locked.

| Review Part | Scope | Status |
|---|---|---|
| **Part 1** | Single-Company Instance Model, `/agent` & `/company` Git vs. DB Partition, `agents` Identity & `ExecutionProfile`, External `Pause` Circuit Breaker, Dynamic Policy-Based Authorization (`policies`, `policy_statements`, `policy_bindings`), and Two-Layer Event Spine (`Port 6: EventTransport` + AI OS Wake Layer) | **LOCKED (Normative)** |
| **Part 2** | Domain-Neutral Company Collaboration Layer (`channels`, `channel_members`, `messages`, `work_items`, `work_dependencies`; dedicated `approvals` workflow intentionally omitted; external chat/tracker bridges kept strictly outside Core) | **LOCKED (Normative)** |
| **Part 3** | External Effects (`connectors`, Transactional Outbox) & OpenTelemetry-Based Activity Observability / Audit | Pending Review (Next) |
| **Part 4** | Two-Phase Double-Entry Accounting Ledger (`ledger_accounts`, `ledger_transactions`, `ledger_entries`) | Pending Review |
| **Part 5** | Shift Execution Lifecycle, CLI-First `AgentAdapter`, Control Plane Proxy, `SandboxRuntime`, `RuntimeConfig`, and `deploy/` Provisioning Verification | Pending Review |

---

## 1. Architectural Foundations & Ownership Partition (Part 1 — LOCKED)

### 1.1 Single-Company-Per-Instance & Declarative Company Configuration (`ADR-08`)
- **Objective:** Eliminate multi-tenant schema complexity inside a single Control Plane database while preserving strict organizational isolation and clean company-level governance guardrails.
- **Forces & Rejected Alternatives:** Threading `company_id` foreign keys and tenant-scoping filters through every table, index, and query duplicates isolation that `ADR-02` already guarantees at the instance boundary (`SOURDOUGH_DATA_DIR`, `SecretStore` scope, ingress route, and `instance_id` sandbox namespace). Disguising a company as a self-referencing row in an overloaded `principals` table obscures the boundary between company governance configuration and autonomous employee records.
- **Decision:** Enforce **one Company per deployed Control Plane instance (`1 Instance = 1 Company`)**. Co-located or clustered companies run as independent instances (`ADR-02`). Store company-level operational guardrails (company-wide deny rules, total daily/monthly spend caps, maximum concurrent shifts, reusable `ExecutionProfile` presets, and enabled `DomainPlugin` bindings) declaratively in `<SOURDOUGH_DATA_DIR>/config.json` (`RuntimeConfig`) and version the institutional mandate in `/company/CHARTER.md` (Git SSOT). Retire the legacy multi-tenant `company_id` column and `principals` table.
- **Consequences & Trade-Offs:**
  - *Gained:* Simpler, cleaner queries and indexes with zero cross-company data leakage risk inside one database; company configuration aligns naturally with externalized deploy-time bindings and future portable exports.
  - *Accepted Trade-Off:* Operating multiple distinct companies requires provisioning multiple isolated instances (automated declaratively by `deploy/`).

### 1.2 Strict Single-Owner Partition: Git (`RepoStore`) vs. ACID DB (`StateStore`) (`ADR-09`)
- **Objective:** Leverage native coding-agent fluency with Git/filesystems while preserving strict ACID invariants for locks, security, and accounting—without bidirectional sync bugs.
- **Forces & Rejected Alternatives:** Storing documents, skills, charters, and reports inside SQL blob tables and host artifact folders duplicates version control poorly and forces agents to interact through awkward CRUD wrappers instead of standard files and diffs. Conversely, running bidirectional sync between SQLite/PostgreSQL and flat Git files for the same mutable object causes lock races, tombstone corruption, and merge conflicts under concurrent multi-agent execution.
- **Decision:** Enforce a **strict single-owner partition** where every piece of state has **exactly one authoritative store** and zero bidirectional DB-to-Git mirroring of mutable entities:

| Ownership Layer | Authoritative Store | Owned State & Semantics | Exportability |
|---|---|---|---|
| **Company Configuration** | `<SOURDOUGH_DATA_DIR>/config.json` *(non-secret)* | Company guardrails, reusable `ExecutionProfile` presets, enabled `DomainPlugin` bindings, port/backend bindings. | 100% portable (secrets referenced strictly by opaque `SecretRef`, never stored raw). |
| **Company Shared Space (`/company`)** | Remote Git (`RepoStore`) | `CHARTER.md` (institutional purpose, hard rules, verifiable objective), shared code, research documents, audit reports, runbooks, and feature-branch PRs. **Replaces legacy `/workspace` and retires the legacy `artifact` DB table and `/data/artifacts/` directory.** | 100% portable via Git clone/bundle. |
| **Agent Personal State (`/agent`)** | Per-Agent Remote Git (`RepoStore`) | Employee persona, purpose, KPI, and operating rules (`AGENTS.md`), curated memory (`MEMORY.md`, `memory/`), and procedural skills (`skills/`). **Replaces legacy `/desk`.** | 100% portable per employee or full team bundle without ephemeral DB state or secrets. |
| **Control Plane ACID State** | `StateStore` (`SQLAlchemy 2.0 Core + Alembic`: SQLite WAL / PostgreSQL) | Exclusively state requiring linearizable ACID locks, tamper-proof authorization, event-driven wake queues, execution receipts, real-time messaging/work tracking, external outbox idempotency, and financial conservation. | Instance-local runtime & accounting record (never coupled to portable team DNA). |

- **Consequences & Trade-Offs:**
  - *Gained:* Zero split-brain sync between SQL and Git; agents operate natively on `/agent` and `/company` files; exporting a proven autonomous team in the future reduces cleanly to exporting Git repositories plus declarative config/policy manifests stripped of secrets and runtime IDs.
  - *Accepted Trade-Off:* Large binary datasets (such as raw tick-level market archives) MUST reside in dedicated external object storage or External Zone connectors rather than inside Git repositories or Core SQLite.

### 1.3 Employee Identity (`agents`), Uniform Sandbox, Dynamic Roles & Checks-and-Balances
- **Uniform Compute, Injected Identity:** Every employee executes on the **same generic, extensible `SandboxRuntime`**. Distinct employee identity and specialization emerge strictly from:
  1. The state injected into `/agent` (`AGENTS.md` defining current purpose/KPI/responsibilities, `skills/`, `MEMORY.md`),
  2. The dynamic authorization policies bound to the employee in `StateStore`, and
  3. The employee's bound `ExecutionProfile` preset.
- **No Pre-Baked Fixed Role Templates:** Sourdough MUST NOT hardcode fixed organizational role enums (such as `researcher`, `trader`, or `manager`) into Core Company OS code or schemas. Like an adaptive startup, roles, KPIs, and hiring evolve dynamically at runtime within delegated authority bounds.
- **Organizational Checks & Balances:** Verification and auditing of business outcomes (such as trading discipline, risk compliance, or strategy review) are performed by dedicated independent **Audit / Risk Employees** whose `/agent` KPI and read/alert permissions create mutual accountability toward the shared verifiable company objective—never solely by rigid hardcoded workflow scripts.
- **Decoupled `ExecutionProfile` Presets & Immutable Shift Snapshots:**
  - Reusable compute/model templates (`ExecutionProfile`) are declared in `config.json` (covering `adapter`, `provider`, `model`, `reasoning_effort`, `auth_mode`/`secret_ref`, `sandbox_image`, `resource_limits`, `tool_exposure`)—strictly infrastructure/compute presets, NEVER hardcoded organizational roles.
  - Updating an employee's `execution_profile_ref` (for example, upgrading to a newer frontier model or routing routine consolidation shifts to a lightweight preset) MUST NOT require retiring the employee or discarding `/agent` history.
  - Every executed row in `shifts` MUST capture an immutable `execution_profile_snapshot_json` (resolved adapter, provider, model, reasoning effort, and sandbox image digest) so audits and behavioral evaluations compare model performance accurately across shifts.
- **Board / Human Governance Separation:** Human `Board` / owner identities sit outside the AI employee table (`agents`) in company governance configuration. Actor identifiers across authorization, messaging, and events use explicit typed prefixes: `board:<id>`, `agent:<id>`, and `system`.
- **External Service Circuit Breaker (`Pause` Separation):** Operational emergency stops (`Pause`) are **external service control-plane circuit breakers / kill-switches** operating outside the authorization/IAM data model. When a `Pause` circuit breaker is engaged (`company:all`, `domain:<name>`, or `agent:<id>`), Control Plane immediately halts shift dispatch, revokes affected in-memory `ShiftToken`s (`0ms`), and fails closed on proxy routes without mutating authorization policies.

### 1.4 Authoritative `agents` Table Contract
All timestamps across Core Company OS schemas MUST use 64-bit signed integers (`BigInteger` nanoseconds since Unix epoch) and all monetary quantities MUST use 64-bit integer minor units (`BigInteger`) to guarantee identical behavior across SQLite and PostgreSQL.

| Table | Columns | Invariants |
|---|---|---|
| **`agents`** | `agent_id TEXT PK`, `display_name TEXT NOT NULL`, `agent_repo_ref TEXT NOT NULL`, `execution_profile_ref TEXT NOT NULL`, `daily_budget_minor BIGINT`, `fencing_token BIGINT NOT NULL DEFAULT 1`, `status TEXT NOT NULL CHECK (status IN ('active', 'retired'))`, `created_at_ns BIGINT NOT NULL`, `retired_at_ns BIGINT` | Tracks exclusively autonomous AI employees (never `board` or `system`). `fencing_token` increments monotonically on every shift claim, expiry reclaim, or retirement. MUST NOT store high-churn event consumer offsets (owned by `EventTransport` durable consumers). |

**Normative Requirements (`REQ-CORE-01`..`04`):**
- `REQ-CORE-01`: Each deployed Control Plane instance MUST govern exactly one Company; Core DB tables MUST NOT carry multi-tenant `company_id` columns.
- `REQ-CORE-02`: Core OS schemas and code MUST NOT hardcode fixed business role enums or duplicate `/agent`/`/company` Git documents into SQL content tables.
- `REQ-CORE-03`: Employee sandbox mounts MUST standardize on `/agent` (private personal Git working tree) and `/company` (shared company Git working tree).
- `REQ-CORE-04`: `Pause` circuit breakers MUST be enforced strictly by the operational service control layer prior to policy evaluation and dispatch, without polluting authorization tables.

---

## 2. Dynamic Policy-Based Authorization Engine (Part 1 — LOCKED, `ADR-10`)

### 2.1 Architectural Decision (`ADR-10`: Policy + 3-Tuple `policy_bindings` + Permissions Boundary)
- **Objective:** Support dynamic startup-style role creation, fine-grained contextual limits (ABAC conditions), time-bounded JIT elevation, and mathematically safe autonomous delegation/hiring without privilege escalation.
- **Forces & Rejected Alternatives:** Basic two-layer RBAC (`roles` + `role_permissions`) cannot express contextual guardrails (e.g., `environment == "paper"` and `notional_minor <= 100000`), forcing scattered ad-hoc `if` checks into action handlers. Without a maximum authority ceiling primitive, allowing an autonomous manager agent to create roles or hire new employees risks privilege escalation (granting itself or a subordinate broader access than it holds). Storing action patterns inside JSON array columns prevents indexed SQL auditing and partial tool-list evaluation. Using a 2-tuple attachment `(Subject, Policy)` forces duplicating entire policy documents whenever one reusable policy needs scoping to distinct channels or connectors (`channel:alpha` vs. `channel:beta`).
- **Decision:** Adopt a normalized **3-table dynamic policy engine** (`policies`, `policy_statements`, `policy_bindings`) implementing canonical **3-tuple `policy_bindings` `(Subject, Policy, Resource Scope)`**, explicit `deny` precedence, ABAC `condition_json`, time-bounded `jit_session` bindings, and **`boundary` (Permissions Boundary)** ceilings—evaluated by a pure, deterministic 5-step Functional Core evaluator (`<= 80` LOC) with zero hardcoded role enums.
- **Consequences & Trade-Offs:**
  - *Gained:* Zero privilege escalation during autonomous hiring/delegation (`child boundary ⊆ delegator effective authority ∩ delegator boundary`); 1-query SQL auditing of who holds any action; partial evaluation at Control Plane Proxy to strip unauthorized actions before LLM discovery; clean declarative policy export for team portability.
  - *Accepted Trade-Off:* Policy administration actions (`policy.create`, `policy.bind`) MUST execute subset verification against the caller's effective permissions and boundaries before committing.

### 2.2 Authoritative Authorization Tables (3 Normalized Tables)

| Table | Columns | Semantics & Constraints |
|---|---|---|
| **`policies`** | `policy_id TEXT PK`, `name TEXT UNIQUE NOT NULL`, `description TEXT NOT NULL DEFAULT ''`, `version BIGINT NOT NULL DEFAULT 1`, `created_by TEXT NOT NULL`, `created_at_ns BIGINT NOT NULL`, `updated_at_ns BIGINT NOT NULL` | Dynamically authored, reusable policy documents (e.g., `quant-research`, `paper-trading-ceiling`, `audit-readonly`). Zero hardcoded role enums. |
| **`policy_statements`** | `statement_id TEXT PK`, `policy_id TEXT NOT NULL FK(policies)`, `effect TEXT NOT NULL CHECK (effect IN ('allow', 'deny'))`, `action_pattern TEXT NOT NULL`, `resource_pattern TEXT NOT NULL DEFAULT '*'`, `condition_json TEXT NOT NULL DEFAULT '{}'` | Normalized individual rules (zero JSON action arrays). Supports dot-delimited action patterns (`trading.order.*`), resource patterns (`connector:paper-*`), and deterministic ABAC context predicates in `condition_json`. |
| **`policy_bindings`** | `binding_id TEXT PK`, `subject_id TEXT NOT NULL`, `policy_id TEXT NOT NULL FK(policies)`, `binding_kind TEXT NOT NULL CHECK (binding_kind IN ('identity', 'boundary', 'jit_session'))`, `resource_scope TEXT NOT NULL DEFAULT '*'`, `expires_at_ns BIGINT`, `revoked_at_ns BIGINT`, `granted_by TEXT NOT NULL`, `reason TEXT NOT NULL DEFAULT ''`, `created_at_ns BIGINT NOT NULL` | Canonical 3-tuple `(subject_id, policy_id, resource_scope)`. `identity` grants standing permissions (multiple composable bindings permitted); `boundary` sets an unpierceable maximum authority ceiling; `jit_session` requires non-null `expires_at_ns` for temporary time-bounded elevation. Index on `(subject_id, binding_kind)` where `revoked_at_ns IS NULL`. |

### 2.3 Deterministic 5-Step Authorization Evaluation Pipeline

```mermaid
flowchart LR
  Req["Evaluate(subject, action, resource, context, now)"] --> S0["0. Active Filter\nrevoked_at_ns IS NULL\nAND (expires_at_ns IS NULL OR expires_at_ns > now)"]
  S0 --> S1["1. Company Guardrail (Top-Level Deny)\nconfig.json company-wide deny policies"]
  S1 -->|"Matched Deny"| DENY["DENY"]
  S1 --> S2["2. Explicit Deny Always Wins\nAny active identity / boundary / jit_session\nstatement with effect='deny' matches"]
  S2 -->|"Matched Deny"| DENY
  S2 --> S3["3. Permissions Boundary Intersection\nIf >= 1 active boundary binding exists,\nEVERY active boundary MUST allow (action, resource, context)"]
  S3 -->|"Any boundary does not allow"| DENY
  S3 --> S4["4. Single-Binding Identity / JIT Allow\nAt least one active identity or jit_session binding\nmatches action, (resource_scope ∩ resource_pattern), and condition"]
  S4 -->|"Matched Allow"| ALLOW["ALLOW"]
  S4 -->|"No match (Default-Deny)"| DENY
```

**Normative Requirements (`REQ-AUTH-01`..`05`):**
- `REQ-AUTH-01` (**Pure Functional Evaluator**): Authorization evaluation MUST be implemented as a pure, side-effect-free function accepting `(request, active_bindings, company_guardrails, now_ns)` with zero I/O or wall-clock calls, verified by stateful property-based tests (`Hypothesis`).
- `REQ-AUTH-02` (**Default-Deny & Explicit-Deny Precedence**): Absence of a matching `allow` MUST return `DENY`. Any matching `deny` statement across company guardrails or active bindings (`identity`, `boundary`, `jit_session`) MUST override all `allow` statements unconditionally.
- `REQ-AUTH-03` (**Single-Binding Scope Containment**): A single active `policy_binding` MUST simultaneously match `action_pattern`, `resource_scope ∩ resource_pattern`, and `condition_json`. Permissions MUST NOT be combined across distinct bindings to satisfy action from binding A and resource scope from binding B.
- `REQ-AUTH-04` (**Non-Escalating Delegation & Hiring**): Non-Board actors creating or binding policies MUST NOT grant permissions exceeding their own effective permissions and active `boundary` ceilings. Every autonomously hired agent MUST inherit a `boundary` binding strictly contained within the hiring agent's effective authority and boundary.
- `REQ-AUTH-05` (**Partial Evaluation for Tool Discovery**): Control Plane Proxy (`/v1/gateway/capabilities`, `/mcp`) MUST partially evaluate active bindings and guardrails to omit unauthorized actions prior to exposing capability listings to any agent.

---

## 3. Event-First Always-On Spine & Port 6 `EventTransport` (Part 1 — LOCKED, `ADR-11`)

### 3.1 Architectural Decision (`ADR-11`: Generic `EventTransport` Port Below AI OS Wake Layer)
- **Objective:** Power proactive, always-on autonomous employees that wake from timers, peer messages, work assignments, and multi-source external domain events—while keeping the messaging transport cleanly swappable across local SQL, NATS JetStream, and cloud queues without entangling AI OS logic inside the broker.
- **Forces & Rejected Alternatives:**
  - Coupling AI Company OS invariants (RBAC-governed subscriptions, single-active-shift locking, multi-event inbox batching, Pause catch-up coalescing, anti-self-wake, and `loop_depth` bounds) inside a SQL event table makes later migration to a dedicated broker (`NATS JetStream`) impossible without rewriting core orchestration.
  - Conversely, mandating a dedicated broker cluster (such as `NATS` or `Kafka`) in every minimal local deployment adds operational overhead and requires an outbox relay for ACID alignment with local SQLite/PostgreSQL mutations.
  - Real autonomous companies operate with 10+ concurrent employees and bursty multi-source external feeds (order fills, risk alerts, GitHub PR/CI webhooks, news alerts, timers). While raw millisecond market ticks (thousands to tens of thousands of messages/sec) MUST remain strictly in the External Zone (e.g., an isolated trading engine emitting filtered/aggregated domain events), Core Control Plane ingestion MUST cleanly absorb sustained tens-to-hundreds of events/sec and spikes without polluting or stalling the Control Plane DB.
  - Off-the-shelf Python task queues and workflow replay engines either lack SQLite support, rely on `pickle`/alpha rewrites, impose rigid function-replay determinism, or lack dynamic DB-governed topic subscriptions and per-agent multi-event inbox batching.
- **Decision:** Introduce **Port 6: `EventTransport`** as a strictly generic, pluggable MQ transport layer containing **zero AI Company OS logic**, and place the **AI Company OS Wake & Dispatch Layer** (`TimerScheduler`, `SubscriptionRouter`, `InboxCoordinator`) strictly above it:
  1. **Layer 1 — `EventTransport` (Port 6, Pure MQ):** Carries immutable, dot-delimited `EventEnvelope` messages with publisher deduplication (`dedupe_key`) and durable pull consumers with explicit post-commit acknowledgments. Default local adapter: `SqlEventTransport` (zero extra infrastructure); scalable/high-burst adapter: `NatsJetStreamTransport` (`nats-py`, opt-in `--profile nats` in Compose and standard on Kubernetes); Edge adapter: `CloudflareQueueTransport`.
  2. **Layer 2 — AI OS Wake & Dispatch Layer (100% Transport-Agnostic):** Owns `timers` (delegating cron/timezone/DST evaluation strictly to `croniter`), RBAC-governed `event_subscriptions`, rate-limiting/coalescing of noisy external sources, idempotent `inbox` enqueue (`UNIQUE(agent_id, event_id)`), per-agent single-active-shift locking (`UNIQUE(agent_id) WHERE state = 'running'`), multi-event batching, and `shifts` execution receipts.
  3. **Eliminate Manual Per-Agent Event Cursors:** Stream consumption offsets are managed natively by the `EventTransport` durable consumer (`sourdough-router`), retiring per-agent `event_cursors` tables and removing hot-row cursor columns from `agents`.
- **Consequences & Trade-Offs:**
  - *Gained:* Zero AI OS logic leaked into MQ adapters; effortless 1:1 swap between local `SqlEventTransport` (0 extra containers) and `NatsJetStreamTransport` (absorbing high external event bursts before SQL); single-transaction local writes and outbox-guaranteed NATS writes; zero blocked MQ consumers during slow LLM shifts; end-to-end exactly-once inbox delivery via idempotent sink + explicit post-commit `ack()`.
  - *Accepted Trade-Off:* When `NatsJetStreamTransport` is selected, internal SQL mutations (`messages`, `work_items`, `work_dependencies`) publish via a minimal `event_outbox` relay (~30 LOC) using `Nats-Msg-Id = event_id` to guarantee zero dual-write loss.

### 3.2 Two-Layer Event Architecture

```mermaid
flowchart TB
  subgraph PROD["Event Producers (Internal + Multi-Source External)"]
    P_INT["Internal Company Mutations\n(messages · work_items · work_dependencies)"]
    P_TMR["TimerScheduler (croniter)\nPause Catch-Up Coalescing -> timer.due"]
    P_EXT["External Sources & Domain Engines\n(external trading engine fills/risk · PR/CI · webhooks · news)"]
  end

  subgraph L1["Layer 1: Port 6 — EventTransport (Pure MQ · Zero AI OS Logic)"]
    direction LR
    SQL_T["SqlEventTransport (Local Default)\nevent_stream table + asyncio.Event / Postgres LISTEN"]
    NATS_T["NatsJetStreamTransport (--profile nats / EKS)\nnats-py · JetStream Stream · Nats-Msg-Id dedupe\nDurable Pull Consumer (AckPolicy.EXPLICIT)"]
    CF_T["CloudflareQueueTransport (Edge)\nCloudflare Queues / Durable Object Alarms"]
  end

  subgraph L2["Layer 2: AI Company OS Wake & Dispatch Layer (100% Transport-Agnostic)"]
    ROUTER["SubscriptionRouter\n• Matches target_ids + RBAC event_subscriptions (* / >)\n• Enforces anti-self-wake, loop_depth < 6 & source rate-limit/coalescing\n• Atomic INSERT INTO inbox ... ON CONFLICT DO NOTHING\n• Calls MQ ack() IMMEDIATELY after DB commit (never waits for LLM Shift)"]
    INBOX["InboxCoordinator & Shift Lifecycle (ACID DB)\n• Single-active-shift lock: UNIQUE(agent_id) WHERE state = 'running'\n• Co-batches N queued events -> 1 Shift\n• Work Lease, fencing_token & Crash Reconciliation"]
  end

  P_INT -->|"SQL mode: same ACID tx\nNATS mode: thin event_outbox relay"| L1
  P_TMR -->|"publish(EventEnvelope)"| L1
  P_EXT -->|"NATS mode: direct publish (shields SQL from bursts!)"| L1
  L1 -->|"At-least-once durable pull\n(MQ owns consumer offset)"| ROUTER
  ROUTER -->|"Post-commit ack()"| INBOX
```

### 3.3 Port 6 Normative Contract (`src/sourdough/runtime/events/`)

```python
@dataclass(frozen=True, slots=True)
class EventEnvelope:
    """Universal, transport-agnostic immutable event envelope."""
    event_id: str                       # UUIDv7 / ULID
    topic: str                          # Dot-delimited subject (e.g. "message.posted", "trading.order.filled", "timer.due")
    source: str                         # Producer identifier (e.g. "core.messenger", "core.timer", "plugin.trading")
    actor_id: str | None = None         # Typed actor ("board:<id>" | "agent:<id>" | "system")
    resource_ref: str = ""
    target_ids: tuple[str, ...] = ()    # Direct recipient agent IDs (e.g. @mention, DM, assigned task, timer owner)
    dedupe_key: str | None = None       # Mapped 1:1 to NATS "Nats-Msg-Id" header & SQL UNIQUE constraint
    correlation_id: str = ""
    causation_id: str | None = None
    loop_depth: int = 0                 # Anti-infinite-loop hop counter
    occurred_at_ns: int = 0
    payload: Mapping[str, Any] = field(default_factory=dict)

class EventTransport(Protocol):
    """Port 6: Pluggable durable event transport (Zero AI Company OS domain logic)."""
    transport_name: str
    def is_available(self) -> tuple[bool, str | None]: ...
    async def publish(self, event: EventEnvelope) -> PublishReceipt: ...
    async def pull_consume(
        self,
        *,
        consumer_name: str,
        subject_filter: str,            # Dot-delimited wildcard filter (e.g. ">", "trading.>")
        batch_size: int,
        handler: Callable[[Sequence[EventEnvelope]], Awaitable[None]],
    ) -> ConsumerHandle: ...
```

### 3.4 AI OS Wake & Execution Tables (4 Normalized Tables)

| Table | Columns | Semantics & Invariants |
|---|---|---|
| **`event_subscriptions`** | `subscription_id TEXT PK`, `agent_id TEXT NOT NULL FK(agents)`, `label TEXT NOT NULL`, `subject_pattern TEXT NOT NULL`, `resource_filter TEXT`, `enabled BOOLEAN NOT NULL DEFAULT TRUE`, `assigned_by TEXT NOT NULL`, `created_at_ns BIGINT NOT NULL`, `updated_at_ns BIGINT NOT NULL`, `UNIQUE(agent_id, label)` | Dynamic topic subscriptions enabling proactive, always-on employees (e.g., `trading.order.*`, `company.pr.opened`). Supports **both self-registration and RBAC-authorized assignment by managers/peers** (`assigned_by`). Uses standard dot-delimited `*` (single token) and `>` (multi-token suffix) wildcards; bare `>` / `*` catch-all subscriptions MUST be rejected fail-closed. |
| **`timers`** | `timer_id TEXT PK`, `owner_agent_id TEXT NOT NULL FK(agents)`, `kind TEXT NOT NULL CHECK (kind IN ('once', 'recurring'))`, `label TEXT NOT NULL`, `due_at_ns BIGINT NOT NULL`, `cron_expr TEXT`, `interval_ns BIGINT`, `timezone TEXT NOT NULL DEFAULT 'UTC'`, `payload_json TEXT NOT NULL DEFAULT '{}'`, `status TEXT NOT NULL CHECK (status IN ('active', 'done', 'cancelled')) DEFAULT 'active'`, `fire_count BIGINT NOT NULL DEFAULT 0`, `created_by TEXT NOT NULL`, `created_at_ns BIGINT NOT NULL`, `updated_at_ns BIGINT NOT NULL` | Durable one-shot follow-ups and recurring schedules (cron parsed strictly via `croniter`, or fixed `interval_ns`). On fire, `TimerScheduler` MUST NEVER mutate `inbox` directly; it MUST publish `timer.due` (`target_ids=(owner_agent_id,)`) to `EventTransport`. Downtime or `Pause` catch-up MUST coalesce missed recurring intervals into a single due emission. |
| **`inbox`** | `item_id TEXT PK`, `agent_id TEXT NOT NULL FK(agents)`, `event_id TEXT NOT NULL`, `topic TEXT NOT NULL`, `event_payload_json TEXT NOT NULL`, `priority INTEGER NOT NULL CHECK (priority BETWEEN 0 AND 4)`, `state TEXT NOT NULL CHECK (state IN ('queued', 'running', 'batched', 'done', 'cancelled', 'dead_letter')) DEFAULT 'queued'`, `attempt_count INTEGER NOT NULL DEFAULT 0`, `next_attempt_at_ns BIGINT NOT NULL`, `shift_id TEXT`, `fencing_token BIGINT`, `lease_expires_at_ns BIGINT`, `last_error TEXT`, `created_at_ns BIGINT NOT NULL`, `updated_at_ns BIGINT NOT NULL`, `UNIQUE(agent_id, event_id)` | Idempotent delivery sink & per-agent concurrency lock. Enforces **`CREATE UNIQUE INDEX idx_inbox_one_running ON inbox(agent_id) WHERE state = 'running'`** (portable across SQLite & PostgreSQL) and partial active index **`WHERE state IN ('queued', 'running')`** to prevent index bloat. Co-claims up to `max_batch_size` queued sibling items (`1 running` + siblings `batched`) under one `(shift_id, fencing_token)`. |
| **`shifts`** | `shift_id TEXT PK`, `agent_id TEXT NOT NULL FK(agents)`, `fencing_token BIGINT NOT NULL`, `execution_profile_snapshot_json TEXT NOT NULL`, `sandbox_id TEXT`, `agent_before_sha TEXT`, `agent_after_sha TEXT`, `token_usage_json TEXT NOT NULL DEFAULT '{}'`, `status TEXT NOT NULL CHECK (status IN ('running', 'succeeded', 'failed', 'timed_out', 'paused', 'cancelled'))`, `error_code TEXT`, `started_at_ns BIGINT NOT NULL`, `finished_at_ns BIGINT` | Immutable execution receipt of every Shift. Captures exact resolved `ExecutionProfile` snapshot and `/agent` commit hashes for observability, crash recovery, and evaluation traceability. |

**Normative Requirements (`REQ-EVT-01`..`06`):**
- `REQ-EVT-01` (**Unified Event-First Wake Path**): All employee wakes—whether triggered by `timers`, messages, work updates, or external domain events—MUST traverse `EventTransport` -> `SubscriptionRouter` -> `inbox`. Producers MUST NOT enqueue directly into `inbox` or spawn shifts directly.
- `REQ-EVT-02` (**Transport Layer Purity**): `EventTransport` implementations (`SqlEventTransport`, `NatsJetStreamTransport`, `CloudflareQueueTransport`) MUST remain completely ignorant of `agents`, authorization policies, `inbox` batching, `Pause`, and `Shift` execution.
- `REQ-EVT-03` (**Dot-Delimited Subject & Dedupe Contract**): Event topics MUST use dot-delimited lowercase hierarchy (`domain.entity.verb`, wildcards `*` and `>`). Publisher retries MUST carry `dedupe_key` (`Nats-Msg-Id` in NATS JetStream; `UNIQUE` index in SQL).
- `REQ-EVT-04` (**Post-Commit Ack & Idempotent Sink**): `SubscriptionRouter` MUST commit idempotent `inbox` inserts (`ON CONFLICT (agent_id, event_id) DO NOTHING`) BEFORE invoking transport `ack()`, and MUST invoke `ack()` immediately after commit—NEVER holding MQ acknowledgments open across Shift LLM execution.
- `REQ-EVT-05` (**Loop, Self-Wake & Burst Protection**): `SubscriptionRouter` MUST drop events where `loop_depth >= 6`, MUST enforce anti-self-wake (an agent's own emitted event does not re-wake itself via broadcast subscription unless explicitly scheduled via `timers`), and MUST enforce configurable per-source rate-limiting/coalescing on noisy external sources.
- `REQ-EVT-06` (**Raw Telemetry Isolation**): High-frequency ephemeral data-plane feeds (such as raw millisecond market orderbooks or tick streams) MUST remain strictly in the External Zone; external engines MUST publish only filtered, business-meaningful domain events into Core `EventTransport`.

---

## 4. Domain-Neutral Company Collaboration Layer (Part 2 — LOCKED, `ADR-12`)

### 4.1 Architectural Decision (`ADR-12`: Minimal Threaded Messenger + Dependency-Aware Work Board)
- **Objective:** Enable high-efficiency, low-overhead peer collaboration, parallel execution, and independent peer review across autonomous employees in **any business domain** (quantitative research/trading, operations, content, legal, marketing, software engineering) without bureaucratic workflow overhead or domain-specific coupling.
- **Forces & Rejected Alternatives:**
  - *Chat-only collaboration* without a shared status board suffers context scroll-off across long autonomous horizons and duplicate-work collisions when multiple employees react to the same channel update.
  - *Unstructured flat channels* without threading or unread watermarks force waking employees to re-read noisy channel histories (severe token inflation and context bleed) and invite infinite polite AI-to-AI chatter loops.
  - *Over-normalized chat schemas* (splitting a 1:1 `channel_read_cursors` table with the identical primary key as `channel_members`, or adding a dedicated `message_mentions` table when `inbox` already stores wake deliveries) add unnecessary joins and write amplification for a single-company instance.
  - *Software-biased work schemas* (hardcoding fields like `git_ref`, `acceptance_criteria`, or short worker-style `claim_expires_at_ns` leases on multi-day company work items) couple Core Company OS to software engineering and erroneously unassign multi-shift work between shifts.
  - *Circular foreign keys* (`messages <-> work_items`), *legacy 2-step handoff state machines* (`offer -> accept`), *separate comment tables* duplicating messaging, *dedicated `approvals` workflow tables* duplicating Board channel/review/JIT-policy mechanisms, and *external chat/tracker columns* (`external_ref`) add premature complexity and coupling.
- **Decision:** Standardize Core Company Collaboration on **5 minimal, strictly domain-neutral tables** split cleanly across two decoupled primitives:
  1. **Threaded Team Messenger (3 tables: `channels`, `channel_members`, `messages`):** Normalized membership carrying the per-member unread watermark (`last_read_message_id`), single-level threads (`thread_root_id`), `@mention`-scoped direct wakes, anti-chatter-loop hop ceilings, and domain-neutral `links_json` references. Zero dependency on `work_items`.
  2. **Dependency-Aware Shared Work Board (2 tables: `work_items`, `work_dependencies`):** Clean 6-state lifecycle (`open`, `in_progress`, `in_review`, `blocked`, `done`, `cancelled`), optimistic CAS claiming (`version`, no premature work-item TTL lease), explicit dependency DAG (`work_dependencies` emitting `work.unblocked` automatically when blockers complete), universal `in_review` + optional `reviewer_id` supporting independent peer/audit verification across all domains, domain-neutral `links_json` & Markdown `description`, and a unidirectional link (`work_items.thread_root_id -> messages`) unifying task discussion into standard messenger threads (eliminating separate `work_comments` tables and circular FKs).
  3. **Deliberate Omissions:** Dedicated `approvals` tables are intentionally omitted from Core OS (Board escalations use `board` channels, `work_items` review, and direct `jit_session` policy bindings); external chat/issue-tracker integrations remain strictly optional External Zone bridge connectors with zero Core schema columns.
- **Consequences & Trade-Offs:**
  - *Gained:* Works identically across trading, research, marketing, legal, ops, and engineering companies; minimal 5-table footprint with zero circular FKs; prevents context bloat via unread watermarks and thread-scoped reads; prevents duplicate work via CAS claiming and dependency DAG auto-unblocking; supports organizational checks and balances natively via `in_review`.
  - *Accepted Trade-Off:* If an organization later needs a formal multi-stage approval workflow engine or external chat synchronization, those are introduced cleanly as additive extensions or External Zone connectors without disturbing Core collaboration primitives.

### 4.2 Collaboration & Independent Verification Flow

```mermaid
flowchart LR
  W1["Work Item W-1\n(status: done)"] -->|"work_dependencies resolved\n-> emit work.unblocked"| W2["Work Item W-2\n(Atomic CAS Claim -> in_progress)"]
  W2 <-->|"Unidirectional thread_root_id\n(Focused 1-level Messenger Thread)"| MSG["channels / messages\n(@mention wakes · unread cursor · loop_depth < 6)"]
  W2 -->|"Deliverables in links_json\nstatus: in_review -> emit work.review_requested"| REV["Independent Reviewer / Audit Employee\n(Wakes via event_subscriptions or reviewer_id)"]
  REV -->|"Critique in linked thread\nstatus -> in_progress"| W2
  REV -->|"Verified -> status: done\n-> emit work.unblocked"| W3["Downstream Work Item W-3"]
```

### 4.3 Authoritative Collaboration Tables (5 Normalized Tables)

#### A. Threaded Team Messenger (3 Tables)

| Table | Columns | Semantics & Indexes |
|---|---|---|
| **`channels`** | `channel_id TEXT PK`, `kind TEXT NOT NULL CHECK (kind IN ('board', 'project', 'direct'))`, `name TEXT UNIQUE NOT NULL`, `topic TEXT NOT NULL DEFAULT ''`, `visibility TEXT NOT NULL CHECK (visibility IN ('company', 'members')) DEFAULT 'members'`, `created_by TEXT NOT NULL`, `created_at_ns BIGINT NOT NULL`, `archived_at_ns BIGINT` | Company-wide (`board`), topic/initiative (`project`), and 1:1 (`direct`) channels. |
| **`channel_members`** | `channel_id TEXT NOT NULL FK(channels)`, `subject_id TEXT NOT NULL`, `role TEXT NOT NULL CHECK (role IN ('owner', 'member')) DEFAULT 'member'`, `last_read_message_id BIGINT`, `joined_at_ns BIGINT NOT NULL`, `updated_at_ns BIGINT NOT NULL`, `PRIMARY KEY (channel_id, subject_id)` | Normalized membership (zero JSON member arrays) co-locating the per-member unread watermark (`last_read_message_id`). Index on `(subject_id, channel_id)`. Waking agents query strictly `message_id > COALESCE(last_read_message_id, 0)` to bound context reads. |
| **`messages`** | `message_id BIGINT IDENTITY PK`, `channel_id TEXT NOT NULL FK(channels)`, `sender_id TEXT NOT NULL`, `thread_root_id BIGINT FK(messages)`, `body TEXT NOT NULL`, `mentions_json TEXT NOT NULL DEFAULT '[]'`, `links_json TEXT NOT NULL DEFAULT '[]'`, `created_at_ns BIGINT NOT NULL`, `edited_at_ns BIGINT` | Single-level threads (`thread_root_id IS NULL` for channel root messages; points strictly to a root message for thread replies—no nested sub-threads). Domain-neutral `links_json` holds references to `/company` files, reports, PRs, or external URIs. Indexes: `(channel_id, message_id DESC)` and partial `(thread_root_id, message_id ASC) WHERE thread_root_id IS NOT NULL`. Zero FK dependency on `work_items`. |

#### B. Dependency-Aware Shared Work Board (2 Tables)

| Table | Columns | Semantics & Indexes |
|---|---|---|
| **`work_items`** | `work_id TEXT PK`, `parent_id TEXT FK(work_items)`, `title TEXT NOT NULL`, `description TEXT NOT NULL DEFAULT ''`, `priority INTEGER NOT NULL CHECK (priority BETWEEN 0 AND 4) DEFAULT 2`, `status TEXT NOT NULL CHECK (status IN ('open', 'in_progress', 'in_review', 'blocked', 'done', 'cancelled')) DEFAULT 'open'`, `assignee_id TEXT FK(agents)`, `reviewer_id TEXT`, `created_by TEXT NOT NULL`, `links_json TEXT NOT NULL DEFAULT '[]'`, `thread_root_id BIGINT FK(messages)`, `version BIGINT NOT NULL DEFAULT 1`, `due_at_ns BIGINT`, `created_at_ns BIGINT NOT NULL`, `updated_at_ns BIGINT NOT NULL` | Universal domain-neutral work unit (Markdown `description`, generic `links_json`). Concurrent claiming uses optimistic CAS (`WHERE work_id = ? AND status = 'open' AND version = ?`). Unidirectional `thread_root_id` links discussion to a standard messenger thread (no separate `work_comments` table). Active partial index on `(status, priority, created_at_ns) WHERE status NOT IN ('done', 'cancelled')` and index on `(assignee_id, status)`. |
| **`work_dependencies`** | `work_id TEXT NOT NULL FK(work_items)`, `blocked_by_work_id TEXT NOT NULL FK(work_items)`, `PRIMARY KEY (work_id, blocked_by_work_id)`, `CHECK (work_id <> blocked_by_work_id)` | Explicit execution DAG (`work_id` cannot become ready until every `blocked_by_work_id` reaches `status = 'done'`). Writes MUST validate acyclicity fail-closed. Index on `(blocked_by_work_id, work_id)` to detect newly unblocked items in O(out-degree) when a blocker closes. |

**Normative Requirements (`REQ-COL-01`..`06`):**
- `REQ-COL-01` (**Domain Neutrality & Unidirectional Decoupling**): Core collaboration tables MUST remain 100% industry-neutral (using generic `links_json` and Markdown `description`, never software-only or trading-only columns) and MUST NOT contain external chat/tracker integration fields (`external_ref`). `messages` MUST NOT reference `work_items`.
- `REQ-COL-02` (**Context-Bounded Reading — Watermarks & Thread Scoping**): Channel reads MUST support incremental fetching strictly after `channel_members.last_read_message_id` and thread-scoped fetching (`message_id = root OR thread_root_id = root`) so waking agents never ingest unrelated channel noise. `thread_root_id` MUST reference a root message (`thread_root_id IS NULL`), forbidding multi-level thread nesting.
- `REQ-COL-03` (**Targeted Wakes & Anti-Chatter-Loop Guardrails**): Posting a message emits `message.posted` to `EventTransport`. Direct wake `target_ids` MUST include ONLY explicitly `@mention`ed members or DM counterparties (never waking all members of a multi-member channel by default). Consecutive AI-to-AI reply chains without human or external event input MUST stop at `loop_depth >= 6` (`REQ-EVT-05`). Delivering a message MUST NEVER grant authority or mutate work ownership implicitly.
- `REQ-COL-04` (**Atomic Work Claim & Sustained Ownership**): Claiming an unassigned `open` work item MUST enforce optimistic CAS on `version` (returning conflict on concurrent claim) and MUST refuse claiming items with unresolved `work_dependencies` unless explicitly overridden. Work ownership persists across shifts until explicitly completed, released, reassigned, or retired (no short TTL auto-unassignment).
- `REQ-COL-05` (**Acyclic Dependency Auto-Unblocking**): Adding an edge to `work_dependencies` MUST reject cycles fail-closed. When a `work_item` transitions to `done`, Control Plane MUST evaluate dependent rows in the same unit of work and emit `work.unblocked` for every dependent item whose remaining blockers have all reached `done`.
- `REQ-COL-06` (**Universal Peer Review & Event Emission**): Moving a `work_item` to `in_review` MUST emit `work.review_requested` (targeting `reviewer_id` if set, and routable via `event_subscriptions` for independent audit/review employees). Creating, assigning, or changing status of a `work_item` emits dot-delimited events (`work.created`, `work.assigned`, `work.status_changed`, `work.unblocked`, `work.review_requested`) through `EventTransport`.

---

## 5. Pending Component Design Reviews (Queued Context)

The following bounded contexts retain zero legacy assumptions and will be reviewed, finalized, and locked into this specification sequentially before implementation begins:

- **Part 3 (Next) — External Effects & OpenTelemetry Observability/Audit:** External `connectors`, Boundary A/B/C Transactional Outbox separation (`external_outbox`), and OpenTelemetry-native structured activity telemetry vs. queryable security audit trails.
- **Part 4 — Two-Phase Double-Entry Accounting Ledger:** Normalized `ledger_accounts`, `ledger_transactions` (`pending` -> `posted` | `voided`, compensating reversals only), and immutable `ledger_entries` (`SUM(debit) == SUM(credit)`).
- **Part 5 — Execution & Deployment Verification:** Shift execution state machine, CLI-first `AgentAdapter` (`/agent` + `/company` sync), Control Plane Proxy (`/v1/git/{agent|company}.git/*`, `/v1/llm/{provider}/*`), `SandboxRuntime`, `RuntimeConfig`, and `deploy/` one-command Compose / EKS / Cloudflare parity check.
