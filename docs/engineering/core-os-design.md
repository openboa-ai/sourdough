# Core Company OS Zero-Base Design Specification

Document Class: **Normative Domain & Runtime Design Specification** · Conventions: RFC 2119 (`MUST`, `MUST NOT`, `SHALL`, `SHOULD`, `MAY`) · [System Specification (`SPEC.md`)](../SPEC.md) · [Agent Internal Architecture](agent-design.md) · [Agent Interface & Admin API](interface-design.md) · [External Connectors & Data Sources](connector-design.md) · [Implementation Architecture](implementation-architecture.md) · [Code & Agentic SDLC Standards](code-standards.md) · [Design Conventions](../conventions.md) · [Glossary](../glossary.md)

This specification defines Sourdough's zero-base Core Company OS architecture, relational data contracts, authorization engine, event-driven execution spine, collaboration layer, external connector architecture, dual-plane observability and security audit contracts, double-entry corporate ledger, and Execution Plane proxy isolation. Every component is designed from first principles using universal software engineering terminology across a Three-Plane architecture (`Control Plane`, `Execution Plane`, `Repository Plane`) with strict environment parity across local Docker Compose, Kubernetes, and cloud durable actors.

---

## Design Review Status & Roadmap Context

All five bounded-context design parts are locked prior to Phase 1 implementation:

| Review Part | Scope | Status |
|---|---|---|
| **Part 1** | Single-Company Instance Model, Single-Repo `/repo` (`company/` & `agents/<id>/`) vs. DB 3-SSOT Partition, `agents` Identity & `ExecutionProfile`, External `Operational Pause (Kill Switch)`, Dynamic Policy Authorization (`policies`, `policy_statements`, `policy_bindings`), and Two-Layer Event Spine (`Port 5: EventTransport` + `Event Router` & `Scheduler`) | **LOCKED (Normative)** |
| **Part 2** | Domain-Neutral Work-Centric Collaboration Layer (`work_items`, `work_entries`, `work_relations` — supersedes original 5-table `ADR-12` via `ADR-41`..`ADR-44`; dedicated `approvals` workflow and free-form chat channels intentionally omitted; external chat/tracker bridges kept strictly outside Core) | **LOCKED (Normative)** |
| **Part 3A** | External Integration & Connector Adapter Layer (`foundation/contracts/connector.py` injecting SSRF-enforcing `HttpClient`, opaque `AuthContext`, and `OAuthConfig`; implementations strictly in `external/`; `ConnectorService`, `connectors`, `connector_outbox`) | **LOCKED (Normative)** |
| **Part 3B** | Dual-Plane Observability & Security Audit (OpenTelemetry `OTLP` + `gen_ai.*` Semantic Conventions + `foundation/scrubbing.py` + local JSONL fallback; append-only `audit_log` correlated by W3C `trace_id`) | **LOCKED (Normative)** |
| **Part 4** | Corporate Double-Entry Accounting Ledger, Shift AI Usage Records (`ledger_accounts`, `ledger_transactions`, `ledger_entries`, `usage_records`), Strict DIP External Contracts, and Role-Free Founding Separation-of-Duties Bootstrap | **LOCKED (Normative)** |
| **Part 5** | Execution Plane, Dual-Listener Proxy Isolation (`:8000` vs. `:8080`), Unified `:8000` JSON Action Interface (`sd` CLI + `sourdough_client`, `ADR-23`), Unified ACP Execution, `RuntimeConfig` & Local-to-Cloud `deploy/` Parity (`ADR-16`) | **LOCKED (Normative)** |

---

## 1. Architectural Foundations & Ownership Partition (Part 1 — LOCKED)

### 1.1 Single-Company-Per-Instance & Declarative Company Configuration (`ADR-08`)
- **Objective:** Eliminate multi-tenant schema complexity inside a single Control Plane database while preserving strict organizational isolation and clean company-level governance guardrails.
- **Forces & Rejected Alternatives:** Threading `company_id` foreign keys and tenant-scoping filters through every table, index, and query duplicates isolation that `ADR-02` already guarantees at the instance boundary (`SOURDOUGH_DATA_DIR`, `SecretStore` scope, ingress route, and `instance_id` sandbox namespace). Disguising a company as a self-referencing row in an overloaded `principals` table obscures the boundary between company governance configuration and autonomous employee records.
- **Decision:** Enforce **one Company per deployed Control Plane instance (`1 Instance = 1 Company`)**. Co-located or clustered companies run as independent instances (`ADR-02`). Store company-level operational guardrails (`admin_ids`, company-wide deny rules, maximum concurrent shifts, and reusable `ExecutionProfile` presets) declaratively in `<SOURDOUGH_DATA_DIR>/config.json` (`RuntimeConfig`) and version the institutional mandate in `/repo/CHARTER.md` (Git SSOT).
- **Consequences & Trade-Offs:**
  - *Gained:* Simpler, cleaner queries and indexes with zero cross-company data leakage risk inside one database; company configuration aligns naturally with externalized deploy-time bindings and future portable exports.
  - *Accepted Trade-Off:* Operating multiple distinct companies requires provisioning multiple isolated instances (automated declaratively by `deploy/`).

### 1.2 Strict 3-SSOT Partition: Single Git Repo (`RepoStore`) vs. ACID DB (`StateStore`) vs. Instance Config (`ADR-09`, `ADR-22`)
- **Objective:** Leverage native coding-agent fluency with Git/filesystems while preserving strict ACID invariants for locks, security, and accounting—with zero overlapping SSOTs and zero bidirectional sync bugs.
- **Forces & Rejected Alternatives:** Storing documents, skills, charters, and reports inside SQL blob tables and host artifact folders duplicates version control poorly and forces agents to interact through awkward CRUD wrappers instead of standard files and diffs. Conversely, running bidirectional sync between SQLite/PostgreSQL and flat Git files—or leaving a stale live `team.yaml` inside the running repository—causes dual-SSOT drift, lock races, and merge conflicts under concurrent multi-agent execution.
- **Decision:** Enforce a **strict 3-SSOT single-owner partition** where every piece of state has **exactly one authoritative store**, zero bidirectional DB-to-Git mirroring, and **one single Git repository per company (`/repo`)**:

| Ownership Layer | Authoritative Store | Owned State & Semantics | Exportability |
|---|---|---|---|
| **Instance Config & Secrets** | `<SOURDOUGH_DATA_DIR>/config.json` + `SecretStore` | Company guardrails, reusable `ExecutionProfile` presets, single `repo` backend binding, port/proxy bindings, and isolated credentials. | Non-secret config portable via opaque `SecretRef` (zero raw secrets). |
| **Single Company Git Repo (`/repo`)** | Single Git Repo (`RepoStore`: `LocalGitRepoStore` `/data/repo.git` default \| `GitHubRepoStore` swappable) | **Shared Space (`CHARTER.md`, root `AGENTS.md`, root `.agents/skills/`, `company/**`):** institutional purpose, shared conventions/skills, code, research, audit reports, runbooks (`work/<id>/<slug>` -> `company.publish`).<br>**Per-Employee Space (`agents/<id>/**`):** 100% employee-owned operating manual (`AGENTS.md`), curated memory (`MEMORY.md`, `memory/`), and procedural skills (`.agents/skills/`). Zero live `team.yaml` duplicate; Layer 1 rules & official mission stage outside `/repo` (`ADR-17`). | 100% portable via one `git clone`; combined with live DB definitions on demand via external `sourdough export` bundles (`ADR-25`). |
| **Control Plane ACID State** | `StateStore` (`SQLAlchemy 2.0 Core + Alembic`: SQLite WAL / PostgreSQL) | Exclusively state requiring linearizable ACID locks, live org roster (`agents` incl. `mission` & immutable `adapter`/`provider`), tamper-proof authorization, event-driven scheduling/inboxes, execution receipts, real-time collaboration, connector outbox idempotency, security audit, and financial conservation. | Instance-local runtime & accounting record (portable org/policy definitions exported cleanly outside the live repo via `sourdough export`). |

- **Consequences & Trade-Offs:**
  - *Gained:* Zero split-brain sync between SQL and Git; zero dual-SSOT drift; agents operate natively via standard `git` CLI inside `/repo` (`cwd = /repo/agents/<id>`); exporting a proven autonomous team combines both SSOTs cleanly on demand into an external bundle stripped of secrets and runtime logs.
  - *Accepted Trade-Off:* Large binary datasets MUST reside in dedicated external object storage or external services rather than inside Git repositories or Core SQLite.

### 1.3 Employee Identity (`agents`), Uniform Sandbox, Dynamic Roles & Operational Pause
- **Uniform Compute, Injected Identity:** Every employee executes on the **same generic, extensible `SandboxRuntime`**. Distinct employee identity and specialization emerge strictly from:
  1. The employee's immutable `(adapter, provider)` identity bound directly on `agents` at `agent.hire` (`ADR-18` — switching providers requires `agent.retire` + `agent.hire`),
  2. Company-assigned `agents.mission` staged read-only in Layer 1 outside `/repo` plus employee-owned `/repo/agents/<id>/` state (`AGENTS.md`, `.agents/skills/`, `MEMORY.md`, `memory/` — `ADR-17`, `ADR-22`), and
  3. The dynamic authorization policies bound to the employee in `StateStore`.
- **No Pre-Baked Fixed Role Templates:** Sourdough MUST NOT hardcode fixed organizational role enums into Core Company OS code or schemas. Like an adaptive organization, roles, KPIs, and hiring evolve dynamically at runtime within delegated authority bounds (Day-0 founding Executive + Finance/Accounting Separation of Duties ships strictly as an external declarative starter bundle under `templates/founding/`, `ADR-21`).
- **Organizational Checks & Balances:** Verification and auditing of business outcomes (such as operational discipline, risk compliance, or quality review) are performed by dedicated independent **Audit / Review Employees** whose mission and read/review permissions create mutual accountability toward the shared verifiable company objective—never solely by rigid hardcoded workflow scripts.
- **Decoupled `ExecutionProfile` Presets, Immutable Provider & Shift Snapshots:**
  - Reusable compute/model templates (`ExecutionProfile`) are declared in `config.json` (covering `adapter`, `provider`, `model`, `reasoning_effort`, `auth_mode`, `secret_ref`, `billing_mode`, `context_window_tokens`, `session_rollover_ratio`, optional `sandbox_image` override)—strictly infrastructure/compute presets, NEVER hardcoded organizational roles.
  - Updating an employee's `execution_profile_ref` is permitted strictly within the **same immutable `(adapter, provider)`** persisted on the `agents` row (for example, upgrading to a newer model version or adjusting reasoning effort or sandbox image without retiring the employee). Cross-provider profile updates MUST fail closed (`DomainRefused`, `REQ-AGT-03`), even if `config.json` profiles are edited later.
  - Every executed row in `shifts` MUST capture an immutable `execution_profile_snapshot_json` (resolved adapter, provider, model, reasoning effort, and sandbox image digest) so audits and behavioral evaluations compare model performance accurately across shifts.
- **Board / Human Governance Separation:** Human `Board` / owner identities sit outside the AI employee table (`agents`) in `config.json` (`company.admin_ids`). Actor identifiers across authorization, collaboration, and events use explicit typed prefixes: `board:<id>`, `agent:<id>`, and `system`.
- **External `Operational Pause (Kill Switch)` Separation:** Emergency operational stops (`Pause`) are **external operator kill switches** operating strictly outside the authorization/IAM data model. Engaging a kill switch (`company:all`, `connector:<name>`, or `agent:<id>`) immediately halts shift dispatch, revokes affected in-memory `ShiftToken`s (`0ms`), and fails closed on proxy routes without mutating authorization policies.

### 1.4 Authoritative `agents` Table Contract (`ADR-40`)
All timestamps across Core Company OS schemas MUST use 64-bit signed integers (`BigInteger` nanoseconds since Unix epoch) and all monetary quantities MUST use 64-bit integer minor units (`BigInteger`) to guarantee identical behavior across SQLite and PostgreSQL.

| Table | Columns | Invariants |
|---|---|---|
| **`agents`** | `agent_id TEXT PK`, `name TEXT NOT NULL`, `role TEXT NOT NULL DEFAULT ''`, `avatar_type TEXT NOT NULL DEFAULT ''`, `avatar_color TEXT NOT NULL DEFAULT ''`, `agent_dir TEXT UNIQUE NOT NULL`, `mission TEXT NOT NULL DEFAULT ''`, `adapter TEXT NOT NULL`, `provider TEXT NOT NULL`, `execution_profile_ref TEXT NOT NULL`, `fencing_token BIGINT NOT NULL DEFAULT 1`, `status TEXT NOT NULL CHECK (status IN ('active', 'retired'))`, `created_at_ns BIGINT NOT NULL`, `retired_at_ns BIGINT` | Tracks exclusively autonomous AI employees (never `board` or `system`). Enforces partial unique index **`uq_agents_active_name_lower` on `LOWER(name) WHERE status = 'active'`** (case-insensitive active uniqueness; retired names release back to the pool). `name`, `avatar_type`, and `avatar_color` are immutable once hired (`agent.update` rejects mutations with `DomainRefused`; `agent.hire` allocates maximally distinct neutral `(avatar_type, avatar_color)` tokens from `company/identity_catalog.py` with zero UI library imports, `ADR-07`). `role` is purely descriptive and mutable via `agent.update`; `company/access/` MUST NEVER reference `.role` (`ADR-10`, enforced mechanically by AST guard in `tests/unit/test_architecture.py`). `agent_dir` defaults to `agents/<agent_id>` inside `/repo`. `mission` is Control-Plane-governed and staged Read-Only in Layer 1 (`ADR-17`). `(adapter, provider)` is immutable once hired (`REQ-AGT-03`). `fencing_token` increments monotonically on every shift claim, expiry reclaim, or retirement. MUST NOT store high-churn event consumer offsets (owned by `EventTransport` durable consumers) or unenforced budget columns. Unified `AgentService.hire()` atomically provisions identity, policies, structured `/repo/agents/<id>/` Desk (`AGENTS.md`, `MEMORY.md`, `memory/daily/`, `memory/topics/`, `state/progress.json`, `.agents/skills/`), universal staggered 2-rhythm timers (`work-checkin` + `dreaming`), and scoped `agent.sync_conflict` subscription (`resource_filter="agent:<id>"`, `REQ-SYS-16`, `ADR-46`, `ADR-47`). `AgentService.retire()` cancels active timers and queued inbox items, destroys warm sandboxes, and alerts `ceo` with orphaned works. Reversible Alembic migration `0003_agent_identity` upgrades existing databases in place. |

**Normative Requirements (`REQ-CORE-01`..`04`):**
- `REQ-CORE-01`: Each deployed Control Plane instance MUST govern exactly one Company; Core DB tables MUST NOT carry multi-tenant `company_id` columns.
- `REQ-CORE-02`: Core OS schemas and code MUST NOT hardcode fixed business role enums or duplicate `/repo` Git documents into SQL content tables.
- `REQ-CORE-03`: Employee sandboxes MUST mount the single company repository at `/repo` with `cwd = /repo/agents/<agent_id>` (`ADR-22`), keeping Layer 1 rules and `agents.mission` strictly outside `/repo`.
- `REQ-CORE-04`: `Operational Pause (Kill Switch)` controls MUST be enforced strictly by the external operational service layer prior to policy evaluation and dispatch, without polluting authorization tables.

---

## 2. Dynamic Policy-Based Authorization Engine (Part 1 — LOCKED, `ADR-10`)

### 2.1 Architectural Decision (`ADR-10`: Policy + 3-Tuple `policy_bindings` + Permissions Boundary)
- **Objective:** Support dynamic startup-style role creation, fine-grained contextual limits (ABAC conditions), time-bounded temporary elevation, and mathematically safe autonomous delegation/hiring without privilege escalation.
- **Forces & Rejected Alternatives:** Basic two-layer RBAC (`roles` + `role_permissions`) cannot express contextual guardrails (e.g., `env == "test"` and `amount_minor <= 100000`), forcing scattered ad-hoc `if` checks into action handlers. Without a maximum authority ceiling primitive, allowing an autonomous manager agent to create policies or hire new employees risks privilege escalation. Storing action patterns inside JSON array columns prevents indexed SQL auditing and partial tool-list evaluation. Using a 2-tuple attachment `(Subject, Policy)` forces duplicating entire policy documents whenever one reusable policy needs scoping to distinct work items or connectors (`work:wrk_alpha` vs. `connector:billing_ops`). Splitting standing and time-bounded grants into separate `binding_kind` enum values is redundant when `expires_at_ns` already encodes permanence (`NULL`) vs. temporary elevation (`NOT NULL`).
- **Decision:** Adopt a normalized **3-table dynamic policy engine** (`policies`, `policy_statements`, `policy_bindings`) implementing canonical **3-tuple `policy_bindings` `(Subject, Policy, Resource Scope)`** with strictly two `binding_kind` values (`grant` | `boundary`), explicit `deny` precedence, ABAC `condition_json`, and **`boundary` (Permissions Boundary)** ceilings—evaluated by a pure, deterministic 5-step Functional Core evaluator (`<= 80` LOC) with zero hardcoded role enums.
- **Consequences & Trade-Offs:**
  - *Gained:* Zero privilege escalation during autonomous hiring/delegation (`child boundary ⊆ delegator effective authority ∩ delegator boundary`); 1-query SQL auditing of who holds any action; partial evaluation at Control Plane Proxy to strip unauthorized actions before LLM discovery; clean declarative policy export for team portability.
  - *Accepted Trade-Off:* Policy administration actions (`policy.create`, `policy.bind`) MUST execute subset verification against the caller's effective permissions and boundaries before committing.

### 2.2 Authoritative Authorization Tables (3 Normalized Tables)

| Table | Columns | Semantics & Constraints |
|---|---|---|
| **`policies`** | `policy_id TEXT PK`, `name TEXT UNIQUE NOT NULL`, `description TEXT NOT NULL DEFAULT ''`, `version BIGINT NOT NULL DEFAULT 1`, `created_by TEXT NOT NULL`, `created_at_ns BIGINT NOT NULL`, `updated_at_ns BIGINT NOT NULL` | Dynamically authored, reusable policy documents (zero hardcoded role enums). `version` provides optimistic CAS concurrency on policy updates. |
| **`policy_statements`** | `statement_id TEXT PK`, `policy_id TEXT NOT NULL FK(policies)`, `effect TEXT NOT NULL CHECK (effect IN ('allow', 'deny'))`, `action_pattern TEXT NOT NULL`, `resource_pattern TEXT NOT NULL DEFAULT '*'`, `condition_json TEXT NOT NULL DEFAULT '{}'` | Normalized individual rules (zero JSON action arrays). Supports dot-delimited action patterns (`connector.billing_ops.*`), resource patterns (`work:wrk_alpha`, `connector:mail_ops`), and deterministic ABAC context predicates in `condition_json`. |
| **`policy_bindings`** | `binding_id TEXT PK`, `subject_id TEXT NOT NULL`, `policy_id TEXT NOT NULL FK(policies)`, `binding_kind TEXT NOT NULL CHECK (binding_kind IN ('grant', 'boundary'))`, `resource_scope TEXT NOT NULL DEFAULT '*'`, `expires_at_ns BIGINT`, `revoked_at_ns BIGINT`, `granted_by TEXT NOT NULL`, `reason TEXT NOT NULL DEFAULT ''`, `created_at_ns BIGINT NOT NULL` | Canonical 3-tuple `(subject_id, policy_id, resource_scope)`. `grant` confers standing permissions (`expires_at_ns IS NULL`) or temporary JIT permissions (`expires_at_ns IS NOT NULL`, composable across multiple bindings); `boundary` sets an unpierceable maximum authority ceiling. Partial index on `(subject_id, binding_kind) WHERE revoked_at_ns IS NULL`. |

### 2.3 Deterministic 5-Step Authorization Evaluation Pipeline

```mermaid
flowchart LR
  Req["Evaluate(subject, action, resource, context, now)"] --> S0["0. Active Filter\nrevoked_at_ns IS NULL\nAND (expires_at_ns IS NULL OR expires_at_ns > now)"]
  S0 --> S1["1. Company Guardrail (Top-Level Deny)\nconfig.json company-wide deny rules"]
  S1 -->|"Matched Deny"| DENY["DENY"]
  S1 --> S2["2. Explicit Deny Always Wins\nAny active grant or boundary\nstatement with effect='deny' matches"]
  S2 -->|"Matched Deny"| DENY
  S2 --> S3["3. Permissions Boundary Intersection\nIf >= 1 active boundary binding exists,\nEVERY active boundary MUST allow (action, resource, context)"]
  S3 -->|"Any boundary does not allow"| DENY
  S3 --> S4["4. Single-Binding Grant Allow\nAt least one active grant binding\nmatches action, (resource_scope ∩ resource_pattern), and condition"]
  S4 -->|"Matched Allow"| ALLOW["ALLOW"]
  S4 -->|"No match (Default-Deny)"| DENY
```

**Normative Requirements (`REQ-AUTH-01`..`05`):**
- `REQ-AUTH-01` (**Pure Functional Evaluator**): Authorization evaluation MUST be implemented as a pure, side-effect-free function accepting `(request, active_bindings, company_guardrails, now_ns)` with zero I/O or wall-clock calls, verified by stateful property-based tests (`Hypothesis`).
- `REQ-AUTH-02` (**Default-Deny & Explicit-Deny Precedence**): Absence of a matching `allow` MUST return `DENY`. Any matching `deny` statement across company guardrails or active bindings (`grant`, `boundary`) MUST override all `allow` statements unconditionally.
- `REQ-AUTH-03` (**Single-Binding Scope Containment**): A single active `policy_binding` MUST simultaneously match `action_pattern`, `resource_scope ∩ resource_pattern`, and `condition_json`. Permissions MUST NOT be combined across distinct bindings to satisfy action from binding A and resource scope from binding B.
- `REQ-AUTH-04` (**Non-Escalating Delegation & Hiring**): Non-Board actors creating or binding policies MUST NOT grant permissions exceeding their own effective permissions and active `boundary` ceilings. Every autonomously hired agent MUST inherit a `boundary` binding strictly contained within the hiring agent's effective authority and boundary.
- `REQ-AUTH-05` (**Partial Evaluation for Action Discovery**): Control Plane Proxy (`GET /v1/actions` and `GET /v1/actions/{action}` consumed by `sd` CLI / `sourdough_client`, `ADR-23`) MUST partially evaluate active bindings and guardrails to omit unauthorized actions prior to exposing capability listings to any agent.

---

## 3. Event-First Always-On Spine & Port 5 `EventTransport` (Part 1 — LOCKED, `ADR-11`)

### 3.1 Architectural Decision (`ADR-11`: Generic `EventTransport` Port Below `Event Router` & `Scheduler`)
- **Objective:** Power proactive, always-on autonomous employees that wake from timers, peer messages, work updates, and multi-source external connector webhooks—while keeping the messaging transport cleanly swappable across local SQL, NATS JetStream, and cloud queues without entangling Company OS logic inside the broker.
- **Forces & Rejected Alternatives:**
  - Coupling Company OS invariants (policy-governed subscriptions, single-active-shift locking, multi-event inbox batching, Pause catch-up coalescing, anti-self-wake, and `loop_depth` bounds) inside a SQL event table makes later migration to a dedicated broker (`NATS JetStream`) impossible without rewriting core orchestration.
  - Conversely, mandating a dedicated broker cluster in every minimal local deployment adds operational overhead and requires an outbox relay for ACID alignment with local SQLite/PostgreSQL mutations.
  - Real autonomous companies operate with 10+ concurrent employees and bursty multi-source external feeds (external webhooks, alerts, PR/CI triggers, email events, timers). While raw high-frequency telemetry (such as millisecond streams at thousands of messages/sec) MUST remain strictly in external services, Core Control Plane ingestion MUST cleanly absorb sustained tens-to-hundreds of events/sec and spikes without stalling the Control Plane DB.
  - Generic Python task queues and workflow replay engines either lack SQLite support, rely on `pickle`/alpha rewrites, impose rigid function-replay determinism, or lack dynamic DB-governed topic subscriptions and per-agent multi-event inbox batching.
- **Decision:** Introduce **Port 5: `EventTransport`** as a strictly generic, pluggable MQ transport layer containing **zero Company OS logic**, and place the **`Event Router` & `Scheduler`** (`TimerScheduler`, `EventRouter`, `InboxCoordinator`) strictly above it:
  1. **Layer 1 — `EventTransport` (Port 5, Pure MQ):** Carries immutable, dot-delimited `EventEnvelope` messages (using `topic` uniformly across envelopes, subscriptions, and consumers) with publisher deduplication (`dedupe_key`) and durable pull consumers with explicit post-commit acknowledgments. Default local adapter: `SqlEventTransport` (zero extra infrastructure, owning its transport-private `event_stream` table); scalable/high-burst adapter: `NatsJetStreamTransport` (`nats-py`, opt-in `--profile nats` in Compose and standard on Kubernetes, with transport-private `event_outbox` relay); Edge adapter: `CloudflareQueueTransport`. **Transport-private adapter tables (`event_stream`, `event_outbox`) belong solely to `runtime/events/` and are NOT part of the 19 normalized Core OS domain tables.**
  2. **Layer 2 — `Event Router` & `Scheduler` (`company/events/`, `company/scheduler/`, 100% Transport-Agnostic):** Owns `timers` (delegating cron/timezone/DST evaluation strictly to `croniter`), policy-governed `event_subscriptions`, rate-limiting/coalescing of noisy external sources, idempotent `inbox` enqueue (`UNIQUE(agent_id, event_id)`), per-agent single-active-shift locking (`UNIQUE(agent_id) WHERE state = 'running'`), multi-event batching, and `shifts` execution receipts.
  3. **Eliminate Manual Per-Agent Event Cursors:** Stream consumption offsets are managed natively by the `EventTransport` durable consumer (`sourdough-router`), eliminating per-agent event cursor tables and removing hot-row cursor columns from `agents`.
- **Consequences & Trade-Offs:**
  - *Gained:* Zero Company OS logic leaked into MQ adapters; effortless 1:1 swap between local `SqlEventTransport` (0 extra containers) and `NatsJetStreamTransport` (absorbing high external event bursts before SQL); single-transaction local writes and outbox-guaranteed NATS writes; zero blocked MQ consumers during slow LLM shifts; end-to-end exactly-once inbox delivery via idempotent sink + explicit post-commit `ack()`.
  - *Accepted Trade-Off:* When `NatsJetStreamTransport` is selected, internal SQL mutations (`work_items`, `work_entries`, `work_relations`) publish via a minimal transport-private `event_outbox` relay (~30 LOC) using `Nats-Msg-Id = event_id` to guarantee zero dual-write loss.

### 3.2 Two-Layer Event Architecture

```mermaid
flowchart TB
  subgraph PROD["Event Producers (Internal + Multi-Source External)"]
    P_INT["Internal Company Mutations\n(work_items · work_entries · work_relations)"]
    P_TMR["TimerScheduler (croniter)\nPause Catch-Up Coalescing -> timer.due"]
    P_EXT["External Connector Triggers\n(POST /v1/webhooks/{name} or direct NATS publish)"]
  end

  subgraph L1["Layer 1: Port 5 — EventTransport (Pure MQ · Zero Company OS Logic)"]
    direction LR
    SQL_T["SqlEventTransport (Local Default)\nTransport-private event_stream + asyncio.Event / Postgres LISTEN"]
    NATS_T["NatsJetStreamTransport (--profile nats / EKS)\nnats-py · JetStream Stream · Nats-Msg-Id dedupe\nDurable Pull Consumer (AckPolicy.EXPLICIT)"]
    CF_T["CloudflareQueueTransport (Edge)\nCloudflare Queues / Durable Object Alarms"]
  end

  subgraph L2["Layer 2: Event Router & Scheduler (100% Transport-Agnostic)"]
    ROUTER["EventRouter (company/events/)\n• Matches target_ids + event_subscriptions (* / >)\n• Enforces anti-self-wake, causal loop_depth < max_loop_depth (12) + board.escalation & audit_log on drop, source rate-limit\n• Atomic INSERT INTO inbox ... ON CONFLICT DO NOTHING\n• Calls MQ ack() IMMEDIATELY after DB commit (never waits for LLM Shift)"]
    INBOX["InboxCoordinator & Shift Lifecycle (company/scheduler/)\n• Single-active-shift lock: UNIQUE(agent_id) WHERE state = 'running'\n• Debounced dispatch_coalesce_seconds batching (priority >= 1; priority 0 immediate)\n• Work Lease, fencing_token, Wake Context Snapshot & Crash Reconciliation"]
  end

  P_INT -->|"SQL mode: same ACID tx\nNATS mode: transport-private event_outbox relay"| L1
  P_TMR -->|"publish(EventEnvelope)"| L1
  P_EXT -->|"NATS mode: direct publish (shields SQL from bursts!)"| L1
  L1 -->|"At-least-once durable pull\n(MQ owns consumer offset)"| ROUTER
  ROUTER -->|"Post-commit ack()"| INBOX
```

### 3.3 Port 5 Normative Contract (`foundation/contracts/events.py` · `runtime/events/`)

```python
@dataclass(frozen=True, slots=True)
class EventEnvelope:
    """Universal, transport-agnostic immutable event envelope."""
    event_id: str                       # UUIDv7 / ULID
    topic: str                          # Dot-delimited topic (e.g. "work.commented", "connector.billing_ops.invoice.paid", "timer.due")
    source: str                         # Producer identifier (e.g. "core.collab", "core.scheduler", "connector.billing_ops")
    actor_id: str | None = None         # Typed actor ("board:<id>" | "agent:<id>" | "system")
    resource_ref: str = ""
    target_ids: tuple[str, ...] = ()    # Direct recipient agent IDs (e.g. @mention, DM, assigned work, timer owner)
    dedupe_key: str | None = None       # Mapped 1:1 to NATS "Nats-Msg-Id" header & SQL UNIQUE constraint
    correlation_id: str = ""
    causation_id: str | None = None
    loop_depth: int = 0                 # Anti-infinite-loop hop counter
    occurred_at_ns: int = 0
    payload: Mapping[str, Any] = field(default_factory=dict)

class EventTransport(Protocol):
    """Port 5: Pluggable durable event transport (Zero Company OS domain logic)."""
    transport_name: str
    def is_available(self) -> tuple[bool, str | None]: ...
    async def publish(self, event: EventEnvelope) -> PublishReceipt: ...
    async def pull_consume(
        self,
        *,
        consumer_name: str,
        topic_filter: str,              # Dot-delimited wildcard filter (e.g. ">", "connector.>")
        batch_size: int,
        handler: Callable[[Sequence[EventEnvelope]], Awaitable[None]],
    ) -> ConsumerHandle: ...
```

### 3.4 Event Router & Scheduler Tables (4 Normalized Tables)

| Table | Columns | Semantics & Invariants |
|---|---|---|
| **`event_subscriptions`** | `subscription_id TEXT PK`, `agent_id TEXT NOT NULL FK(agents)`, `label TEXT NOT NULL`, `topic_pattern TEXT NOT NULL`, `resource_filter TEXT`, `enabled BOOLEAN NOT NULL DEFAULT TRUE`, `assigned_by TEXT NOT NULL`, `created_at_ns BIGINT NOT NULL`, `updated_at_ns BIGINT NOT NULL`, `UNIQUE(agent_id, label)` | Dynamic topic subscriptions enabling proactive, always-on employees (e.g., `connector.billing_ops.invoice.*`, `work.review_requested`). Supports **both self-registration and policy-authorized assignment by managers/peers** (`assigned_by`). Uses standard dot-delimited `*` (single token) and `>` (multi-token suffix) wildcards; bare `>` / `*` catch-all subscriptions MUST be rejected fail-closed. |
| **`timers`** | `timer_id TEXT PK`, `agent_id TEXT NOT NULL FK(agents)`, `kind TEXT NOT NULL CHECK (kind IN ('once', 'recurring'))`, `label TEXT NOT NULL`, `due_at_ns BIGINT NOT NULL`, `cron_expr TEXT`, `interval_ns BIGINT`, `timezone TEXT NOT NULL DEFAULT 'UTC'`, `payload_json TEXT NOT NULL DEFAULT '{}'`, `status TEXT NOT NULL CHECK (status IN ('active', 'done', 'cancelled')) DEFAULT 'active'`, `fire_count BIGINT NOT NULL DEFAULT 0`, `created_by TEXT NOT NULL`, `created_at_ns BIGINT NOT NULL`, `updated_at_ns BIGINT NOT NULL`, `CHECK ((kind = 'once' AND cron_expr IS NULL AND interval_ns IS NULL) OR (kind = 'recurring' AND ((cron_expr IS NOT NULL AND interval_ns IS NULL) OR (cron_expr IS NULL AND interval_ns IS NOT NULL AND interval_ns > 0))))` | Durable one-shot follow-ups and recurring schedules (cron parsed strictly via `croniter`, or fixed `interval_ns`). `TimerScheduler` MUST remain strictly pure cron/interval (zero DB work-backlog inspection, `ADR-46`), skip non-active agents, preserve `fire_count` on `cancel`, and NEVER mutate `inbox` directly—publishing `timer.due` (or allowlisted `memory.consolidation_due`/`work.outcome_due`) with `target_ids=(agent_id,)` to `EventTransport`. Downtime or `Pause` catch-up MUST coalesce missed recurring intervals into a single due emission. |
| **`inbox`** | `item_id TEXT PK`, `agent_id TEXT NOT NULL FK(agents)`, `event_id TEXT NOT NULL`, `topic TEXT NOT NULL`, `event_payload_json TEXT NOT NULL`, `priority INTEGER NOT NULL CHECK (priority BETWEEN 0 AND 4)`, `state TEXT NOT NULL CHECK (state IN ('queued', 'running', 'batched', 'done', 'cancelled', 'dead_letter')) DEFAULT 'queued'`, `attempt_count INTEGER NOT NULL DEFAULT 0`, `next_attempt_at_ns BIGINT NOT NULL`, `shift_id TEXT`, `fencing_token BIGINT`, `lease_expires_at_ns BIGINT`, `last_error TEXT`, `created_at_ns BIGINT NOT NULL`, `updated_at_ns BIGINT NOT NULL`, `UNIQUE(agent_id, event_id)` | Idempotent delivery sink & per-agent concurrency lock. Enforces **`CREATE UNIQUE INDEX idx_inbox_one_running ON inbox(agent_id) WHERE state = 'running'`** (portable across SQLite & PostgreSQL) and partial active index **`WHERE state IN ('queued', 'running')`** to prevent index bloat. Co-claims up to explicit `max_batch_size` queued sibling items (`1 running` + siblings `batched`) under one `(shift_id, fencing_token)` and bounds rendered `shift_prompt.md` to `max_shift_prompt_bytes` (`32 KiB`, `REQ-CEXT-08`). |
| **`shifts`** | `shift_id TEXT PK`, `agent_id TEXT NOT NULL FK(agents)`, `fencing_token BIGINT NOT NULL`, `execution_profile_snapshot_json TEXT NOT NULL`, `sandbox_id TEXT`, `repo_before_sha TEXT`, `repo_after_sha TEXT`, `work_id TEXT FK(work_items)`, `session_scope TEXT NOT NULL DEFAULT 'ops'`, `status TEXT NOT NULL CHECK (status IN ('running', 'succeeded', 'failed', 'timed_out', 'paused', 'interrupted', 'cancelled'))`, `error_code TEXT`, `started_at_ns BIGINT NOT NULL`, `finished_at_ns BIGINT` | Immutable execution receipt of every Shift. Captures exact resolved `ExecutionProfile` snapshot, optional attributed `work_id` + `session_scope` (`ADR-41`, indexed on `(work_id, started_at_ns DESC)`), and `/repo` commit hashes for observability, per-work telemetry (`work.get` `execution_stats`), crash recovery, and evaluation traceability. AI token/model usage resides exclusively in `usage_records` (Part 4, zero duplication). |

**Normative Requirements (`REQ-EVT-01`..`06`):**
- `REQ-EVT-01` (**Unified Event-First Wake Path**): All employee wakes—whether triggered by `timers`, work entries/elicitations, work transitions, or external connector events—MUST traverse `EventTransport` -> `EventRouter` -> `inbox`. Producers MUST NOT enqueue directly into `inbox` or spawn shifts directly.
- `REQ-EVT-02` (**Transport Layer Purity**): `EventTransport` implementations (`SqlEventTransport`, `NatsJetStreamTransport`, `CloudflareQueueTransport`) MUST remain completely ignorant of `agents`, authorization policies, `inbox` batching, `Pause`, and `Shift` execution.
- `REQ-EVT-03` (**Dot-Delimited Topic & Dedupe Contract**): Event topics MUST use dot-delimited lowercase hierarchy (`domain.entity.verb`, wildcards `*` and `>`). Publisher retries MUST carry `dedupe_key` (`Nats-Msg-Id` in NATS JetStream; `UNIQUE` index in SQL).
- `REQ-EVT-04` (**Post-Commit Ack & Idempotent Sink**): `EventRouter` MUST commit idempotent `inbox` inserts (`ON CONFLICT (agent_id, event_id) DO NOTHING`) BEFORE invoking transport `ack()`, and MUST invoke `ack()` immediately after commit—NEVER holding MQ acknowledgments open across Shift LLM execution.
- `REQ-EVT-05` (**Causal Loop, Self-Wake, Burst & Coalescing Protection, `ADR-38`**): `ShiftPrincipal`, `ActionGateway`, and all Core event emitters MUST propagate `correlation_id`, `causation_id`, and `loop_depth = trigger_loop_depth + 1` (resetting `loop_depth` to `0` on exogenous Board, timer, consolidation, and external connector events). `EventRouter` MUST drop events where `loop_depth >= CompanyConfig.max_loop_depth` (default `12`), emit one deduplicated `board.escalation` (`source="core.router"`, `loop_depth=0`), and append an `audit_log` denial (`reason_code="loop_depth_exceeded"`). It MUST enforce anti-self-wake and configurable per-source external burst limits. `ControlPlaneOrchestrator` MUST apply `CompanyConfig.dispatch_coalesce_seconds` (default `2.0s`) maturity filtering to `priority >= 1` first-attempt inbox items while dispatching `priority == 0` Board directives immediately.
- `REQ-EVT-06` (**Raw Telemetry Isolation**): High-frequency ephemeral data-plane streams MUST remain strictly inside external services; external connectors MUST emit only filtered, business-meaningful events into Core `EventTransport`.

---

## 4. Domain-Neutral Work-Centric Collaboration Layer (Part 2 — LOCKED, `ADR-41`..`ADR-44`, Supersedes `ADR-12`)

### 4.1 Architectural Decision (`ADR-41`..`ADR-44`: Unified Work Graph, Typed Work Entries, Deadlock-Free Elicitation & Post-Completion Outcomes)
Full detailed change rationale and edge cases reside in [Work-Centric Collaboration (`work-centric-collaboration/spec.md`)](work-centric-collaboration/spec.md).
- **Objective:** Enable high-efficiency, low-overhead peer collaboration, parallel execution, mid-flight clarification (`elicitation`), independent peer review, and closed post-completion outcome learning across autonomous employees in **any business domain**—without dual-silo free-form channel noise, synthetic `#general` hijacking, or domain-specific coupling.
- **Forces & Rejected Alternatives:**
  - *Retaining free-form chat channels (`channels`, `channel_members`, `messages`, `collab.*`)* creates dual-silo fragmentation, context scroll-off, synthetic channel creation for work review feedback, and session fragmentation (`"ops"` vs. `work-<id>`).
  - *Splitting work into separate `initiatives`, `projects`, `issues`, `cycles`, and `teams` tables* multiplies schema surface, imposes human sprint cadences on 24/7 asynchronous agents, and conflicts with role-free authorization (`ADR-10`).
  - *Domain-biased work schemas* (hardcoding vertical-specific fields or short worker-style TTL leases on multi-day company work items) couple Core Company OS to one vertical and erroneously unassign multi-shift work between shifts.
  - *Dedicated `approvals` workflow tables* and *external chat/tracker columns* (`external_ref`) add premature complexity and coupling.
- **Decision:** Standardize Core Company Collaboration on **3 minimal, strictly domain-neutral tables** (`work_items`, `work_entries`, `work_relations` — reducing total Core schema from `20` to `18` tables with zero backward-compatibility shims):
  1. **Unified Work Graph (`work_items`):** Supports `kind IN ('initiative', 'work')` (server-enforced `parent_id` depth `<= 3`; `initiative` permitted only as root or child of another `initiative`), an 8-state execution lifecycle (`triage`, `open`, `in_progress`, `needs_input`, `in_review`, `blocked`, `done`, `cancelled`), orthogonal `health` (`on_track`, `at_risk`, `off_track`), orthogonal post-completion business evaluation (`outcome_status IN ('none', 'pending', 'exceeded', 'met', 'missed', 'mixed')`, `expected_outcome`, `outcome_summary`, `outcome_review_at_ns`, `completed_at_ns`), optimistic CAS (`version`), optional `idempotency_key`, universal `in_review` + independent `reviewer_id`, and generic `links_json` & Markdown `description`.
  2. **First-Class Typed Work Entries (`work_entries`):** Replaces broadcast channels with work-scoped typed remarks (`comment`, `elicitation`, `status_update`, `review_feedback`, `verification`, `outcome`, `escalation`), optional `idempotency_key`, 1-level `reply_to_entry_id`, targeted `mentions_json`, `links_json`, and structured `meta_json`. Powers `$0`-idle mid-flight `elicitation` (`in_progress -> needs_input` with Plane 1 DFS mutual-wait deadlock rejection and automatic resume on reply), `sd verify --post-thread` receipts, post-completion `outcome` records, and Work-projected Board Briefings (`GET /v1/admin/briefings`).
  3. **Typed Work Relations (`work_relations`):** Replaces `work_dependencies` with typed directed edges (`blocks`, `follows_up`, `relates_to`, `duplicates`), enforcing DFS DAG acyclicity on `blocks` and `follows_up` and automatic `work.unblocked` emission when all `blocks` predecessors reach `done`.
  4. **Deliberate Omissions:** Free-form chat channels (`channels`, `channel_members`, `messages`, `collab.*`), dedicated `approvals` tables, and external chat/issue-tracker columns are intentionally omitted from Core OS; external chat/tracker integrations remain optional `Connector`s outside Core.
- **Consequences & Trade-Offs:**
  - *Gained:* Works identically across any industry; minimal 3-table collaboration footprint (19 Core tables total with durable `board_state`); 100% of discussion, review feedback, elicitation, verification receipts, and business outcomes stay anchored to durable `work_id`s and isolated `work-<id>` sessions; exact per-work token/cost telemetry via `shifts.work_id -> usage_records`; closed outcome-to-`Memory Consolidation` learning loop.
  - *Accepted Trade-Off:* Legacy callers invoking retired `collab.*` actions receive deterministic `not_found` errors with self-correcting hints pointing to `work.comment`.

### 4.2 Work-Centric Collaboration, Elicitation & Outcome Flow

```mermaid
flowchart LR
  INIT["Initiative / Parent Work\n(kind: initiative | work; depth <= 3)"] -->|"work_relations(blocks)\n-> emit work.unblocked"| W2["Work Item W-2\n(work.assigned -> CAS Claim -> in_progress)"]
  W2 -->|"work.comment(elicitation, await_input=true)\nDFS deadlock check -> status: needs_input ($0 idle)"| PEER["Colleague or Board\n(work.input_requested)"]
  PEER -->|"work.comment(reply_to_entry_id)\n-> status: in_progress + work.input_provided"| W2
  W2 -->|"Deliverables in links_json + sd verify\nstatus: in_review -> emit work.review_requested"| REV["Independent Reviewer / Audit Employee\n(Wakes via reviewer_id or event_subscriptions)"]
  REV -->|"work.update(review_feedback) -> work_entries\n(< max_review_rounds -> in_progress; escalate at round 3 or repeat hash)"| W2
  REV -->|"Atomic company.publish(merge, complete_work=true)\n-> main merge + status: done + work.unblocked + parent rollup"| OUT["Outcome Loop (ADR-43)\nwork.outcome_due -> work.record_outcome\n-> follows_up + Memory Consolidation"]
```

### 4.3 Authoritative Collaboration Tables (3 Normalized Tables)

| Table | Columns | Semantics & Indexes |
|---|---|---|
| **`work_items`** | `work_id TEXT PK`, `parent_id TEXT FK(work_items)`, `idempotency_key TEXT UNIQUE`, `kind TEXT NOT NULL CHECK (kind IN ('initiative', 'work')) DEFAULT 'work'`, `title TEXT NOT NULL`, `description TEXT NOT NULL DEFAULT ''`, `priority INTEGER NOT NULL CHECK (priority BETWEEN 0 AND 4) DEFAULT 2`, `status TEXT NOT NULL CHECK (status IN ('triage', 'open', 'in_progress', 'needs_input', 'in_review', 'blocked', 'done', 'cancelled')) DEFAULT 'open'`, `health TEXT CHECK (health IS NULL OR health IN ('on_track', 'at_risk', 'off_track'))`, `assignee_id TEXT FK(agents)`, `reviewer_id TEXT`, `created_by TEXT NOT NULL`, `links_json TEXT NOT NULL DEFAULT '[]'`, `expected_outcome TEXT NOT NULL DEFAULT ''`, `outcome_status TEXT NOT NULL CHECK (outcome_status IN ('none', 'pending', 'exceeded', 'met', 'missed', 'mixed')) DEFAULT 'none'`, `outcome_summary TEXT NOT NULL DEFAULT ''`, `outcome_review_at_ns BIGINT`, `completed_at_ns BIGINT`, `version BIGINT NOT NULL DEFAULT 1`, `due_at_ns BIGINT`, `created_at_ns BIGINT NOT NULL`, `updated_at_ns BIGINT NOT NULL` | Universal domain-neutral work unit (`initiative` or `work`, hierarchy depth `<= 3`, Markdown `description`, generic `links_json`, optional `idempotency_key`). Concurrent claiming uses optimistic CAS (`WHERE work_id = ? AND status = 'open' AND version = ?`). Execution `status` is strictly orthogonal to `health` and post-completion `outcome_status`. Active partial index on `(status, priority, created_at_ns) WHERE status NOT IN ('done', 'cancelled')` and indexes on `(assignee_id, status)` and `(parent_id)`. |
| **`work_entries`** | `entry_id BIGINT IDENTITY PK`, `work_id TEXT NOT NULL FK(work_items)`, `author_id TEXT NOT NULL`, `kind TEXT NOT NULL CHECK (kind IN ('comment', 'elicitation', 'status_update', 'review_feedback', 'verification', 'outcome', 'escalation'))`, `reply_to_entry_id BIGINT FK(work_entries)`, `idempotency_key TEXT UNIQUE`, `body TEXT NOT NULL`, `body_hash TEXT NOT NULL DEFAULT ''`, `mentions_json TEXT NOT NULL DEFAULT '[]'`, `links_json TEXT NOT NULL DEFAULT '[]'`, `meta_json TEXT NOT NULL DEFAULT '{}'`, `shift_id TEXT FK(shifts)`, `created_at_ns BIGINT NOT NULL` | Typed work-anchored collaboration thread with optional retry `idempotency_key`, single-level `reply_to_entry_id` (must target a top-level entry on the same `work_id`), targeted `mentions_json`, and structured `meta_json` (e.g. `target_id`/`await_input`/`resolved` for `elicitation`, `audience` for `status_update`, `verdict`/`metrics` for `outcome`). Indexes: `(work_id, entry_id ASC)`, `(kind, entry_id DESC)`, and partial `(reply_to_entry_id, entry_id ASC) WHERE reply_to_entry_id IS NOT NULL`. |
| **`work_relations`** | `source_work_id TEXT NOT NULL FK(work_items)`, `target_work_id TEXT NOT NULL FK(work_items)`, `relation_kind TEXT NOT NULL CHECK (relation_kind IN ('blocks', 'follows_up', 'relates_to', 'duplicates'))`, `created_by TEXT NOT NULL`, `created_at_ns BIGINT NOT NULL`, `PRIMARY KEY (source_work_id, target_work_id, relation_kind)`, `CHECK (source_work_id <> target_work_id)` | Typed directed work graph (`blocks` means `source_work_id` blocks `target_work_id`; `follows_up` links post-completion follow-up works to their predecessor). Writes MUST validate DFS acyclicity fail-closed for `blocks` and `follows_up`. Indexes on `(target_work_id, relation_kind)` and `(source_work_id, relation_kind)` to detect newly unblocked dependents in O(out-degree) when a blocker closes. |

**Normative Requirements (`REQ-COL-01`..`06`, extended by `REQ-WRK-01`..`14`):**
- `REQ-COL-01` (**Domain Neutrality & Zero Free-Form Channel Coupling**): Core collaboration tables (`work_items`, `work_entries`, `work_relations`) MUST remain 100% industry-neutral (using generic `links_json`, `meta_json`, and Markdown `description`, never vertical-specific columns) and MUST NOT contain external chat/tracker integration fields (`external_ref`) or legacy broadcast channel tables.
- `REQ-COL-02` (**Single-Level Scoped Work Threads & Work-Scoped Elicitation, `ADR-41`, `ADR-42`**): `work_entries.reply_to_entry_id` MUST reference a top-level entry (`reply_to_entry_id IS NULL`) belonging to the identical `work_id`. Posting `kind="elicitation"` with `await_input=true` MUST run a Plane 1 DFS mutual-wait cycle check (`409 precondition_failed` on direct/transitive cycle), transition `in_progress -> needs_input`, emit `work.input_requested`, block premature `in_review`/`done` transitions until resolved, and auto-resume `needs_input -> in_progress` with `work.input_provided` once all open `await_input` elicitations are answered.
- `REQ-COL-03` (**Targeted Wakes, Retry Idempotency & Causal Loop Guardrails, `ADR-38`, `ADR-41`**): Creating a `work_entry` propagates `correlation_id`, `causation_id`, and `loop_depth` (resetting to `0` on exogenous Board posts) and MUST deduplicate retries carrying the same non-null `idempotency_key` (returning the original `entry_id` without duplicate wake emission). Direct wake `target_ids` MUST include ONLY explicitly targeted recipients (`mentions`, `target_id`, or work owner on reply). Consecutive AI-to-AI causal chains without exogenous human/timer/external input MUST stop at `loop_depth >= CompanyConfig.max_loop_depth` (default `12`, `REQ-EVT-05`), emitting one deduplicated `board.escalation` + `audit_log` denial. Posting an entry MUST NEVER grant authority implicitly.
- `REQ-COL-04` (**Atomic Work Claim, Creation Idempotency & Sustained Ownership**): Creating a `work_item` with a non-null `idempotency_key` MUST return the original `work_id` idempotently on retry. Claiming an unassigned `open` work item MUST enforce optimistic CAS on `version` (returning conflict on concurrent claim) and MUST refuse claiming items with unresolved `work_relations(relation_kind="blocks")` unless explicitly overridden. Work ownership persists across shifts until explicitly completed, released, reassigned, or retired (no short TTL auto-unassignment).
- `REQ-COL-05` (**Acyclic Relations, Unmerged-Branch Guard, Parent Rollup & Post-Completion Outcome Loop, `ADR-38`, `ADR-39`, `ADR-43`**): Adding a `blocks` or `follows_up` edge to `work_relations` MUST reject cycles fail-closed. Transitioning a `work_item` to `done` MUST fail closed (`409 PreconditionFailedError`) whenever any linked `work/*` branch remains unmerged in `RepoStore`. When a `work_item` transitions to `done`, Control Plane MUST stamp `completed_at_ns`, evaluate dependent `blocks` rows in the same unit of work emitting `work.unblocked`, target `work.completed` to the active `created_by` agent (if distinct from actor), emit `work.children_completed` targeting the active parent owner once all non-cancelled children of `parent_id` reach `done`, and schedule an idempotent `outcome-review-<work_id>` timer (`work.outcome_due`) when `outcome_review_at_ns` is set.
- `REQ-COL-06` (**Active Blackboard Peer Review, Escalation Circuit Breaker & Bounded Wake Context, `ADR-38`, `ADR-41`**): Assigning a `work_item` to another active agent MUST emit `work.assigned` (`target_ids=(assignee_id,)`). Moving a `work_item` to `in_review` MUST emit `work.review_requested` (targeting `reviewer_id` if set, and routable via `event_subscriptions`). When `review_feedback` reaches `CompanyConfig.max_review_rounds` (default `3`) OR matches the normalized SHA-256 hash of the prior round's feedback, `WorkBoardService` MUST persist `work_entries(kind="escalation")`, keep status `in_review`, reassign `reviewer_id` to active `ceo` (or `board:owner` when `ceo` is involved), halt `work.changes_requested`, emit `board.escalation`, and append an `audit_log` record. On shift dispatch, `CompanyDispatcher` MUST inject a bounded (`<= 12 KiB`), scrubbed State-Carrying Wake Context snapshot (`work_items` metadata incl. `children_summary` & deadlines, `work_relations`, branch diffstat, latest 8 `work_entries` queried `DESC` and reversed chronologically, open elicitations, a compact `<= 1 KiB` `Company Actionable Radar` on every wake including `timer.due`, and bounded `<= 2 KiB` `MEMORY.md` hydration on fresh sessions, `ADR-49`) into `/tmp/shift_prompt.md`.

---

## 5. External Integration & Connector Adapter Layer (Part 3A — LOCKED, `ADR-13`)

### 5.1 Architectural Decision (`ADR-13`: Stateless `ConnectorAdapter` Interface, Injected SSRF `HttpClient`, Strict DIP & `ConnectorService`)
- **Objective:** Connect an autonomous company cleanly to arbitrary independently operated external services (email, calendar, SaaS APIs, payment/cloud gateways, or standalone external execution engines) for **both outbound tool invocation and inbound event triggers**—with zero service-specific code inside Core Company OS, zero SSRF bypass paths inside adapters, and 100% portability across local Compose, Kubernetes, and cloud edge deployments.
- **Forces & Rejected Alternatives:**
  - *Injecting domain-prefixed SQL tables directly into Core OS databases* via a custom plugin framework creates tight coupling and migration fragility whenever an external execution engine evolves independently.
  - *Pure MCP-only with zero adapter layer* breaks whenever an external service speaks plain HTTP/REST, custom webhooks, or a proprietary protocol; conversely, hardcoding service adapters inside Core OS creates coupling and maintenance bloat.
  - *Passing raw `SecretStore` / `MaskedSecret` handles into `external/` adapters or letting adapters construct raw unguarded `httpx.AsyncClient` instances* creates credential-leakage and SSRF-bypass risks if a third-party adapter ignores host allowlists.
  - *Persistent background streaming loops inside Plane 1* add crash/backoff supervision overhead to the Control Plane and break deployment parity with stateless edge/worker platforms.
  - *Trusting external MCP `ToolAnnotations`* (`readOnlyHint`, `destructiveHint`, `idempotentHint`) as authorization or safety controls violates zero-trust security because an untrusted or misconfigured upstream server can mislabel destructive tools.
  - *Routing read-only external queries through an outbox* wastes DB writes; conversely, retrying timed-out mutating external calls blindly risks catastrophic double-execution.
- **Decision:** Standardize all external integrations behind **stateless, secret-less Tier-0 SPI Protocols owned by Core contracts (`src/sourdough/foundation/contracts/connector.py`)**, implemented strictly outside `src/sourdough/` inside the independent top-level **`external/`** package (`sourdough-external-connectors`) or third-party packages discovered solely via Python `entry_points(group="sourdough.connectors")`, and mediated exclusively by Core's **`ConnectorService`** (`src/sourdough/company/connectors/`):
  1. **Strict One-Way Dependency Inversion (`src/sourdough/` ⊥ `external/`) & Injected SSRF `HttpClient`:** `src/sourdough/` (including `server.py`) MUST NEVER import anything from `external/`, and `external/` MUST NEVER import `company/`, `runtime/`, `agent/`, database drivers, `SecretStore`, `MaskedSecret`, or raw unguarded `httpx` sockets. `external/` depends strictly inward on `sourdough.foundation.{contracts,errors,ids}`; `company/connectors/plugin_loader.py` discovers plugins via `entry_points(group="sourdough.connectors")`. `ConnectorService` injects an **SSRF-enforcing `HttpClient` Protocol** (validating resolved IPs including IPv4-mapped IPv6 addresses and redirect hops against metadata/private-range blocks and configured endpoint allowlists) and an **opaque `AuthContext`** (attaching Bearer/OAuth headers inside the injected transport without handing raw secret stores to adapter code). Adapters supporting OAuth 2.1 declare `oauth_config() -> OAuthConfig | None` (plus optional `OAuthDiscoverableAdapter`). Ships generic drivers (**`McpConnectorAdapter`** for any Remote Streamable HTTP MCP server + **`HttpWebhookAdapter`** for generic REST/Webhook services) and declarative `external/connectors/<id>/manifest.json` presets. Each adapter declares its own Pydantic v2 `config_schema()` for dynamic setup validation.
  2. **Bi-Directional Integration + Optional Read-Through Views:**
     - **Outbound (Agent -> External):** `ActionGateway` enforces `Operational Pause`, Policy Engine (`connector.<name>.<action>` with `context={"env": environment}`), and rate limits; `ConnectorService` resolves OAuth 2.1 PKCE / `SecretStore` credentials strictly inside Plane 1, constructs the SSRF-enforcing `HttpClient` + `AuthContext`, and invokes `adapter.invoke()`. Read-only actions bypass the outbox (**0 DB writes**); high-risk/mutating actions marked `outbox_required` in `call_policy_json` execute via **Transactional Outbox (`Prepare -> Dispatch -> Finalize / Reconcile`)** in `connector_outbox`.
     - **Inbound (External -> Sourdough `EventTransport`):** External services trigger agents either via verified HTTP webhooks (**`POST /v1/webhooks/{connector_name}`**, validated and normalized by `adapter.parse_webhook()` using `webhook_auth: AuthContext | None`) OR (for adjacent high-burst services on `--profile nats` / Kubernetes) direct publish to Port 5 `EventTransport`. All inbound events normalize to `connector.<connector_name>.<event_type>` and wake subscribed agents via Part 1 `event_subscriptions`.
     - **Optional Read-Through Views (Zero Core DB Tables):** Adapters MAY expose live read-only views (`list_views()`, `fetch_view()`) returning neutral KPI/table/series JSON blocks proxied via `GET /v1/connectors/{name}/views/{view_id}` for Board Client widgets without storing external domain tables in Core DB.
  3. **Untrusted Protocol Hints:** `ConnectorActionSpec` hints (`read_only_hint`, `destructive_hint`, `idempotent_hint`) are treated strictly as advisory metadata; actual authorization, rate limits, and `outbox_required` enforcement reside exclusively in Plane 1 Policy Engine and `connectors.call_policy_json`.
  4. **Shared vs. Dedicated Agent Accounts:** Supported natively with zero extra schema by creating named `connectors` instances (e.g., `mail_ops` vs. `mail_alice`, or `billing_test` vs. `billing_live`) scoped via `policy_bindings` (`resource_scope = "connector:mail_alice"`).
- **Consequences & Trade-Offs:**
  - *Gained:* 100% uniform integration model for SaaS APIs, Remote MCP servers, and standalone external execution engines; architectural enforcement of SSRF protection across every adapter; full parity across local Compose, Kubernetes, and Cloudflare Workers; dynamic add-and-configure setup via `config_schema()` & `oauth_config()`; crash-safe idempotent external mutations without double-execution; zero circular FKs with accounting (`ledger_transactions` references `connector_outbox` unidirectionally in Part 4).
  - *Accepted Trade-Off:* External services that only push via long-lived SSE/WebSocket behind NAT require a thin external sidecar/bridge forwarding events to `POST /v1/webhooks/{name}` or `EventTransport`, keeping Plane 1 stateless and portable.

### 5.2 Bi-Directional External Connector Flow

```mermaid
flowchart LR
  subgraph P2["Plane 2: Isolated Sandbox"]
    AG["Employee Agent\n(Zero External Secrets)"]
  end

  subgraph P1["Plane 1: Control Plane (Zero Service-Specific Code)"]
    PROXY["Dual-Listener Control Plane Proxy\n• :8000 /v1/actions/* (Outbound: sd CLI & sourdough_client)\n• :8080 POST /v1/webhooks/{name} (Inbound)"]
    GW["ActionGateway\nKill Switch (Pause) -> Policy Engine -> Rate Limit"]
    CS["ConnectorService (company/connectors/)\n• SSRF-Enforcing HttpClient + Opaque AuthContext / OAuth 2.1\n• Selective connector_outbox (Prepare -> Dispatch -> Finalize/Reconcile)"]
    BUS["Port 5: EventTransport\nTopic: connector.<name>.<event_type>"]
  end

  subgraph EXT_ADAPTERS["External Plugin Package (top-level external/ — entry_points('sourdough.connectors'))"]
    MCP_A["Built-in: McpConnectorAdapter\n(Any Remote Streamable HTTP MCP Server)"]
    HTTP_A["Built-in: HttpWebhookAdapter\n(Generic REST & Signed Webhooks)"]
    CUST_A["Custom Adapters (Add & Configure Dynamically)\n(e.g., Standalone External Execution Engine Adapter)"]
  end

  SVC["Independently Operated External Services\n(Email · SaaS · Cloud APIs · Standalone External Engines)"]

  AG -->|"Bearer ShiftToken"| PROXY --> GW --> CS
  CS -->|"adapter.invoke(http=..., auth=...) / reconcile()"| EXT_ADAPTERS <--> SVC
  SVC -.->|"Signed HTTP Webhook"| PROXY -.->|"adapter.parse_webhook()"| EXT_ADAPTERS -.->|"NormalizedInboundEvent"| CS --> BUS
  SVC -.->|"Optional Adjacent NATS Publish"| BUS
```

### 5.3 Unified Stateless `ConnectorAdapter` Contract (`src/sourdough/foundation/contracts/connector.py`)

```python
@dataclass(frozen=True, slots=True)
class ConnectorCapabilities:
    supports_outbound: bool = True
    supports_webhook_inbound: bool = False
    supports_idempotency_key: bool = False
    supports_reconcile: bool = False
    supports_views: bool = False

@dataclass(frozen=True, slots=True)
class OAuthConfig:
    """Declarative OAuth 2.1 PKCE metadata owned by adapters requiring OAuth."""
    authorize_url: str
    token_url: str
    scopes: tuple[str, ...] = ()
    pkce_required: bool = True

@dataclass(frozen=True, slots=True)
class HttpResponse:
    status_code: int
    headers: Mapping[str, str]
    body: bytes

class HttpClient(Protocol):
    """SSRF-enforcing HTTP client injected by ConnectorService (blocks metadata/private IPs & enforces allowlists)."""
    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        json_body: Any = None,
        content: bytes | None = None,
        timeout_seconds: float = 30.0,
    ) -> HttpResponse: ...

class AuthContext(Protocol):
    """Opaque per-request credential injector provided by ConnectorService (hides SecretStore internals from external/)."""
    auth_kind: Literal["none", "bearer", "oauth2", "hmac"]
    def apply_outbound_headers(self, headers: dict[str, str]) -> None: ...
    def verify_hmac_sha256(self, payload: bytes, expected_hex_digest: str) -> bool: ...

@dataclass(frozen=True, slots=True)
class ConnectorActionSpec:
    name: str                               # Exposed as "connector.<connector_name>.<name>"
    summary: str
    input_schema: Mapping[str, Any]
    # Untrusted protocol hints (NEVER substitute for Plane 1 Policy Engine or call_policy_json)
    read_only_hint: bool = False
    destructive_hint: bool = True
    idempotent_hint: bool = False

@dataclass(frozen=True, slots=True)
class NormalizedInboundEvent:
    event_type: str                         # Dot-delimited suffix (e.g. "message.received", "financial.settled")
    dedupe_key: str                         # External delivery/event ID for idempotent ingestion
    resource_ref: str = ""
    payload: Mapping[str, Any] = field(default_factory=dict)
    occurred_at_ns: int | None = None

@dataclass(frozen=True, slots=True)
class ConnectorViewSpec:
    """Optional read-through dashboard view declaration (Zero Core DB tables)."""
    view_id: str
    title: str
    layout: Literal["metrics", "table", "series", "json"]

class ConnectorAdapter(Protocol):
    """Unified stateless, secret-less adapter contract owned by Core (implemented strictly in external/)."""
    adapter_type: str                       # Registered key in ConnectorAdapterRegistry (e.g. "mcp", "http_webhook")
    capabilities: ConnectorCapabilities

    # 1. Self-describing configuration, optional OAuth 2.1 metadata & liveness
    def config_schema(self) -> type[BaseModel]: ...
    def oauth_config(self) -> OAuthConfig | None: ...
    async def health_check(
        self, config: BaseModel, *, http: HttpClient, auth: AuthContext | None
    ) -> HealthStatus: ...

    # 2. Outbound (Agent -> External Service via ActionGateway -> ConnectorService)
    async def list_actions(
        self, config: BaseModel, *, http: HttpClient, auth: AuthContext | None
    ) -> Sequence[ConnectorActionSpec]: ...
    async def invoke(
        self,
        config: BaseModel,
        request: ActionInvokeRequest,       # action_name, args, idempotency_key | None, timeout_s
        *,
        http: HttpClient,
        auth: AuthContext | None,
    ) -> InvokeOutcome: ...                 # Succeeded | Failed | Unknown
    async def reconcile(
        self,
        config: BaseModel,
        idempotency_key: str,
        *,
        http: HttpClient,
        auth: AuthContext | None,
    ) -> ReconcileOutcome: ...              # ConfirmedSucceeded | ConfirmedFailed | NotFound | StillPending | Unsupported

    # 3. Inbound (External Push -> ConnectorService -> Port 5 EventTransport)
    async def parse_webhook(
        self,
        config: BaseModel,
        raw_request: RawWebhookRequest,     # headers, raw_body bytes, received_at_ns
        *,
        webhook_auth: AuthContext | None,
    ) -> Sequence[NormalizedInboundEvent]: ...

    # 4. Optional Read-Through Views (Board Client widgets; default empty -> zero Core DB tables)
    def list_views(self) -> Sequence[ConnectorViewSpec]: ...
    async def fetch_view(
        self,
        config: BaseModel,
        view_id: str,
        params: Mapping[str, Any],
        *,
        http: HttpClient,
        auth: AuthContext | None,
    ) -> Mapping[str, Any]: ...
```

### 5.4 Authoritative External Connector Tables (2 Normalized Tables)

| Table | Columns | Semantics & Indexes |
|---|---|---|
| **`connectors`** | `connector_id TEXT PK`, `name TEXT UNIQUE NOT NULL`, `adapter_type TEXT NOT NULL`, `preset_id TEXT NULL`, `environment TEXT NOT NULL CHECK (environment IN ('sandbox', 'test', 'live'))`, `config_json TEXT NOT NULL DEFAULT '{}'`, `auth_kind TEXT NOT NULL CHECK (auth_kind IN ('none', 'bearer', 'oauth2')) DEFAULT 'none'`, `secret_ref TEXT`, `inbound_mode TEXT NOT NULL CHECK (inbound_mode IN ('none', 'webhook', 'stream', 'transport')) DEFAULT 'none'`, `webhook_secret_ref TEXT`, `call_policy_json TEXT NOT NULL DEFAULT '{}'`, `cached_actions_json TEXT NOT NULL DEFAULT '[]'`, `status TEXT NOT NULL CHECK (status IN ('active', 'disabled')) DEFAULT 'active'`, `created_at_ns BIGINT NOT NULL`, `updated_at_ns BIGINT NOT NULL` | Configured external connection registry (`config_json` validated strictly by `adapter.config_schema()`, `preset_id` preserves declarative preset association across arbitrary instance names, `cached_actions_json` hydrates discovered actions across restarts). Uses universal `sandbox \| test \| live` environment tiers (zero industry-specific tier names). `call_policy_json` declares authoritative per-action overrides (`read_only`, `outbox_required`, `reconcile_action`, `rate_limit_per_min`). Deletion MUST fail closed while unreconciled `connector_outbox` rows exist. |
| **`connector_outbox`** | `outbox_id TEXT PK`, `idempotency_key TEXT UNIQUE NOT NULL`, `request_hash TEXT NOT NULL DEFAULT ''`, `connector_id TEXT NOT NULL FK(connectors)`, `action_name TEXT NOT NULL`, `actor_id TEXT NOT NULL`, `shift_id TEXT FK(shifts)`, `state TEXT NOT NULL CHECK (state IN ('pending', 'dispatching', 'outcome_unknown', 'succeeded', 'failed')) DEFAULT 'pending'`, `attempt_count INTEGER NOT NULL DEFAULT 0`, `external_ref_id TEXT`, `request_redacted_json TEXT NOT NULL DEFAULT '{}'`, `receipt_redacted_json TEXT`, `next_reconcile_at_ns BIGINT`, `error_code TEXT`, `created_at_ns BIGINT NOT NULL`, `updated_at_ns BIGINT NOT NULL` | Strictly for `outbox_required` external mutating actions (`Prepare -> Dispatch -> Finalize / Reconcile`). `request_hash` stores the canonical SHA-256 payload fingerprint so reusing an existing `idempotency_key` with different parameters fails closed with `409 precondition_failed` (`REQ-CEXT-04`). `shift_id` is nullable for direct Board or reconciler invocations. Partial index strictly on active rows: `WHERE state IN ('pending', 'dispatching', 'outcome_unknown')`. Zero FK reference to accounting tables (ledger points unidirectionally to `outbox_id`). |

**Normative Requirements (`REQ-CON-01`..`06`):**
- `REQ-CON-01` (**Core Isolation, Strict DIP & Dynamic Registration**): Core Company OS (`src/sourdough/`, including `server.py`) MUST contain zero external-service-specific protocol code and MUST NEVER import `external` or `sourdough.external`. External adapters and declarative presets MUST live strictly outside `src/sourdough/` (in the independent top-level `external/` package or third-party packages declaring Python `entry_points(group="sourdough.connectors")`), depend solely on `sourdough.foundation.{contracts,errors,ids}`, and validate their configuration via `adapter.config_schema()`.
- `REQ-CON-02` (**Credential Isolation & Enforced SSRF `HttpClient`**): `ConnectorAdapter` implementations MUST remain secret-less and MUST NOT import `SecretStore`, `MaskedSecret`, or construct raw unguarded `httpx` outbound clients. Plane 1 `ConnectorService` MUST inject an SSRF-enforcing `HttpClient` (rejecting cloud metadata IPs `169.254.169.254`, unauthorized private/loopback targets, and unconfigured hosts) alongside an opaque `AuthContext` (handling Bearer, OAuth 2.1 PKCE refresh via `oauth_config()`, and HMAC webhook verification strictly inside Plane 1).
- `REQ-CON-03` (**Untrusted Hints & Policy Enforcement**): External protocol hints (`read_only_hint`, `destructive_hint`, `idempotent_hint`) MUST NEVER bypass Plane 1 authorization or outbox controls. Every outbound call MUST pass `Operational Pause`, Policy Engine evaluation (`action = "connector.<name>.<action>"`, `context = {"env": environment, ...}`), and per-connector rate limits; `environment == "live"` MUST be denied by default Company Guardrails until explicitly enabled by Board.
- `REQ-CON-04` (**Read-Through vs. Outbox-Backed Execution**): Actions not marked `outbox_required` execute read-through without writing `connector_outbox`. Actions marked `outbox_required` MUST execute via Transactional Outbox (`Prepare`: commit `pending` + deterministic `idempotency_key` -> `Dispatch`: invoke outside DB transaction -> `Finalize`: commit `succeeded` | `failed` | `outcome_unknown` in a fresh transaction).
- `REQ-CON-05` (**No Blind Retry on `outcome_unknown` & Query-First Reconciliation**): Network timeouts, connection drops, HTTP `504`s, or mid-dispatch crashes MUST transition `connector_outbox.state` to `outcome_unknown` and halt automatic retries. Background and startup reconciliation MUST invoke `adapter.reconcile(idempotency_key)` first: finalizing on `ConfirmedSucceeded`/`ConfirmedFailed`, safely retrying or failing on `NotFound`, and failing closed with a `connector.<name>.outcome_unknown` alert event on `Unsupported`.
- `REQ-CON-06` (**Verified Inbound Webhooks -> `EventTransport`**): Inbound webhooks (`POST /v1/webhooks/{name}`) MUST enforce body size limits, rate limits, cryptographic signature + replay-window verification inside `adapter.parse_webhook()`, and publish normalized `EventEnvelope`s (`topic = "connector.<name>.<event_type>"`, `dedupe_key`) into Port 5 `EventTransport`. Webhooks MUST NOT directly mutate `connector_outbox` without query-first reconciliation.

---

## 6. Dual-Plane Observability & Security Audit (Part 3B — LOCKED, `ADR-14`)

### 6.1 Architectural Decision (`ADR-14`: OpenTelemetry Operational Telemetry + Append-Only `audit_log` Correlated by W3C `trace_id`)
- **Objective:** Provide full end-to-end execution visibility into agent shifts, LLM proxy traffic, tool/connector calls, and Git proxy operations—while guaranteeing lossless, SQL-queryable security and governance accountability for the Board and independent Audit Employees—with zero custom observability port abstractions and zero external APM prerequisites on local single-host deployments.
- **Forces & Rejected Alternatives:**
  - *Writing high-frequency telemetry (LLM turns, read-only queries, latency spans, raw prompts) into Core `StateStore` SQL tables* causes write-lock contention, rapid database bloat, and duplicates capabilities already solved by standard telemetry pipelines.
  - *Relying exclusively on OpenTelemetry / JSONL files for security audit* violates auditability guarantees: APM telemetry is inherently asynchronous, best-effort, sampled, and short-lived (typically 7–30 days), and forces operators or Audit Employees to deploy external observability stacks or scan raw files just to answer basic governance questions (who changed a policy, who triggered `Operational Pause`, or which actor hit `DENY`).
  - *Inventing a custom `ObservabilityPort` wrapper* over OpenTelemetry adds redundant boilerplate; the OpenTelemetry API/SDK is itself the industry-standard vendor-neutral abstraction layer.
  - *Embedding database-level cryptographic hash chains (`prev_hash` / `entry_hash`)* inside `audit_log` creates a serialized single-row write bottleneck across SQLite and PostgreSQL without eliminating host-root tampering; regulated WORM archival belongs to external immutable log/object sinks.
- **Decision:** Adopt a **Dual-Plane Observability & Audit Architecture** correlating operational traces and authoritative security records via **W3C `trace_id`**:
  1. **Plane A — Operational Observability (Direct OpenTelemetry API/SDK + Local Zero-Infra Fallback):**
     - Instrument Control Plane operations directly via OpenTelemetry Python API (`opentelemetry-api`) initialized by a thin bootstrap module (`src/sourdough/foundation/telemetry.py`) with zero bespoke `ObservabilityPort`.
     - Emit standardized **OpenTelemetry GenAI Semantic Conventions (`gen_ai.*`)** spans, metrics, and `structlog` structured JSON logs binding `(instance_id, agent_id, shift_id, outbox_id, trace_id, span_id)` across async boundaries, and propagate **W3C `traceparent`** headers on outbound `ConnectorAdapter` and LLM Proxy requests.
     - Export via standard **OTLP** whenever `OTEL_EXPORTER_OTLP_ENDPOINT` is configured; degrade gracefully with zero extra containers on local setups to redacted `structlog` JSON logs + per-shift JSONL trace records in `AgentStateDir`.
     - Enforce **opt-in content capture** (`gen_ai.input.messages`, `gen_ai.output.messages`, `gen_ai.system_instructions` **OFF by default**) and pass every log line, span attribute, and JSONL record through `foundation/scrubbing.py` (`scrub_text` / `scrub_value`) prior to serialization.
  2. **Plane B — Append-Only Security & Governance Audit (`audit_log`, 1 of the 19 Core Tables):**
     - Persist strictly high-signal, low-volume security facts in an append-only `audit_log` table inside `StateStore` (one of the **19 normalized Core tables**):
       1. **All admission & boundary denials:** Policy `DENY`, `Operational Pause` blocks (`PAUSED`), stale `fencing_token` (`FENCED`), invalid/revoked `ShiftToken` (`UNAUTHORIZED`), SSRF egress blocks, and invalid webhook signatures.
       2. **All security & governance mutations:** `policy.*`, `policy_binding.*`, `agent.create`/`retire`, `connector.create`/`update`/`disable`, `pause.engage`/`release`, `config.patch`, and `company.publish`.
     - Exclude read-only queries and LLM reasoning spans (handled by Plane A OTel), outbound mutating payload receipts (owned by `connector_outbox`), and financial postings (owned by Part 4 `ledger`).
     - Commit governance mutation audit rows atomically inside the **same `UnitOfWork` transaction** as the mutated state; commit denials synchronously before returning the error response.
- **Consequences & Trade-Offs:**
  - *Gained:* Zero Core DB bloat from telemetry; lossless SQL-queryable security accountability available locally to Board and Audit Employees with zero APM infrastructure; instant pivot from any `audit_log` row into full OTel / JSONL traces via `trace_id`; plug-and-play compatibility with any OTLP-compliant backend; zero custom telemetry port maintenance.
  - *Accepted Trade-Off:* Regulated WORM tamper-evidence requires streaming OTLP/audit exports to external immutable storage rather than relying on an in-DB hash chain.

### 6.2 Dual-Plane Telemetry & Security Audit Flow

```mermaid
flowchart LR
  SHIFT["Shift Execution / Control Plane Request\n(W3C Trace Context: trace_id / span_id)"]

  subgraph PLANE_A["Plane A: Operational Observability (Best-Effort · Zero Core DB Writes)"]
    OTEL["OpenTelemetry API/SDK + structlog\n• shift.run (gen_ai.operation.name=invoke_agent)\n• llm.proxy (chat, model, tokens)\n• gateway.action (execute_tool)\n• connector.dispatch (W3C traceparent -> External)\n• git.proxy (upload-pack / receive-pack)"]
    SCRUB["Mandatory foundation/scrubbing.py Processor\n& Opt-In Content Capture (Default OFF)"]
    OTLP["OTLP Collector / External Backend\n(when OTEL_EXPORTER_OTLP_ENDPOINT is set)"]
    LOCAL["Zero-Infra Local Fallback\n(stdout JSON Logs + AgentStateDir JSONL)"]
    OTEL --> SCRUB --> OTLP
    SCRUB --> LOCAL
  end

  subgraph PLANE_B["Plane B: Security & Governance Audit (Lossless · Append-Only Core DB)"]
    AUDIT["AuditService (company/audit.py)\n• Governance Mutations (same UoW tx)\n• All Denials: DENY / PAUSED / FENCED / SSRF / Bad Webhook Sig"]
    TABLE["StateStore: audit_log (Append-Only)\nIncludes W3C trace_id Correlation Key"]
    CONSUMERS["Board Admin API & Independent Audit Employees\n(Direct SQL Queries + trace_id Pivot -> Plane A)"]
    AUDIT --> TABLE --> CONSUMERS
  end

  SHIFT --> OTEL
  SHIFT --> AUDIT
```

### 6.3 Authoritative Security Audit Table (1 Normalized Table)

| Table | Columns | Semantics & Indexes |
|---|---|---|
| **`audit_log`** | `audit_id TEXT PK`, `occurred_at_ns BIGINT NOT NULL`, `actor_id TEXT NOT NULL`, `shift_id TEXT FK(shifts)`, `action TEXT NOT NULL`, `resource TEXT NOT NULL`, `outcome TEXT NOT NULL CHECK (outcome IN ('allowed', 'denied', 'error'))`, `reason_code TEXT NOT NULL DEFAULT ''`, `trace_id TEXT NOT NULL DEFAULT ''`, `metadata_redacted_json TEXT NOT NULL DEFAULT '{}'` | Strictly append-only security and governance log (`AuditStore` MUST NOT expose `UPDATE` or `DELETE` methods on `audit_log`). `shift_id` is nullable for direct Board, webhook, or startup reconciliation actions. `trace_id` stores the active 32-hex W3C trace identifier correlating directly to Plane A OTel/JSONL traces. Indexes: `(occurred_at_ns DESC)`, `(actor_id, occurred_at_ns DESC)`, `(outcome, occurred_at_ns DESC)`, and `(trace_id)`. |

**Normative Requirements (`REQ-OBS-01`..`06`):**
- `REQ-OBS-01` (**Direct Standard OpenTelemetry Instrumentation**): Control Plane observability MUST instrument traces, metrics, and structured logs directly via standard OpenTelemetry API/SDK (`src/sourdough/foundation/telemetry.py`) and `structlog` without inventing a custom observability port wrapper.
- `REQ-OBS-02` (**GenAI Semantic Conventions & W3C Trace Propagation**): Shift execution, LLM Proxy, `ActionGateway`, `ConnectorService`, and `Git Proxy` spans MUST emit standard `gen_ai.*` attributes (`gen_ai.operation.name`, `gen_ai.provider.name`, `gen_ai.request.model`, `gen_ai.response.model`, `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens`) and propagate W3C `traceparent` headers across outbound HTTP/MCP calls.
- `REQ-OBS-03` (**Zero-Infra Local Fallback & No DB Telemetry Bloat**): When `OTEL_EXPORTER_OTLP_ENDPOINT` is unset, telemetry MUST operate cleanly via redacted structured JSON logs and `AgentStateDir` JSONL files without external collectors. High-frequency LLM turns, read-only queries, and latency spans MUST NEVER be written to Core `StateStore` SQL tables.
- `REQ-OBS-04` (**Opt-In Content Capture & Mandatory Secret Scrubbing**): Prompt, completion, and raw tool-argument capture (`gen_ai.input.messages`, `gen_ai.output.messages`, `gen_ai.system_instructions`) MUST default to `OFF` (explicit opt-in only). Every telemetry processor, structured log, JSONL record, and `audit_log.metadata_redacted_json` payload MUST pass through `foundation/scrubbing.py` (`scrub_text` / `scrub_value`) prior to serialization or persistence.
- `REQ-OBS-05` (**Lossless Append-Only `audit_log` & Atomic Governance Recording**): Every security/governance mutation (`policy.*`, `policy_binding.*`, `agent.create`/`retire`, `connector.create`/`update`/`disable`, `pause.engage`/`release`, `config.patch`, `company.publish`) MUST commit its `audit_log` entry atomically inside the same `UnitOfWork` transaction as the state change. Every boundary denial (`DENY`, `PAUSED`, `FENCED`, `UNAUTHORIZED`, SSRF block, webhook signature rejection) MUST persist synchronously before returning the error response. `AuditStore` MUST NOT expose `UPDATE` or `DELETE` operations on `audit_log`.
- `REQ-OBS-06` (**Cross-Plane `trace_id` Correlation**): Every `audit_log` row MUST populate `trace_id` from the active W3C trace context so Board operators and policy-authorized Audit Employees can query security events locally via `StateStore` and pivot directly to matching OpenTelemetry / JSONL traces.

---

## 7. Corporate Double-Entry Ledger & AI Usage Accounting (Part 4 — LOCKED, `ADR-15`)

### 7.1 Architectural Decision (`ADR-15`: Domain-Neutral General Ledger, Shift `usage_records`, `billing_mode` Separation & Role-Free Founding Separation of Duties)
- **Objective:** Provide one auditable, mathematically balanced corporate General Ledger (`revenue - expenses = net income`) alongside an authoritative, SQL-queryable AI usage data source—without coupling Core OS to external domain subledgers, without faking per-token dollars on flat-rate subscriptions, and without enforcing rigid pre-call daily budget locks.
- **Forces & Rejected Alternatives:**
  - *Enforcing mandatory pre-call daily budget locks in the LLM Proxy* requires speculative worst-case token estimation, pre-call `pending` holds, and `void + post` churn on every LLM turn, conflicts with flat-rate subscription CLIs, and adds complexity better handled by transparent spend reporting, Audit/Finance Agent alerts, `Operational Pause`, or upstream provider limits.
  - *Hardcoding external domain billing or venue parsing inside Core `Ledger`* reintroduces tight domain coupling and pollutes financial books with volatile mark-to-market unrealized snapshots.
  - *Recording flat-rate subscription usage as fake per-token dollar expenses (or `$0` ledger rows)* breaks reconciliation against real credit-card/vendor invoices; conversely, omitting subscription usage hides which employees consume AI capacity.
  - *Storing USD amounts in 2-decimal cents (`10^-2`)* silently truncates sub-cent lightweight LLM calls (`$0.0002 -> $0.00`).
  - *Duplicating shift token totals in `shifts` alongside a normalized usage table* creates dual-source drift; relying solely on ephemeral OTel spans prevents local Finance Agents from querying usage via SQL without an external APM stack.
  - *Maintaining mutable `balance` columns on `ledger_accounts`* risks concurrent write drift; mutating `posted` entries destroys auditability.
- **Decision:** Standardize corporate financial accounting and AI usage metering on **4 normalized, domain-neutral tables** (bringing locked Core schema to **19 tables total** including durable `board_state` with **0 external domain tables**):
  1. **3-Table Corporate General Ledger (`ledger_accounts`, `ledger_transactions`, `ledger_entries`):**
     - Strictly standard 5-class corporate accounting (`asset`, `liability`, `equity`, `revenue`, `expense`) using positive 64-bit integer `amount_minor` (`BigInteger`) and explicit per-account `(currency, minor_exponent)` (default USD **`minor_exponent = 6`**, micro-dollars `$1.00 = 1_000_000`, preventing sub-cent rounding loss).
     - Derived balances only (zero mutable `balance` column on `ledger_accounts`).
     - Immediate economic events post directly as `posted`; in-flight obligations (such as `connector_outbox`-linked external transfers/settlements) MAY use optional two-phase `pending -> posted | voided` (`pending` holds linked to `connector_outbox.state == 'outcome_unknown'` MUST NEVER auto-void before `ConnectorAdapter.reconcile()` confirms). `ledger_entries` and `posted` transactions are permanently immutable; corrections MUST append a compensating transaction linked via `reversal_of_tx_id`.
     - **Unidirectional FKs only:** `ledger_transactions` MAY optionally reference `shift_id` and `outbox_id`; neither `shifts` nor `connector_outbox` references `ledger_transactions`.
     - **No Daily Budget Enforcement:** Pre-call daily budget locks are intentionally excluded from `agents` and `config.json`.
  2. **1-Table Authoritative Shift AI Usage Source (`usage_records`) & `billing_mode` Classification:**
     - LLM Proxy accumulates exact token counts in memory per `(shift_id, provider, model, billing_mode)` and commits **one summary row per shift settle** via `UsageSink` into `usage_records` (zero per-turn DB lock contention).
     - `ExecutionProfile.billing_mode` explicitly distinguishes **`api_usage`** vs. **`subscription`**:
       - **`api_usage` (Variable Cost):** Writes `usage_records` AND—when a rate card is configured—atomically auto-posts `expense:ai:api_usage` (`posted`, `idempotency_key = "llm:<shift_id>:<model>"`). Unpriced models record usage without fabricating `$0` ledger entries.
       - **`subscription` (Fixed Cost):** Writes 100% of token counts to `usage_records` (`cost_minor = NULL`) with **zero per-turn ledger postings**. Actual periodic subscription invoices post as fixed expenses to `expense:ai:subscription` via `ledger.post`, enabling effective cost allocation per employee from `usage_records` shares without corrupting financial statements.
  3. **Zero-Coupling External Revenue & Live Projection Separation:**
     - Real-time external state (live positions, unrealized metrics, live SaaS dashboards) stays strictly in external services and renders via stateless `ConnectorAdapter.fetch_view()` Read-Through views (`GET /v1/connectors/{name}/views/{view_id}`).
     - Settled external revenue, external fees, and capital movements enter `Ledger` strictly through the domain-neutral `ledger.post` action—invoked by a policy-authorized Finance/Accounting Employee (reading external statements via read-only connectors, reconciling against `connector_outbox`, or reacting to optional standardized `connector.<name>.financial.settled` events whose neutral schema—`idempotency_key`, `kind: revenue|fee|transfer`, `currency`, `minor_exponent`, `amount_minor`, `external_ref`, `summary`—is owned cleanly inside `src/sourdough/company/ledger/`, keeping `foundation/contracts/connector.py` pure) or by Board.
  4. **Role-Free Founding Separation-of-Duties Bootstrap:**
     - Core OS retains zero hardcoded role enums (`REQ-CORE-02`). New company bootstrap starter bundles (`templates/founding/`) MAY provision an ordinary 2-employee founding pair via `/repo/agents/<id>/` directories and `policy_bindings`: an **Executive (CEO) Employee** (strategy, hiring, delegation; read-only `ledger.accounts(list)`/`transactions`/`report`, NO `ledger.post`) and a **Finance/Accounting Employee** (`ledger.*`, `usage.report`, `outbox.list`, `audit.list`, and read-only external connector statement actions; NO operational external mutations), establishing Day-1 Separation of Duties without hardcoding roles in Core code.
- **Consequences & Trade-Offs:**
  - *Gained:* Mathematically verifiable corporate P&L and Trial Balance reconciled to actual invoices and settled returns; zero domain coupling in Core Ledger; accurate separation of subscription fixed costs vs. pay-as-you-go variable costs alongside complete token usage visibility; zero pre-call LLM estimation latency or false `402` blocks; built-in organizational Separation of Duties at company bootstrap.
  - *Accepted Trade-Off:* External revenue reflects settled close summaries rather than millisecond tick-by-tick unrealized marks (matching standard corporate ERP practice; live marks remain visible via Read-Through connector views).

### 7.2 Authoritative Data Sources & Separation-of-Duties Financial Flow

```mermaid
flowchart TB
  subgraph SOURCES["4 Authoritative Read Sources (Zero Chat Hearsay · Zero Domain Coupling)"]
    U[("usage_records\n(Shift AI Tokens & billing_mode)")]
    OB[("connector_outbox\n(External Mutation Receipts)")]
    CS["ConnectorService -> external/\n(Read-Only External Statements &\nconnector.<name>.financial.settled)"]
    AU[("audit_log & ledger_*\n(Prior Books & Governance Trail)")]
  end

  PROXY["LLM Proxy (Plane 1)"] -->|"1 summary row / Shift settle"| U
  PROXY -.->|"billing_mode=api_usage & priced\nauto-post expense:ai:api_usage"| LED[("Core General Ledger (3 Tables)\nledger_accounts\nledger_transactions\nledger_entries")]

  U & OB & CS & AU -->|"Read-Only Access"| FIN["Finance / Accounting Employee\n(Ordinary Agent + ledger.post Policy\nZero Operational Mutation Rights)"]
  FIN -->|"ledger.post\n(Subscription Fixed Fees · Settled External Revenue/Fees · Reconciliations)"| LED

  LED -.->|"Read-Only"| CEO["Executive (CEO) Employee\n(Strategy & Delegation · Zero ledger.post)"]
  LED --> UI["Admin API / Phase 3 UI\n(P&L · Trial Balance + Read-Through External Views)"]
  CS -.->|"GET /v1/connectors/{name}/views/{view_id}\n(Live Unrealized State · 0 Core DB Tables)"| UI
```

### 7.3 Authoritative Ledger & AI Usage Tables (4 Normalized Tables)

| Table | Columns | Semantics & Invariants |
|---|---|---|
| **`ledger_accounts`** | `account_id TEXT PK`, `code TEXT UNIQUE NOT NULL`, `name TEXT NOT NULL`, `account_type TEXT NOT NULL CHECK (account_type IN ('asset', 'liability', 'equity', 'revenue', 'expense'))`, `currency TEXT NOT NULL`, `minor_exponent INTEGER NOT NULL CHECK (minor_exponent BETWEEN 0 AND 9)`, `owner_id TEXT`, `status TEXT NOT NULL CHECK (status IN ('active', 'archived')) DEFAULT 'active'`, `created_at_ns BIGINT NOT NULL` | Corporate Chart of Accounts (starter defaults: `asset:cash:operating`, `liability:accounts_payable`, `equity:capital`, `revenue:operations`, `expense:ai:api_usage`, `expense:ai:subscription`, `expense:external:fees`). Default USD `minor_exponent = 6` (micro-dollars `$1 = 1_000_000`). MUST NOT carry a mutable `balance` column; balances derive via indexed aggregation over `ledger_entries`. |
| **`ledger_transactions`** | `tx_id TEXT PK`, `idempotency_key TEXT UNIQUE NOT NULL`, `status TEXT NOT NULL CHECK (status IN ('pending', 'posted', 'voided')) DEFAULT 'posted'`, `description TEXT NOT NULL`, `actor_id TEXT NOT NULL`, `shift_id TEXT FK(shifts)`, `outbox_id TEXT FK(connector_outbox)`, `reversal_of_tx_id TEXT UNIQUE FK(ledger_transactions)`, `source_ref TEXT NOT NULL DEFAULT ''`, `metadata_json TEXT NOT NULL DEFAULT '{}'`, `created_at_ns BIGINT NOT NULL`, `posted_at_ns BIGINT`, `voided_at_ns BIGINT` | Journal header supporting direct `posted` entries and optional two-phase `pending -> posted \| voided` holds. `posted` rows are permanently immutable; corrections append a compensating transaction linked via `reversal_of_tx_id`. Unidirectional optional FKs to `shifts` and `connector_outbox` (zero circular FKs). Partial index on `WHERE status = 'pending'` and index on `(posted_at_ns DESC)`. |
| **`ledger_entries`** | `entry_id TEXT PK`, `tx_id TEXT NOT NULL FK(ledger_transactions)`, `account_id TEXT NOT NULL FK(ledger_accounts)`, `direction TEXT NOT NULL CHECK (direction IN ('debit', 'credit'))`, `amount_minor BIGINT NOT NULL CHECK (amount_minor > 0)`, `currency TEXT NOT NULL` | Permanently immutable double-entry postings (`LedgerStore` MUST NOT expose `UPDATE` or `DELETE` methods on `ledger_entries`). Every `currency` in a transaction MUST match its target account's `currency` and `minor_exponent`, and MUST satisfy `SUM(debit) == SUM(credit)`. Indexes: `(tx_id)` and `(account_id, tx_id)`. |
| **`usage_records`** | `usage_id TEXT PK`, `recorded_at_ns BIGINT NOT NULL`, `agent_id TEXT NOT NULL FK(agents)`, `shift_id TEXT NOT NULL FK(shifts)`, `provider TEXT NOT NULL`, `model TEXT NOT NULL`, `billing_mode TEXT NOT NULL CHECK (billing_mode IN ('api_usage', 'subscription'))`, `request_count INTEGER NOT NULL CHECK (request_count > 0)`, `input_tokens BIGINT NOT NULL CHECK (input_tokens >= 0)`, `output_tokens BIGINT NOT NULL CHECK (output_tokens >= 0)`, `cached_tokens BIGINT NOT NULL DEFAULT 0 CHECK (cached_tokens >= 0)`, `reasoning_tokens BIGINT NOT NULL DEFAULT 0 CHECK (reasoning_tokens >= 0)`, `peak_context_tokens BIGINT NOT NULL DEFAULT 0 CHECK (peak_context_tokens >= 0)`, `cost_minor BIGINT`, `currency TEXT`, `minor_exponent INTEGER`, `UNIQUE(shift_id, provider, model, billing_mode)` | Durable SQL-queryable AI usage summary written once at shift settlement (zero per-turn DB write pressure). Captures 100% of token consumption across both `api_usage` and `subscription` profiles (`cost_minor IS NULL` when `subscription` or unpriced). Indexes: `(recorded_at_ns DESC)` and `(agent_id, recorded_at_ns DESC)`. |

**Normative Requirements (`REQ-FIN-01`..`06`):**
- `REQ-FIN-01` (**Double-Entry Conservation & Immutability**): Every `ledger_transaction` MUST balance per currency (`SUM(debit.amount_minor) == SUM(credit.amount_minor)`) with strictly positive `BigInteger` `amount_minor` and matching `minor_exponent` across legs of the same currency. `LedgerStore` MUST NOT expose `UPDATE` or `DELETE` on `ledger_entries` or `posted` `ledger_transactions`; post-posting corrections MUST use compensating `reversal_of_tx_id` transactions. Verified by stateful `Hypothesis` property tests.
- `REQ-FIN-02` (**Derived Balances & Two-Phase Outbox Safety**): `ledger_accounts` MUST NOT store a mutable authoritative balance column; `posted_balance` and `pending_balance` MUST derive from `ledger_entries` joined to `ledger_transactions`. Any `pending` transaction linked to `outbox_id` MUST NOT be auto-voided while `connector_outbox.state == 'outcome_unknown'`.
- `REQ-FIN-03` (**Shift AI Usage Source & `billing_mode` Classification**): LLM Proxy MUST record one idempotent summary row per `(shift_id, provider, model, billing_mode)` in `usage_records` at shift settlement. `billing_mode == 'api_usage'` with a configured rate card MUST auto-post `expense:ai:api_usage` (`idempotency_key = "llm:<shift_id>:<model>"`); `billing_mode == 'subscription'` MUST NOT fabricate per-turn ledger postings (`cost_minor = NULL`), reserving `expense:ai:subscription` for real periodic subscription postings.
- `REQ-FIN-04` (**Zero Daily Budget Lock & Zero Domain Coupling**): Core OS MUST NOT enforce mandatory pre-call daily budget holds or store unenforced budget columns on `agents` or `config.json`. Core `ledger_*` tables MUST remain 100% industry-neutral with zero vertical-specific columns.
- `REQ-FIN-05` (**Domain-Neutral External Revenue & Live View Separation**): Core `LedgerService` MUST NOT parse external service wire formats. Settled external revenue, fees, and capital movements MUST enter `Ledger` solely through `ledger.post` (by policy-authorized Finance/Accounting employees, Board, or domain-neutral `connector.<name>.financial.settled` payloads validated by `company/ledger/`), while volatile external state renders strictly via Read-Through `ConnectorAdapter.fetch_view()` views.
- `REQ-FIN-06` (**Role-Free Separation of Duties**): Core OS MUST NOT hardcode executive or finance role enums; company bootstrap templates SHOULD provision separate Executive and Finance/Accounting employees via ordinary `agents` records, `/repo/agents/<id>/` directories, and disjoint `policy_bindings` so operational actors cannot self-post ledger entries and accounting actors cannot execute operational external mutations.

---

## 8. Execution Plane, Dual-Listener Proxy Isolation & Deployment Parity (Part 5 — LOCKED, `ADR-16`)

### 8.1 Architectural Decision (`ADR-16`: Dual-Listener Control Plane Proxy, `:8000` JSON Action Interface, Unified ACP Execution & Local-to-Cloud Parity)
- **Objective:** Close every network, credential, and headless-CLI reliability gap across Plane 1 (`Control Plane`) and Plane 2 (`Execution Plane`), standardize Phase 1 on a single bloat-free agent action interface, and guarantee 1:1 behavioral parity across local `Docker Compose`, `Kubernetes`, and `Cloudflare` deployments.
- **Forces & Rejected Alternatives:**
  - *Serving untrusted sandbox proxy routes (`/v1/actions/*`, `/v1/llm/*`, `/v1/git/*`) and operator/external ingress routes (`/v1/admin/*`, `/v1/webhooks/*`, `/v1/connectors/*/views/*`) on one single TCP port (`:8000`)* exposes webhook ingestion and Admin API endpoints at the TCP layer to any prompt-injected or compromised Plane 2 sandbox.
  - *Attaching Plane 2 inbound MCP servers (`POST /mcp`)* imposes fixed schema context tax on every shift, dumps large tool payloads raw into LLM context, and depends on inconsistent `--mcp-config` Bearer forwarding across multiple ACP wrappers (`ADR-23`).
  - *Allowing coding CLIs inside headless Linux containers to hold or refresh short-lived OAuth tokens directly* leaks refresh credentials into Plane 2, fails without interactive browser callbacks, and causes concurrent-shift `401` refresh races.
  - *Mounting raw `/var/run/docker.sock` into Plane 1* creates a direct host-root privilege-escalation path.
- **Decision:** Lock the Execution Plane, Dual-Listener Control Plane Proxy, Unified ACP Adapter, and `deploy/` contracts as follows:
  1. **Same-Process Dual-Listener Network Isolation (`src/sourdough/runtime/proxy/server.py`):**
     - `sourdough-server` runs two isolated `uvicorn` ASGI listeners inside the same single-writer Control Plane process (zero extra containers), wired to `company/` strictly through `foundation/contracts/proxy.py`:
       - **`sandbox_proxy` (`:8000`, bound strictly to `sourdough_sandbox_internal`):** Serves **ONLY** `ShiftToken`-authenticated Plane 2 routes: **Stateless JSON Actions** (`GET /v1/actions`, `GET /v1/actions/{action}`, `POST /v1/actions/call`), `/v1/llm/{provider}/*`, and single-repo `/v1/git/repo.git/*`. Plane 2's L7 egress allowlist remains strictly **one endpoint (`advertised_url`, `:8000`)**.
       - **`admin_ingress` (`:8080`, bound strictly to `sourdough_egress` / host ingress):** Serves `/v1/admin/*` (including `POST /v1/admin/actions/call` and SSE `GET /v1/admin/events/stream`), `/v1/connectors/{name}/views/{view_id}`, `/v1/webhooks/{connector_name}`, and `/healthz`—completely unreachable from Plane 2 at the TCP/network layer.
  2. **Unified `:8000` JSON Action Interface (`sd` CLI + `sourdough_client` + Layer 1 `SKILL.md`, `ADR-23`):**
     - Every `/v1/actions*` request authenticates independently via `Authorization: Bearer <ShiftToken>` with zero sticky session state and zero Plane 2 MCP server registration.
     - Pre-installed `sd` CLI (`stdout` pure JSON, `stderr` structured errors + fuzzy `hint`, `--dry-run`, `--fields`) and stdlib `sourdough_client` (Native Code Mode) invoke all 26 Core workflow actions (including `company.scorecard`) and runtime-discovered `connector.<name>.*` actions identically.
  3. **Centralized Plane 1 LLM Credential Injection & OAuth Refresh Lock (`/v1/llm/{provider}/*`):**
     - Plane 2 receives ONLY the ephemeral sentinel `ShiftToken` and custom provider base URL (`OPENAI_BASE_URL` / `ANTHROPIC_BASE_URL` + `ANTHROPIC_AUTH_TOKEN` / `GOOGLE_GEMINI_BASE_URL`).
     - Plane 1's transparent per-provider LLM Proxy handles provider-specific auth header normalization (`Bearer` vs. `x-api-key`), injects API keys or centrally refreshes OAuth tokens under a single-writer lock in Plane 1, and records shift-settled `usage_records` (+ automatic `expense:ai:api_usage` ledger posting when `billing_mode == "api_usage"` and configured in `config.json` `llm.rate_cards`).
  4. **Phase 1 Unified ACP Execution (`acpx --ttl 2` + Drain, `ADR-45`) & Guardrailed Memory Consolidation (`ADR-18`, `ADR-19`):**
     - Phase 1 standardizes on one unified `AcpAdapter` (`acpx --ttl 2 --format json` + post-shift queue drain driving `codex`, `claude`, and `gemini` via ACP with zero `--mcp-config`) with warm-sandbox resume (`resume -> load -> fresh`), clean 3-mode Steer (`Follow-up`, `Interrupt & Redirect` via `acpx cancel`, `Emergency Pause`), and zero immortal background socket daemons—while keeping `AgentAdapter` Protocol extensible for direct-CLI fallbacks or future ACP v2 adapters ([agent-design.md](agent-design.md)).
     - `Memory Consolidation` runs as a standard scheduled Fresh Shift (`memory.consolidation_due`) on the employee's own `(adapter, provider)` strictly when new activity exists (`$0` idle skip) via `src/sourdough/agent/consolidation.py` with size-cap and anti-wipeout guards.
  5. **Local-to-Cloud Provisioning Parity (`deploy/`):**
     - One-command local `deploy/docker-compose.yml` wires the two isolated networks (`sourdough_egress`, `sourdough_sandbox_internal` `internal: true`), `OpenShell` default or hardened `Docker` fallback via restricted Docker socket proxy (`PRIVILEGED=0`, `VOLUMES=0`), `/data` + `/run/secrets/*`, and opt-in Core profiles `--profile postgres`, `--profile nats`, and `--profile otel` (domain-specific external service overlays live separately in `examples/`).
     - Maps 1:1 onto Kubernetes (`OpenShell` K8s driver or Kubernetes Agent Sandbox CRD + `NetworkPolicy` + RDS PostgreSQL + NATS JetStream + External Secrets) and Cloudflare (`Workers` / Durable Actor SQLite + `CloudflareQueueTransport` + Managed Cloud OCI Containers) with zero business-logic edits.
- **Consequences & Trade-Offs:**
  - *Gained:* TCP-level separation preventing sandbox webhook spoofing or admin probing; zero Plane 2 MCP context bloat or `--mcp-config` fragility; Native Python Code Mode inside the existing sandbox; reliable headless OAuth without Plane 2 refresh races; verified 1:1 local/K8s/Cloudflare parity.
  - *Accepted Trade-Off:* Operators bind two ports (`:8000` internal sandbox proxy, `:8080` external admin/webhook ingress) in `deploy/` manifests (pre-wired out of the box in `deploy/docker-compose.yml`).

### 8.2 Dual-Listener Network & Execution Topology

```mermaid
flowchart LR
  BOARD["Board Client / CLI & External Webhooks"] -->|"sourdough_egress / Host\nPort :8080 (admin_ingress)"| P8080

  subgraph P1["Plane 1: Control Plane (Single Process: sourdough-server)"]
    P8080[":8080 admin_ingress\n• /v1/admin/* (incl. actions/call & SSE)\n• /v1/connectors/{name}/views/{view_id}\n• /v1/webhooks/{connector_name}\n• /healthz"]
    CORE["Core Company OS (19 Tables · 5 Pluggable Ports · Strict 3-Tier DIP)\nActionGateway · ConnectorService · Ledger & Usage · AuditService · Event Router"]
    P8000[":8000 sandbox_proxy (ShiftToken ONLY)\n• GET /v1/actions · GET /v1/actions/{name} · POST /v1/actions/call\n• /v1/llm/{provider}/* (OAuth Lock & API Key Proxy)\n• /v1/git/repo.git/* (Single-Repo Smart HTTP + Native pre-receive Path Gate)"]
    P8080 --- CORE --- P8000
  end

  subgraph P2["Plane 2: Isolated Sandbox (sourdough_sandbox_internal: internal=true)"]
    CLI["Unified ACP Harness (acpx --ttl 2 -> codex | claude | gemini · cwd=/repo/agents/<id>)\n• Zero Secrets · Zero Direct Internet · Zero Reach to :8080 · Zero Plane 2 MCP\n• Layer 1 & 4 SKILL.md Staged Outside /repo · sd CLI + sourdough_client + Standard git CLI"]
  end

  CLI -->|"ONLY Allowed L7 Egress: advertised_url (:8000)\nBearer ShiftToken"| P8000
```

**Normative Requirements (`REQ-EXE-01`..`06`):**
- `REQ-EXE-01` (**Dual-Listener TCP Isolation**): `sourdough-server` MUST serve sandbox-facing routes (`:8000` `sandbox_proxy`) and operator/webhook routes (`:8080` `admin_ingress`) on separate listeners/networks so Plane 2 sandboxes cannot reach `/v1/admin/*`, `/v1/webhooks/*`, or `/v1/connectors/*/views/*` at the TCP layer.
- `REQ-EXE-02` (**Stateless `:8000` JSON Action Interface**): `/v1/actions`, `/v1/actions/{action}`, and `/v1/actions/call` MUST operate statelessly (authenticating every request via `Authorization: Bearer <ShiftToken>` with zero sticky session state), consumed by `sd` CLI and stdlib `sourdough_client` without Plane 2 MCP server registration (`REQ-API-03`).
- `REQ-EXE-03` (**Centralized Plane 1 LLM Auth & Refresh Serialization**): Plane 2 CLIs MUST authenticate to `/v1/llm/{provider}/*` solely with the ephemeral sentinel `ShiftToken`. Plane 1 MUST normalize provider headers (`Bearer` vs. `x-api-key`) and serialize OAuth access-token refreshes under a single-writer Plane 1 lock so concurrent shifts never race on refresh tokens.
- `REQ-EXE-04` (**Phase 1 Unified ACP Execution**, updated by `ADR-45`): Phase 1 MUST deliver `AcpAdapter` (`acpx --ttl 2 --format json` + shift-end queue drain with zero `--mcp-config`) driving `codex`, `claude`, and `gemini` via explicit-`argv` `no-stdin` invocations—keeping `AgentAdapter` Protocol extensible to direct-CLI fallbacks or future ACP v2 adapters ([agent-design.md](agent-design.md)).
- `REQ-EXE-05` (**Guardrailed Memory Consolidation**): `Memory Consolidation` MUST run via `src/sourdough/agent/consolidation.py` triggered by recurring `memory.consolidation_due` timers (skipping at `$0` when idle, executing on the employee's own provider with `200 lines / 16 KiB` cap and `> 50%` anti-wipeout branch diversion) through the standard Shift pipeline and `/repo/agents/<id>/` Git persistence.
- `REQ-EXE-06` (**Verified Local-to-Cloud Provisioning Parity**): `deploy/docker-compose.yml` MUST provision the two isolated networks, restricted Docker socket proxy (when Docker fallback is used) or OpenShell gateway, mounted `/data` & `/run/secrets/*`, and opt-in Core profiles `--profile postgres`, `--profile nats`, and `--profile otel` matching Kubernetes and Cloudflare contracts with zero Core code changes.

---

## 9. Complete Locked Core Company OS Summary (All 5 Parts Locked)

All five design review parts (`Part 1`..`Part 5`, `ADR-08`..`ADR-16`) are locked and ready for Phase 1 implementation:

- **19 Normalized Core Tables (0 External Domain Tables):** `agents` (1) · `policies`, `policy_statements`, `policy_bindings` (3) · `event_subscriptions`, `timers`, `inbox`, `shifts` (4) · `work_items`, `work_entries`, `work_relations` (3) · `connectors`, `connector_outbox` (2) · `audit_log` (1) · `board_state` (`scope`, `ack_at_ns`, `ack_by`, `updated_at_ns`) (1) · `ledger_accounts`, `ledger_transactions`, `ledger_entries`, `usage_records` (4). *(Transport-private `event_stream` / `event_outbox` tables belong strictly to `runtime/events/`.)*
- **5 Pluggable Infrastructure Ports + 1 Dual-Listener Control Plane Proxy:** `Port 1: SandboxRuntime` (`runtime/sandbox/`, 7 compute-only methods) · `Port 2: RepoStore` (`runtime/repos/`) · `Port 3: StateStore` (`foundation/storage/`, bounded-context Store Protocols under `UnitOfWork`) · `Port 4: SecretStore` (`runtime/secrets/`, pure CRUD/resolve; redaction in `foundation/scrubbing.py`) · `Port 5: EventTransport` (`runtime/events/`) · plus **Dual-Listener Control Plane Proxy** (`runtime/proxy/`, `:8000`/`:8080`, wired via `foundation/contracts/proxy.py`).
- **Strict 3-Tier Dependency Inversion:** Shared `Protocol` contracts live exclusively in `foundation/contracts/`; all four Tier 1 packages (`runtime/`, `agent/`, `company/`, `external/`) are **100% mutually disjoint** with zero cross-imports, wired strictly at `server.py` / `cli.py`.
