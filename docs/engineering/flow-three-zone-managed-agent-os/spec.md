# Engineering Spec: Clean-Sheet Seven-Primitive Three-Zone Managed Agent OS (`flow-three-zone-managed-agent-os`)

Status: **Draft Specification** · Target Branch: `feat/flow-unified-always-on-onboarding` · Owner: Core Company OS, Agent Harness, Control Plane & External Plugin Boundaries

---

## 1. Intent & Architectural Principles

Sourdough is a managed operating system for an AI-staffed company. Every employee `Agent` operates as an isolated worker with one inbound `Queue`, one personal filesystem `Desk`, and one stateless `Runner`, governed by a central `Company` control plane and connected to the outside world strictly through secret-less `Connector` adapters and pure declarative `Domain` plugins.

This specification defines a clean-sheet architecture built from **seven core primitives** across **three isolated zones** (`Agent`, `Company`, `External`) backed by **15 `STRICT` SQLite tables**:

1. **Workplace-Grounded Naming:** Company, governance, and collaboration concepts use Sourdough's workplace vocabulary (`Company`, `Board`, `Principal`, `Employee`/`Agent`, `Role`, `Grant`, `Pause`, `Channel`, `Message`, `Request`, `Artifact`, `Journal`), while AI-agent runtime mechanisms use clear technical terms (`Queue`, `Desk`, `Runner`, `Skill`, `Event`, `Trigger`, `Gateway`, `Vault`, `Connector`, `Domain`).
2. **Strict Three-Zone Isolation:** `Agent` has zero direct SQLite database access, zero Vault/secret access, and zero direct external network egress from agent tools (`Runner` accesses remote LLM providers strictly via a Company-hosted LLM Inference Proxy in Zone 2, or runs local CLI adapters inside isolated `0o700` host CLI homes with all tools restricted to `GatewayClient`). `Company` owns authoritative state, policy, `Vault`, triggers, interactions, and the ledger without embedding domain-specific rules. `External` (`Connector` and `Domain`) has zero RBAC/permission logic, zero LLM execution loops, and zero schedulers or timers.
3. **Single Policy Choke Point:** Every internal and external mutation or read across the Company boundary flows through `gateway.call(actor, action, args)`. Authority is never inferred from titles, messages, UI controls, or tool presence.
4. **Zero Legacy Compatibility:** Because Sourdough has not yet shipped its first complete `v1` release, this specification defines the canonical clean-sheet `v1` architecture with **zero legacy compatibility shims, dual-write columns, fallback aliases, or migration scaffolding**.
5. **Conceptual Alignment with Recent Work (Without Legacy Shims):**
   - **Whole-Company Kill-Switch & Desktop Shell (PR #210):** Whole-company `Pause` (`scope_ref = 'company:all'`, per-cause `(pause_id, revision)`, unconditional interruption of all active shifts across all `cause_category` values with `emergency_shutdown` cancelling runs and halting the daemon, `operational_status` on `/v1/meta`, and `Sourdough.app` remaining open in an authoritative halted state with `sdRestart` launching into persisted `Paused` state) maps directly onto Primitive 1 (`Pause`) and read-only Control Plane projections. Legacy selective `board_pause` duty exemptions, `operator_pause`, loose scope aliases, and connector read exemptions during `company:all` are retired cleanly.
   - **Host Runtime Provider Settings & Runtime Binding (PR #211):** Isolated host runtime homes under `~/Library/Application Support/Sourdough/`, macOS Keychain secret references owned by Company `CompanyVault`, single-source `principal.runtime_binding_json` (replacing any dual-write `execution_profile` column), model-tier and cached-token `Journal` cost accounting, and non-private `audience_scope = 'company'` skill reads map directly onto Primitives 1, 2, 3, and 6—with zero Agent-side Vault resolution and zero domain-specific (`'paper'` / `allow_paper`) special cases in Core `Vault`.

---

## 2. Authority and Data Boundaries

### 2.1 Three-Zone Isolation Model

Sourdough partitions code and runtime authority into a shared `foundation/` kernel, **three non-overlapping Zones** (`agent/`, `company/`, `external/`), and a thin Composition Root (`resident` / `cli`):

```text
Tier 0: foundation/   (errors, SQLite STRICT/WAL kernel, typed cross-zone contracts)
           ▲
           ├──────────────────────────┬──────────────────────────┐
Tier 1:  agent/                    company/                    external/
      [Zone 1: Agent]           [Zone 2: Company OS]        [Zone 3: External]
      • 1 unified Queue         • Identity & Policy         • Connector (secret-less
      • 1 isolated Desk           (Principal, Role,           pure protocol adapter)
        (AGENTS.md, skills/,       Grant, Pause)            • Domain (pure declarative
         drafts, scratch)       • Gateway + Host Vault        schemas, actions, skills,
      • 1 stateless Runner      • Event & Trigger             event_topics, projections)
        (0% DB / Vault / Net)   • Interaction
                                  (Channel, Message,
                                   Request, Artifact)
                                • Ledger (Journal)
                                • Control Plane (read-only
                                  projections + Board IPC)
           ▲                          ▲                          ▲
           └──────────────────────────┴──────────────────────────┘
Tier 2: resident / cli  (Composition Root — wires ports, Gateway, and Domain plugins)
```

#### Zone Dependency & Isolation Matrix

| Package / Zone | Permitted Imports | Strictly Prohibited | Authoritative Ownership |
|---|---|---|---|
| `foundation/` | Standard library + `errors` | `agent/`, `company/`, `external/`, `resident`, `cli` | Typed cross-zone `Protocol` & `@dataclass` contracts, SQLite `STRICT`/WAL primitives |
| `agent/` **(Zone 1)** | `foundation/`, `errors` | `company/`, `external/`, `resident`, `cli`, `sqlite3` on `company.sqlite`, `Vault`, raw external HTTP/socket egress from agent tools or direct vendor API keys | `Runner` execution loop, local CLI / Company-proxy provider adapters, local `Desk` filesystem hygiene (`0o700`/`0o600`, `O_NOFOLLOW`, zero symlinks) |
| `company/` **(Zone 2)** | `foundation/`, `errors` | `agent/`, `external/`, `resident`, `cli`, hardcoded domain literals (e.g., `'trading'`, `'paper'`) | `company.sqlite` (15 `STRICT` Core tables), `CompanyVault` (Keychain/host secrets outside SQLite), Company LLM Inference Proxy, `Gateway`, RBAC/Pause, `Event`/`Trigger`, `Interaction`, `Journal`, Control Plane |
| `external/` **(Zone 3)** | `foundation/`, `errors` | `agent/`, `company/`, `resident`, `cli`, `CompanyVault`, `company.sqlite` Core writes, RBAC/Grant checks, LLM loops, timers/schedulers | Pure protocol `Connector` adapters (using ephemeral `MaskedSecret` passed per call by `Gateway`), pure declarative `Domain` plugins & domain-owned SQLite tables (via Composition-Root-bound `DomainContext`) |
| `resident`, `cli` **(Tier 2)** | `foundation/`, `agent/`, `company/`, `external/` | Business policy logic, RBAC evaluation, domain rules | Startup wiring, `GatewayClient` transport (`0o600` UDS or in-process), Company LLM Inference Proxy wiring, `DomainContext` SQLite binding, `Domain` & `Connector` registration |

**Concurrency Boundary:** Concurrency handling within an Agent is explicitly deferred beyond the single entry `Queue`. Each active `Agent` executes at most **one** `running` envelope at a time (enforced in `agent_queue` by a partial unique index); additional arrivals queue cleanly in `agent_queue` behind the active run.

---

### 2.2 The Seven Primitives

| # | Primitive | Zone | Core Concepts & SQLite Tables | Owned Responsibilities |
|---|---|---|---|---|
| 1 | **Identity & Policy** | Company | `principal`, `role`, `grant`, `pause` | `Principal` (`company`, `board`, `agent`, `service`; `runtime_binding_json`); reusable `Role` definitions; RBAC `Grant`s (`role_id` or direct `action_pattern` + `resource_pattern` + optional `expires_at_ns` / live `revoked_at_ns`); unconditional whole-company `Pause` (`company:all`) and action-scope holds. |
| 2 | **Gateway + Vault** | Company | `gateway_call` (+ Host `CompanyVault` outside SQLite) | Sole choke point `gateway.call(actor, action, args)`: authentication & run-fencing, fail-closed `Pause`, default-deny RBAC `Grant` check (zero cross-grant splicing), `Desk`/write-sink confidentiality containment, budget/rate checks, `CompanyVault` ephemeral `MaskedSecret` injection, Boundary A/B/C external outbox, and redacted audit logging. |
| 3 | **Agent** | Agent | `agent_queue` (Company-persisted) + Filesystem `Desk` + Stateless `Runner` | Strictly 1 unified entry `Queue` (`WakeEnvelope` + fenced active-run lease), 1 isolated `Desk` (`AGENTS.md`, `skills/`, `.desk/drafts/`, `.desk/scratch/`), and 1 `Runner` (`Runner.run_envelope(...)` returns `RunOutcome` to the Company dispatcher, which settles token cost into `Journal` in `try/finally`). |
| 4 | **Event & Trigger** | Company | `event`, `trigger_rule` | Append-only `Event` bus (`seq`, `topic`, `source_event_id` dedupe, `loop_depth` guard); `Trigger` (`timer` and `event` rules with `misfire_policy` & `overlap_policy`) routing uniformly into `agent_queue`. Authorized agents configure timers and event subscriptions via `Gateway`. |
| 5 | **Interaction** | Company | `channel`, `message`, `request`, `artifact` | `Channel`/`Message` (board, project, direct; FYI channel messages do not auto-wake by default); unified `Request` (`peer_request`, `handoff`, `permission`, `board_approval`); `Artifact` (Copy-on-Publish custody & `owner_epoch` compare-and-swap). |
| 6 | **Ledger** | Company | `journal` | Double-entry accounting `Journal` (`tx_id`-balanced `amount_minor` postings where `SUM(amount_minor) = 0` per `tx_id`) for provider turn costs, connector fees, capital, and settlements. |
| 7 | **External Plugin** | External | `connector`, `domain_plugin` | Secret-less pure protocol `Connector` (`describe_operations`, `execute`, `reconcile`) and pure declarative `Domain` (e.g., Trading: books, risk, settlement schemas, `actions()`, `skills()`, `event_topics()`, `projections()`—0% permissions/RBAC, 0% LLM loop, 0% scheduler/timers). |

#### Key Primitive Rules

1. **Identity & Policy (`Principal`, `Role`, `Grant`, `Pause`):**
   - Every actor (`company`, `board`, `agent`, `service`) is a `Principal`. Swapping an Agent's runtime or model updates `principal.runtime_binding_json` in place without changing `principal_id` or resetting `Queue`, `Desk`, or `Grant`s.
   - Principals holding delegation authority (`rbac.role.create`, `rbac.role.assign`) may register reusable `Role` templates and issue `Grant`s with an optional `expires_at_ns` within their own delegation ceiling (attenuation-only: equal or narrower scopes, resources, and expiration).
   - Agents lacking authority for an action receive a structured recoverable `policy_denied` response (`requestable=True`) and submit a unified `Request` (`request_kind='permission'`).
   - Company `Identity & Policy` owns **all** roles, grants, and pause scopes—including those governing domain-declared actions (`trading.order.submit`, etc.). `Domain` plugins never define RBAC roles, permission tables, or restriction policies.
   - `Pause` supports whole-company `scope_ref = 'company:all'` (plus optional domain-action restriction scopes such as `'execution:all'`) keyed by `(pause_id, revision)` so releasing an older pause never clears a stacked hold. Any active `company:all` `Pause`—across **all** `cause_category` values (`'board_pause'`, `'emergency_shutdown'`, `'safety_hold'`)—is unconditional: it halts `TriggerRouter`, halts `AgentWorker` queue claims, immediately interrupts all `'running'` `agent_queue` shifts, and causes `Gateway` Stage 2 to return `FORBID (code='paused')` for **all** `AgentPrincipal` calls (both read and mutating/external).

2. **Gateway + Vault (`gateway.call`):**
   - `gateway.call(actor, action, args, *, call_id, idempotency_key=None)` is the sole internal and external entry point.
   - **Zero Cross-Grant Splicing & Attenuation Intersection:** A single active `Grant` (via `role_id` or direct `action_pattern`) must cover both the required action and the target `resource_ref`. Permissions from two separate grants cannot be combined to authorize one call. When a grant references `role_id`, each `{action_pattern, resource_pattern}` entry inside `role.action_patterns_json` has an effective resource scope equal to the **intersection** of that role entry's `resource_pattern` and `grant.resource_pattern` (a role `grant` may narrow `resource_pattern`, never widen it).
   - **Live Expiry & Revocation:** `Grant.expires_at_ns` and `revoked_at_ns` are evaluated on every call against authoritative SQLite time; there are no cached offline bearer tokens.
   - **Confidentiality & Write-Sink Containment (Grounded in `Desk` / `Artifact` / `Gateway`):** `DeskHandle` exposes read-only `AGENTS.md` + `skills/` (`audience_scope = 'company'` reads never taint a run) and run-local `.desk/scratch/<run_id>/`. Reading or writing persistent private `.desk/drafts/` during an active run routes through `Gateway` (`gateway.call(actor, "desk.draft.read", ...)` / `"desk.draft.write"`), which atomically sets `agent_queue.private_desk_tainted = 1` for that active `run_id`; local CLI sandboxes (`codex_cli`, `gemini_cli`) granted OS-level private draft access are likewise marked `private_desk_tainted = 1` by the Company dispatcher before `Runner` starts. `Gateway` Stage 4 authoritatively enforces `write_sink_blocked` whenever `private_desk_tainted == 1` for `(company_id, run_id)` on any `is_external_write_sink` action or public publication bypass—Agents publish work explicitly through Copy-on-Publish `Artifact` creation (`artifact.publish`), which copies selected content out of `Desk` with secret/path scrubbing.
   - **Host `CompanyVault` Isolation:** Actual credential secrets live strictly outside `company.sqlite` (e.g., macOS Keychain or host secret store managed by `CompanyVault`). SQLite stores only opaque `connector.vault_key_ref` handles. `Gateway` resolves and wraps the secret into an ephemeral one-call `MaskedSecret` strictly on the outbound `Connector.execute` / `Connector.reconcile` call, redacting all secrets from `gateway_call` records and responses.

3. **Agent (`Queue`, `Desk`, `Runner`):**
   - **1 Unified `Queue` (`agent_queue`):** All wake sources (`onboarding`, `board_message`, `peer_message`, `request`, `handoff`, `timer`, `domain_event`) enqueue into the Agent's single `agent_queue` ordered by `(priority_tier ASC, next_attempt_at_ns ASC, created_at_ns ASC)`. Duplicate arrivals with the same `dedupe_key` coalesce **only** against existing `state = 'queued'` items; arrivals during a `'running'` shift queue behind the active run and execute on the next cycle. If a `Runner` yields `RunOutcome(status='waiting')` (e.g., awaiting a blocking `Request` decision), the dispatcher transitions `agent_queue.state` from `'running'` to `'waiting'` (clearing `run_id`, `fencing_token`, and `lease_expires_at_ns`), releasing `idx_agent_queue_one_running` so other queued work is not wedged; upon `interaction:request_decided` or request expiration, Company transitions matching `'waiting'` rows back to `'queued'`.
   - **1 Isolated `Desk`:** Stored at `<store_dir>/desks/<agent_id>/` (`0o700` dirs, `0o600` regular files, `O_NOFOLLOW`, zero symlinks/hardlinks):
     - Read-only projected inputs via `DeskHandle`: `AGENTS.md` and `skills/<skill_name>/SKILL.md` (synced strictly post-commit from Company & installed `Domain.skills()`, non-tainting).
     - Private work area: `.desk/drafts/` (accessed during active runs via `Gateway` `"desk.draft.read"` / `"desk.draft.write"`, setting `private_desk_tainted = 1`, and never shared until explicit Copy-on-Publish `Artifact`).
     - Ephemeral scratch: `.desk/scratch/<run_id>/` (run-local temporary files, wiped after run, excluded from checkpoints and shared memory).
   - **1 Stateless `Runner` & Model Inference Boundary (PR #211 Aligned):** Invoked by the Company dispatcher via `Runner.run_envelope(envelope, gateway, desk, binding) -> RunOutcome`. `Runner` mounts only `DeskHandle`, `GatewayClient`, and `RuntimeBinding`, returns `RunOutcome` (status + exact `input_tokens`, `cached_input_tokens`, `output_tokens`, `cost_minor`), and lets the Company dispatcher settle compute spend into `journal` inside `try/finally`. Agent tools have **0% direct external network** and **0% `CompanyVault`** access. For LLM inference:
     - **Remote API providers** (`openai`, `anthropic`, `gemini`) route strictly through a **Company-hosted LLM Inference Proxy** inside Zone 2 (`company/`), where `CompanyVault` injects the macOS Keychain API key, enforces active `Pause`, meters token usage for `Journal`, and calls the external vendor endpoint (`Runner` never touches API keys or vendor endpoints directly).
     - **Local CLI adapters** (`codex_cli`, `gemini_cli`) run inside their isolated `0o700` host CLI homes (`~/Library/Application Support/Sourdough/{Codex,Gemini}`) with all agent tools restricted strictly to `GatewayClient` over `0o600` UDS (zero `CompanyVault`, zero `company.sqlite`, zero direct tool egress).

4. **Event & Trigger (`Event`, `Trigger`):**
   - `Event` (`event` table) is an append-only Company bus with monotonic `seq`, `topic`, `producer_domain`, `producer_actor_id`, `source_event_id` (for idempotent external ingestion), `correlation_id`, `causation_id`, and `loop_depth`.
   - `Trigger` (`trigger_rule` table) unifies `timer` and `event` wakeup rules. Authorized Agents arm self-rules (`trigger.manage.self`) or company-wide rules (`trigger.manage.company`) via `gateway.call(...)`. `trigger_rule.topic_pattern` matches either an **exact topic** (e.g., `'board:message'`) or a **trailing `*` prefix glob** (e.g., `'interaction:request_*'` matches `'interaction:request_opened'` and `'interaction:request_decided'`).
   - `TriggerRouter` evaluates rules in atomic `BEGIN IMMEDIATE` ticks: checks `!is_paused(company_id, 'company:all')` first, enforces per-event anti-self-wake (`event.producer_actor_id != rule.target_agent_id`) and cascade loop breaker (`event.loop_depth < MAX_EVENT_LOOP_DEPTH`, default `6`), applies `misfire_policy` (`coalesce_single` | `skip_missed`) and `overlap_policy` (`buffer_one` | `skip`), and inserts into `agent_queue` with `UNIQUE(trigger_id, occurrence_key)`. Under `overlap_policy = 'buffer_one'`, `TriggerRouter` checks `EXISTS (SELECT 1 FROM agent_queue WHERE trigger_id = ? AND state = 'queued')` inside `BEGIN IMMEDIATE` so at most **1** `'queued'` envelope exists per `trigger_id` (advancing `next_fire_at_ns` / `last_event_seq` without piling up queued ticks while one run is active).
   - **UI Rule:** The Control Plane UI displays read-only scheduled `trigger_rule`s and queued/running `agent_queue` envelopes for visibility, and provides **zero per-agent manual Wake, Pause, or Resume buttons**.

5. **Interaction (`Channel`/`Message`, Unified `Request`, `Artifact`):**
   - `Channel` (`board`, `project`, `direct`) and `Message` handle workplace communication. `project`/`direct` messages default to `wake_policy = 'notify_only'` (no automatic wake unless an Agent subscribes via `trigger_rule` or a `Request` is created); `board` messages use `wake_policy = 'default'` and emit `board:message`.
   - `Request` unifies all four formal coordination workflows under `request_kind IN ('peer_request', 'handoff', 'permission', 'board_approval')` with explicit state machine transitions, cycle/hop-count guards (`peer_request`), custody CAS (`handoff`), JIT grant issuance (`permission`), and revision-checked Board sign-off (`board_approval`).
   - `Artifact` represents durable shared company assets (`document`, `code`, `dataset`, `skill`, `report`) created via Copy-on-Publish with `custodian_id` and `owner_epoch` compare-and-swap so shared assets outlive any individual Agent.

6. **Ledger (`Journal`):**
   - Single double-entry `journal` table grouping balanced postings by `tx_id` (`SUM(amount_minor) = 0` per `tx_id`). Records LLM turn spend (`provider_cost`), external connector fees (`connector_fee`), company capital (`capital`), settlements (`settlement`), and adjustments (`adjustment`), keyed idempotently by `(company_id, idempotency_key, leg_index)` where 0-based `leg_index` (`>= 0`) is assigned by `Gateway` across `DomainSettlement.journal_intents` (supporting multi-leg postings touching the same account within one transaction while rejecting duplicate replay).

7. **External Plugin (`Connector`, `Domain`):**
   - `Connector` is a secret-less pure protocol adapter (`describe_operations`, `execute`, `reconcile`) receiving one-call `MaskedSecret` strictly from Company `Gateway + Vault`.
   - `Domain` is a pure declarative domain package (`domain_name`, `version`, `schema_pack()`, `actions()`, `skills()`, `event_topics()`, `projections()`). Local domain actions use `handler(ctx, actor, args) -> DomainSettlement`, while external connector-backed actions declare an optional two-phase `prepare(ctx, actor, args) -> PreparedExternalCall` + `settle(ctx, result) -> DomainSettlement` contract driven atomically by Company `Gateway` across Boundary A/B/C (and `Connector.reconcile` recovery). For example, the Trading `Domain` declares Trading books, risk, and settlement SQLite schemas (bound via `DomainContext`), order/book actions, trading desk skills (`audience_scope = 'company'`), topics such as `trading:order_filled` and `trading:drift_detected`, and read-only book/position projections—with **0% permissions/RBAC, 0% LLM loops, and 0% schedulers/timers**.
   - **UI & Subscription Rule:** UI reads of `Domain.projections()` and read-only `Connector` state route strictly through the Control Plane / `Gateway` (never bypassing `Gateway + Vault` for authenticated connectors), while each `Agent` independently chooses whether to subscribe to domain events via `trigger_rule`.

---

### 2.3 One-Page Core Data Model

#### Core Tables Mapped to the Seven Primitives (15 `STRICT` Tables Total)

| # | Table Name | Primitive | Zone | Role in Clean-Sheet OS |
|---|---|---|---|---|
| 1 | `principal` | 1. Identity & Policy | Company | Unified actor registry (`company`, `board`, `agent`, `service`), `runtime_binding_json` (PR #211), `desk_path`, `next_fencing_token` |
| 2 | `role` | 1. Identity & Policy | Company | Reusable named RBAC role templates (`action_patterns_json`) registered by authorized principals |
| 3 | `grant` | 1. Identity & Policy | Company | Active RBAC assignments (`role_id` or direct `action_pattern` + `resource_pattern`), optional JIT `expires_at_ns`, live `revoked_at_ns` |
| 4 | `pause` | 1. Identity & Policy | Company | Whole-company (`company:all`) and action-scope holds keyed by `(pause_id, revision)` (PR #210) |
| 5 | `gateway_call` | 2. Gateway + Vault | Company | Single call idempotency, Boundary A/B/C external outbox state machine, and redacted audit log |
| 6 | `agent_queue` | 3. Agent | Company-persisted / Agent-consumed | Unified inbound `Queue` (`WakeEnvelope`) + fenced single-active-run lease (`run_id`, `fencing_token`, `lease_expires_at_ns`) |
| 7 | `event` | 4. Event & Trigger | Company | Append-only event bus (`seq`, `topic`, `source_event_id` dedupe, `loop_depth`) |
| 8 | `trigger_rule` | 4. Event & Trigger | Company | Company-owned `timer` and `event` wakeup rules (`misfire_policy`, `overlap_policy`) |
| 9 | `channel` | 5. Interaction | Company | Board, project, and direct communication channels |
| 10 | `message` | 5. Interaction | Company | Immutable channel messages (`wake_policy`: `default` vs `notify_only`) |
| 11 | `request` | 5. Interaction | Company | Unified workflow state machine (`peer_request`, `handoff`, `permission`, `board_approval`) |
| 12 | `artifact` | 5. Interaction | Company | Shared Copy-on-Publish assets with `custodian_id` and `owner_epoch` CAS |
| 13 | `journal` | 6. Ledger | Company | Double-entry accounting ledger (`tx_id`-balanced `amount_minor` postings) |
| 14 | `connector` | 7. External Plugin | Company-persisted / External-implemented | Secret-less external connector registry (`vault_key_ref`, `environment`, `endpoint_allowlist_json`, rate/budget limits) |
| 15 | `domain_plugin` | 7. External Plugin | Company-persisted / External-implemented | Registered pure declarative `Domain` manifests (`domain_name`, `version`, `manifest_json`) |

*(Domain-specific operational tables such as Trading books, orders, fills, positions, and settlements are owned by their respective `Domain` plugin via `Domain.schema_pack()`—bound at Composition Root startup as domain-prefixed tables or an `ATTACH`ed `<domain>.sqlite` inside Company's `BEGIN IMMEDIATE` transaction via `DomainContext`—and are excluded from the 15 Core OS tables.)*

#### Entity-Relationship Overview

```text
                          ┌───────────────┐
                          │   principal   │ (company | board | agent | service)
                          └───────┬───────┘
        ┌─────────────┬───────────┼───────────┬───────────────┬──────────────┐
        ▼             ▼           ▼           ▼               ▼              ▼
   ┌────────┐   ┌──────────┐  ┌───────┐  ┌─────────┐    ┌──────────┐   ┌───────────┐
   │  role  │   │  pause   │  │ event │  │ channel │    │ artifact │   │ connector │
   └────┬───┘   └──────────┘  └───────┘  └────┬────┘    └────┬─────┘   └───────────┘
        │                                     │              │         ┌───────────────┐
        ▼                                     ▼              │         │ domain_plugin │
   ┌────────┐   ┌──────────────┐         ┌─────────┐         │         └───────────────┘
   │ grant  │◄──┤   request    │◄────────┤ message │─────────┘
   └────────┘   └──────────────┘         └─────────┘
   (permission | handoff | peer_request | board_approval)

   ┌──────────────┐       ┌─────────────┐       ┌──────────────┐       ┌─────────┐
   │ trigger_rule │──────►│ agent_queue │──────►│ gateway_call │──────►│ journal │
   └──────────────┘       └─────────────┘       └──────────────┘       └─────────┘
   (timer | event)        (1 entry inbox        (auth, pause, RBAC,    (tx_id
                           + run lease)          outbox A/B/C, audit)   double-entry)
```

---

### 2.4 Complete Core SQLite DDL Schemas (`STRICT`)

All 15 Core tables live in `company.sqlite` with `STRICT`, `PRAGMA foreign_keys = ON`, `PRAGMA trusted_schema = OFF`, `PRAGMA journal_mode = WAL`, `PRAGMA synchronous = FULL` (plus `fullfsync = ON` and `checkpoint_fullfsync = ON` on macOS), `busy_timeout` set before `WAL`, exclusive non-blocking `flock` on `company.lock`, and `BEGIN IMMEDIATE` for every write transaction. Read-only connections (`mode=ro`, `query_only=ON`) keep snapshots short and never perform filesystem walks or network I/O inside read transactions.

```sql
-- ============================================================================
-- PRIMITIVE 1: IDENTITY & POLICY (Part 1: principal, role)
-- ============================================================================

CREATE TABLE principal (
    principal_id         TEXT PRIMARY KEY,
    company_id           TEXT NOT NULL REFERENCES principal(principal_id),
    kind                 TEXT NOT NULL CHECK (kind IN ('company', 'board', 'agent', 'service')),
    display_name         TEXT NOT NULL,
    title                TEXT NOT NULL DEFAULT '',
    manager_id           TEXT REFERENCES principal(principal_id),
    status               TEXT NOT NULL CHECK (status IN ('active', 'retired')) DEFAULT 'active',
    runtime_binding_json TEXT, -- Single authoritative {provider, model, adapter, profile_id} for kind='agent'
    desk_path            TEXT, -- Isolated filesystem Desk root for kind='agent'
    next_fencing_token   INTEGER NOT NULL DEFAULT 1 CHECK (next_fencing_token >= 1),
    metadata_json        TEXT NOT NULL DEFAULT '{}',
    created_at_ns        INTEGER NOT NULL,
    retired_at_ns        INTEGER
) STRICT;

CREATE INDEX idx_principal_company_kind
    ON principal(company_id, kind, status);

CREATE TABLE role (
    role_id              TEXT PRIMARY KEY,
    company_id           TEXT NOT NULL REFERENCES principal(principal_id),
    name                 TEXT NOT NULL,
    action_patterns_json TEXT NOT NULL, -- JSON array of {action_pattern, resource_pattern}
    revision             INTEGER NOT NULL DEFAULT 1,
    created_by           TEXT NOT NULL REFERENCES principal(principal_id),
    created_at_ns        INTEGER NOT NULL,
    UNIQUE (company_id, name)
) STRICT;

-- ============================================================================
-- PRIMITIVE 5: INTERACTION (channel, artifact, request, message)
-- ============================================================================

CREATE TABLE channel (
    channel_id    TEXT PRIMARY KEY,
    company_id    TEXT NOT NULL REFERENCES principal(principal_id),
    kind          TEXT NOT NULL CHECK (kind IN ('board', 'project', 'direct')),
    name          TEXT NOT NULL,
    visibility    TEXT NOT NULL CHECK (visibility IN ('company', 'members')) DEFAULT 'members',
    members_json  TEXT NOT NULL DEFAULT '[]',
    created_by    TEXT NOT NULL REFERENCES principal(principal_id),
    created_at_ns INTEGER NOT NULL,
    UNIQUE (company_id, name)
) STRICT;

CREATE TABLE artifact (
    artifact_id              TEXT PRIMARY KEY,
    company_id               TEXT NOT NULL REFERENCES principal(principal_id),
    channel_id               TEXT REFERENCES channel(channel_id),
    author_id                TEXT NOT NULL REFERENCES principal(principal_id),
    custodian_id             TEXT NOT NULL REFERENCES principal(principal_id),
    title                    TEXT NOT NULL,
    kind                     TEXT NOT NULL CHECK (kind IN ('document', 'code', 'dataset', 'skill', 'report')),
    revision                 INTEGER NOT NULL DEFAULT 1,
    visibility               TEXT NOT NULL CHECK (visibility IN ('company', 'project', 'board')) DEFAULT 'project',
    content_ref              TEXT NOT NULL,
    content_sha256           TEXT NOT NULL,
    owner_epoch              INTEGER NOT NULL DEFAULT 1,
    published_from_desk_hash TEXT,
    created_at_ns            INTEGER NOT NULL,
    updated_at_ns            INTEGER NOT NULL
) STRICT;

CREATE INDEX idx_artifact_custodian
    ON artifact(company_id, custodian_id, kind);

CREATE TABLE request (
    request_id          TEXT PRIMARY KEY,
    company_id          TEXT NOT NULL REFERENCES principal(principal_id),
    request_kind        TEXT NOT NULL CHECK (request_kind IN ('peer_request', 'handoff', 'permission', 'board_approval')),
    requester_id        TEXT NOT NULL REFERENCES principal(principal_id),
    target_principal_id TEXT REFERENCES principal(principal_id),
    channel_id          TEXT REFERENCES channel(channel_id),
    artifact_id         TEXT REFERENCES artifact(artifact_id),
    status              TEXT NOT NULL CHECK (status IN ('open', 'accepted', 'answered', 'declined', 'withdrawn', 'expired', 'cancelled')) DEFAULT 'open',
    revision            INTEGER NOT NULL DEFAULT 1,
    hop_count           INTEGER NOT NULL DEFAULT 0,
    payload_json        TEXT NOT NULL DEFAULT '{}',
    resolution_json     TEXT,
    decided_by          TEXT REFERENCES principal(principal_id),
    expires_at_ns       INTEGER,
    created_at_ns       INTEGER NOT NULL,
    updated_at_ns       INTEGER NOT NULL
) STRICT;

CREATE INDEX idx_request_target
    ON request(company_id, target_principal_id, status, request_kind);
CREATE INDEX idx_request_requester
    ON request(company_id, requester_id, status);

CREATE TABLE message (
    message_id    TEXT PRIMARY KEY,
    company_id    TEXT NOT NULL REFERENCES principal(principal_id),
    channel_id    TEXT NOT NULL REFERENCES channel(channel_id),
    sender_id     TEXT NOT NULL REFERENCES principal(principal_id),
    reply_to_id   TEXT REFERENCES message(message_id),
    body          TEXT NOT NULL,
    artifact_id   TEXT REFERENCES artifact(artifact_id),
    wake_policy   TEXT NOT NULL CHECK (wake_policy IN ('default', 'notify_only')) DEFAULT 'notify_only',
    created_at_ns INTEGER NOT NULL
) STRICT;

CREATE INDEX idx_message_channel
    ON message(company_id, channel_id, created_at_ns);

-- ============================================================================
-- PRIMITIVE 1: IDENTITY & POLICY (Part 2: grant, pause)
-- ============================================================================

CREATE TABLE "grant" (
    grant_id         TEXT PRIMARY KEY,
    company_id       TEXT NOT NULL REFERENCES principal(principal_id),
    principal_id     TEXT NOT NULL REFERENCES principal(principal_id),
    role_id          TEXT REFERENCES role(role_id),
    action_pattern   TEXT,
    resource_pattern TEXT NOT NULL DEFAULT '*',
    granted_by       TEXT NOT NULL REFERENCES principal(principal_id),
    request_id       TEXT REFERENCES request(request_id),
    expires_at_ns    INTEGER, -- Optional time-bounded JIT expiration
    revoked_at_ns    INTEGER, -- Immediate live revocation timestamp
    created_at_ns    INTEGER NOT NULL,
    CHECK ((role_id IS NOT NULL AND action_pattern IS NULL) OR (role_id IS NULL AND action_pattern IS NOT NULL))
) STRICT;

CREATE INDEX idx_grant_active_principal
    ON "grant"(company_id, principal_id, revoked_at_ns, expires_at_ns);

CREATE TABLE pause (
    pause_id       TEXT PRIMARY KEY,
    company_id     TEXT NOT NULL REFERENCES principal(principal_id),
    scope_ref      TEXT NOT NULL DEFAULT 'company:all', -- 'company:all' or action scope prefix (e.g. 'trading.order.*')
    revision       INTEGER NOT NULL DEFAULT 1,
    cause_category TEXT NOT NULL CHECK (cause_category IN ('board_pause', 'emergency_shutdown', 'safety_hold')),
    reason         TEXT NOT NULL,
    status         TEXT NOT NULL CHECK (status IN ('active', 'released')) DEFAULT 'active',
    triggered_by   TEXT NOT NULL REFERENCES principal(principal_id),
    released_by    TEXT REFERENCES principal(principal_id),
    created_at_ns  INTEGER NOT NULL,
    released_at_ns INTEGER
) STRICT;

CREATE INDEX idx_pause_active
    ON pause(company_id, status, scope_ref);

-- ============================================================================
-- PRIMITIVE 2: GATEWAY + VAULT (1 table; Host CompanyVault lives outside SQLite)
-- ============================================================================

CREATE TABLE gateway_call (
    seq                    INTEGER PRIMARY KEY AUTOINCREMENT,
    call_id                TEXT NOT NULL,
    company_id             TEXT NOT NULL REFERENCES principal(principal_id),
    actor_id               TEXT NOT NULL REFERENCES principal(principal_id),
    run_id                 TEXT,
    action                 TEXT NOT NULL,
    resource_ref           TEXT NOT NULL DEFAULT '',
    decision               TEXT NOT NULL CHECK (decision IN ('allow', 'deny', 'forbid', 'error')),
    effect_state           TEXT NOT NULL CHECK (effect_state IN ('none', 'prepared', 'dispatch_started', 'outcome_unknown', 'settled', 'failed')) DEFAULT 'none',
    dispatch_count         INTEGER NOT NULL DEFAULT 0,
    idempotency_key        TEXT,
    request_redacted_json  TEXT NOT NULL DEFAULT '{}',
    response_redacted_json TEXT,
    error_code             TEXT,
    created_at_ns          INTEGER NOT NULL,
    updated_at_ns          INTEGER NOT NULL,
    UNIQUE (company_id, call_id)
) STRICT;

CREATE UNIQUE INDEX idx_gateway_call_idemp
    ON gateway_call(company_id, idempotency_key)
    WHERE idempotency_key IS NOT NULL;
CREATE INDEX idx_gateway_call_outbox
    ON gateway_call(company_id, effect_state)
    WHERE effect_state IN ('prepared', 'dispatch_started', 'outcome_unknown');

-- ============================================================================
-- PRIMITIVE 4: EVENT & TRIGGER (event, trigger_rule)
-- ============================================================================

CREATE TABLE event (
    seq               INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id          TEXT NOT NULL,
    company_id        TEXT NOT NULL REFERENCES principal(principal_id),
    topic             TEXT NOT NULL,
    producer_domain   TEXT NOT NULL,
    producer_actor_id TEXT REFERENCES principal(principal_id),
    resource_ref      TEXT NOT NULL DEFAULT '',
    source_event_id   TEXT,
    correlation_id    TEXT NOT NULL,
    causation_id      TEXT,
    loop_depth        INTEGER NOT NULL DEFAULT 0,
    payload_json      TEXT NOT NULL DEFAULT '{}',
    occurred_at_ns    INTEGER NOT NULL,
    UNIQUE (company_id, event_id)
) STRICT;

CREATE UNIQUE INDEX idx_event_source_dedupe
    ON event(company_id, producer_domain, source_event_id)
    WHERE source_event_id IS NOT NULL;
CREATE INDEX idx_event_topic_seq
    ON event(company_id, topic, seq);

CREATE TABLE trigger_rule (
    trigger_id      TEXT PRIMARY KEY,
    company_id      TEXT NOT NULL REFERENCES principal(principal_id),
    target_agent_id TEXT NOT NULL REFERENCES principal(principal_id),
    trigger_kind    TEXT NOT NULL CHECK (trigger_kind IN ('timer', 'event')),
    rule_revision   INTEGER NOT NULL DEFAULT 1,
    enabled         INTEGER NOT NULL CHECK (enabled IN (0, 1)) DEFAULT 1,
    topic_pattern   TEXT,            -- Exact topic (e.g. 'board:message') or trailing '*' prefix glob (e.g. 'interaction:request_*')
    resource_filter TEXT,
    last_event_seq  INTEGER NOT NULL DEFAULT 0,
    next_fire_at_ns INTEGER,
    interval_ns     INTEGER,
    cooldown_ns     INTEGER,
    max_fires       INTEGER,
    fire_count      INTEGER NOT NULL DEFAULT 0,
    expires_at_ns   INTEGER,
    misfire_policy  TEXT NOT NULL CHECK (misfire_policy IN ('coalesce_single', 'skip_missed')) DEFAULT 'coalesce_single',
    overlap_policy  TEXT NOT NULL CHECK (overlap_policy IN ('buffer_one', 'skip')) DEFAULT 'buffer_one',
    label           TEXT NOT NULL,
    created_by      TEXT NOT NULL REFERENCES principal(principal_id),
    created_at_ns   INTEGER NOT NULL,
    updated_at_ns   INTEGER NOT NULL
) STRICT;

CREATE INDEX idx_trigger_active
    ON trigger_rule(company_id, enabled, trigger_kind, next_fire_at_ns);
CREATE INDEX idx_trigger_agent
    ON trigger_rule(company_id, target_agent_id, enabled);

-- ============================================================================
-- PRIMITIVE 3: AGENT QUEUE (1 table; Desk is FS, Runner is stateless)
-- ============================================================================

CREATE TABLE agent_queue (
    envelope_id         TEXT PRIMARY KEY,
    company_id          TEXT NOT NULL REFERENCES principal(principal_id),
    agent_id            TEXT NOT NULL REFERENCES principal(principal_id),
    source_kind         TEXT NOT NULL CHECK (source_kind IN ('onboarding', 'board_message', 'peer_message', 'request', 'handoff', 'timer', 'domain_event')),
    priority_tier       INTEGER NOT NULL CHECK (priority_tier BETWEEN 0 AND 4),
    state               TEXT NOT NULL CHECK (state IN ('queued', 'running', 'waiting', 'done', 'failed', 'cancelled', 'dead_letter')) DEFAULT 'queued',
    dedupe_key          TEXT,
    trigger_id          TEXT REFERENCES trigger_rule(trigger_id),
    trigger_revision    INTEGER,
    occurrence_key      TEXT,
    resource_ref        TEXT NOT NULL DEFAULT '',
    payload_json        TEXT NOT NULL DEFAULT '{}',
    correlation_id      TEXT NOT NULL,
    causation_id        TEXT,
    loop_depth          INTEGER NOT NULL DEFAULT 0,
    attempt_count       INTEGER NOT NULL DEFAULT 0,
    next_attempt_at_ns  INTEGER NOT NULL,
    run_id               TEXT,
    fencing_token        INTEGER,
    lease_expires_at_ns  INTEGER,
    private_desk_tainted INTEGER NOT NULL DEFAULT 0 CHECK (private_desk_tainted IN (0, 1)),
    last_error           TEXT,
    created_at_ns        INTEGER NOT NULL,
    updated_at_ns        INTEGER NOT NULL
) STRICT;

CREATE UNIQUE INDEX idx_agent_queue_one_running
    ON agent_queue(company_id, agent_id)
    WHERE state = 'running';
CREATE UNIQUE INDEX idx_agent_queue_queued_dedupe
    ON agent_queue(company_id, agent_id, dedupe_key)
    WHERE state = 'queued' AND dedupe_key IS NOT NULL;
CREATE UNIQUE INDEX idx_agent_queue_trigger_occ
    ON agent_queue(trigger_id, occurrence_key)
    WHERE trigger_id IS NOT NULL AND occurrence_key IS NOT NULL;
CREATE INDEX idx_agent_queue_claim
    ON agent_queue(company_id, agent_id, state, priority_tier, next_attempt_at_ns, created_at_ns);
CREATE INDEX idx_agent_queue_run
    ON agent_queue(company_id, run_id)
    WHERE run_id IS NOT NULL;

-- ============================================================================
-- PRIMITIVE 6: LEDGER (journal)
-- ============================================================================

CREATE TABLE journal (
    entry_id        TEXT PRIMARY KEY,
    company_id      TEXT NOT NULL REFERENCES principal(principal_id),
    tx_id           TEXT NOT NULL,
    entry_kind      TEXT NOT NULL CHECK (entry_kind IN ('provider_cost', 'connector_fee', 'capital', 'settlement', 'adjustment')),
    actor_id        TEXT REFERENCES principal(principal_id),
    run_id          TEXT,
    account         TEXT NOT NULL,
    currency        TEXT NOT NULL DEFAULT 'USD',
    amount_minor    INTEGER NOT NULL, -- Signed minor units; SUM(amount_minor) = 0 per tx_id
    idempotency_key TEXT NOT NULL,
    leg_index       INTEGER NOT NULL DEFAULT 0 CHECK (leg_index >= 0),
    reference_id    TEXT,
    metadata_json   TEXT NOT NULL DEFAULT '{}',
    occurred_at_ns  INTEGER NOT NULL,
    posted_at_ns    INTEGER NOT NULL,
    UNIQUE (company_id, idempotency_key, leg_index)
) STRICT;

CREATE INDEX idx_journal_tx
    ON journal(company_id, tx_id);
CREATE INDEX idx_journal_account
    ON journal(company_id, account, posted_at_ns);

-- ============================================================================
-- PRIMITIVE 7: EXTERNAL PLUGIN (connector, domain_plugin)
-- ============================================================================

CREATE TABLE connector (
    connector_id            TEXT PRIMARY KEY,
    company_id              TEXT NOT NULL REFERENCES principal(principal_id),
    plugin_name             TEXT NOT NULL,
    environment             TEXT NOT NULL CHECK (environment IN ('sandbox', 'external_test', 'live', 'internal')),
    endpoint_allowlist_json TEXT NOT NULL DEFAULT '[]',
    vault_key_ref           TEXT, -- Opaque handle into Host CompanyVault; zero secrets in SQLite
    rate_limit_json         TEXT NOT NULL DEFAULT '{}',
    budget_limit_minor      INTEGER,
    status                  TEXT NOT NULL CHECK (status IN ('active', 'disabled')) DEFAULT 'active',
    created_at_ns           INTEGER NOT NULL,
    UNIQUE (company_id, plugin_name, environment)
) STRICT;

CREATE TABLE domain_plugin (
    domain_name     TEXT NOT NULL,
    company_id      TEXT NOT NULL REFERENCES principal(principal_id),
    version         TEXT NOT NULL,
    status          TEXT NOT NULL CHECK (status IN ('installed', 'active', 'disabled')) DEFAULT 'active',
    manifest_json   TEXT NOT NULL, -- Declarative actions, skills, event_topics, projection descriptors
    installed_at_ns INTEGER NOT NULL,
    PRIMARY KEY (company_id, domain_name)
) STRICT;
```

---

### 2.5 Typed Interface Contracts (`foundation/contracts.py`)

All cross-zone boundaries use immutable `@dataclass(frozen=True)` DTOs and `typing.Protocol` interfaces with explicit error codes and invariants.

```python
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Literal, Mapping, Protocol, Sequence

# ============================================================================
# SHARED VALUE TYPES
# ============================================================================

PrincipalKind = Literal["company", "board", "agent", "service"]

GatewayErrorCode = Literal[
    "ok",
    "unauthenticated",
    "run_fenced",
    "paused",
    "policy_denied",
    "write_sink_blocked",
    "budget_exceeded",
    "invalid_args",
    "internal_error",
]


@dataclass(frozen=True)
class CallerPrincipal:
    company_id: str
    principal_id: str
    kind: PrincipalKind
    run_id: str | None = None
    fencing_token: int | None = None


@dataclass(frozen=True)
class ActionHints:
    read_only: bool = False
    destructive: bool = False
    idempotent: bool = False
    open_world: bool = False


@dataclass(frozen=True)
class CapabilitySpec:
    """Company-projected capability descriptor exposed to authorized callers."""
    action: str
    description: str
    hints: ActionHints
    input_schema: Mapping[str, Any]


@dataclass(frozen=True)
class CapabilityCatalog:
    authorized: tuple[CapabilitySpec, ...]
    requestable_actions: tuple[str, ...]


@dataclass(frozen=True)
class GatewayResponse:
    ok: bool
    call_id: str
    code: GatewayErrorCode
    data: Mapping[str, Any] | None = None
    missing_action: str | None = None
    resource_ref: str | None = None
    requestable: bool = False
    error_message: str | None = None


class MaskedSecret:
    """Ephemeral one-call secret wrapper injected solely by Company Gateway + Vault.

    Masks __repr__ and __str__ to prevent accidental logging or Desk leakage.
    """
    def __init__(self, value: str) -> None: ...
    def reveal_once(self) -> str: ...


# ============================================================================
# 1. GATEWAY CONTRACT (Company Zone — Sole Internal & External Choke Point)
# ============================================================================

class Gateway(Protocol):
    """Single Company choke point: gateway.call(actor, action, args).

    Pipeline Invariants:
    1. Authenticate CallerPrincipal, verify principal.status == 'active', verify active
       agent_queue (company_id, run_id, fencing_token, lease_expires_at_ns) via
       idx_agent_queue_run, and enforce (company_id, call_id) idempotency before side effects.
    2. Fail-closed Pause check: if any active 'company:all' pause exists (for ANY
       cause_category), immediately return FORBID (code='paused') for ALL AgentPrincipal
       calls (both read and mutating/external); only BoardPrincipal read/control calls and
       service outbox reconciliation (Connector.reconcile) proceed. Matching action-scope
       pauses also fail closed with code='paused'.
    3. Default-deny RBAC Grant evaluation: a single active Grant (role_id or direct
       action_pattern) with (expires_at_ns IS NULL OR expires_at_ns > now_ns) and
       revoked_at_ns IS NULL must cover BOTH action and resource_ref (zero cross-grant
       splicing; role grants intersect role entry resource_pattern with grant.resource_pattern).
    4. Confidentiality & write-sink guard + rate/budget reservation with zero-gap linearization:
       check agent_queue.private_desk_tainted == 1 for (company_id, actor.run_id); private
       Desk drafts (accessed via Gateway 'desk.draft.read'/'desk.draft.write' or local CLI
       draft mounts) never flow directly to external_write_sink without Copy-on-Publish;
       audience_scope='company' skill reads do not set private_desk_tainted.
    5. Dispatch to Company service (including 'desk.draft.*' & 'domain.projection.read'),
       pure local DomainActionSpec.handler, or two-phase DomainActionSpec.prepare ->
       Boundary A/B Connector (injecting MaskedSecret from Host CompanyVault) -> Boundary C
       DomainActionSpec.settle (atomic Domain tables + balanced journal + event +
       gateway_call='settled'); redact response; record gateway_call.
    """

    def call(
        self,
        actor: CallerPrincipal,
        action: str,
        args: Mapping[str, Any],
        *,
        call_id: str,
        idempotency_key: str | None = None,
    ) -> GatewayResponse: ...

    def list_capabilities(self, actor: CallerPrincipal) -> CapabilityCatalog: ...

    def is_paused(self, company_id: str, scope_ref: str = "company:all") -> bool: ...


# ============================================================================
# 2. CONNECTOR CONTRACT (External Zone — Secret-Less Pure Protocol Adapter)
# ============================================================================

@dataclass(frozen=True)
class ConnectorOperationSpec:
    operation: str
    hints: ActionHints
    input_schema: Mapping[str, Any]


@dataclass(frozen=True)
class VerifiedCallContext:
    company_id: str
    actor_id: str
    connector_id: str
    environment: Literal["sandbox", "external_test", "live", "internal"]
    endpoint_allowlist: tuple[str, ...]
    correlation_id: str


@dataclass(frozen=True)
class ConnectorResult:
    status: Literal["settled", "failed", "outcome_unknown"]
    external_ref: str | None
    payload: Mapping[str, Any]
    fee_minor: int = 0
    currency: str = "USD"
    error_code: str | None = None


class Connector(Protocol):
    """Pure protocol adapter: 0% Vault ownership, 0% RBAC, 0% company.sqlite access.

    Invariants:
    - Receives ephemeral MaskedSecret strictly from Company Gateway + Vault per call.
    - Disables automatic HTTP POST or redirect retries; returns 'outcome_unknown' on
      ambiguous transport failure so Company Boundary B/C can reconcile safely.
    """
    plugin_name: str

    def describe_operations(self) -> Sequence[ConnectorOperationSpec]: ...

    def execute(
        self,
        ctx: VerifiedCallContext,
        operation: str,
        payload: Mapping[str, Any],
        secret: MaskedSecret | None,
        idempotency_key: str,
    ) -> ConnectorResult: ...

    def reconcile(
        self,
        ctx: VerifiedCallContext,
        idempotency_key: str,
        secret: MaskedSecret | None,
    ) -> ConnectorResult: ...


# ============================================================================
# 3. DOMAIN CONTRACT (External Zone — Pure Declarative Domain Plugin)
# ============================================================================

class DomainContext(Protocol):
    """Domain-scoped SQLite handle bound at Composition Root startup inside Company's
    BEGIN IMMEDIATE transaction (domain-prefixed tables or ATTACHed <domain>.sqlite).
    Exposes zero access to Core tables, CompanyVault, RBAC, or network I/O.
    """
    company_id: str
    def execute(self, sql: str, params: Sequence[Any] = ()) -> Any: ...
    def query_all(self, sql: str, params: Sequence[Any] = ()) -> Sequence[Mapping[str, Any]]: ...


@dataclass(frozen=True)
class JournalIntent:
    entry_kind: Literal["provider_cost", "connector_fee", "capital", "settlement", "adjustment"]
    account: str
    currency: str
    amount_minor: int
    reference_id: str | None = None
    metadata: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class EventIntent:
    topic: str
    resource_ref: str
    source_event_id: str | None
    payload: Mapping[str, Any]


@dataclass(frozen=True)
class PreparedExternalCall:
    resource_ref: str
    idempotency_key: str
    connector_payload: Mapping[str, Any]
    environment: Literal["sandbox", "external_test", "live", "internal"] = "sandbox"


@dataclass(frozen=True)
class DomainSettlement:
    output: Mapping[str, Any]
    journal_intents: tuple[JournalIntent, ...] = ()
    event_intents: tuple[EventIntent, ...] = ()


class DomainActionHandler(Protocol):
    def __call__(
        self,
        ctx: DomainContext,
        actor: CallerPrincipal,
        args: Mapping[str, Any],
    ) -> DomainSettlement: ...


class DomainPrepareHandler(Protocol):
    def __call__(
        self,
        ctx: DomainContext,
        actor: CallerPrincipal,
        args: Mapping[str, Any],
    ) -> PreparedExternalCall: ...


class DomainSettleHandler(Protocol):
    def __call__(
        self,
        ctx: DomainContext,
        result: ConnectorResult,
    ) -> DomainSettlement: ...


class DomainProjectionReader(Protocol):
    def __call__(
        self,
        company_id: str,
        params: Mapping[str, Any],
    ) -> Mapping[str, Any]: ...


@dataclass(frozen=True)
class DomainActionSpec:
    """Declarative Domain action specification.

    Supports either:
    - Local domain action: handler(ctx, actor, args) -> DomainSettlement
    - Two-phase external action: connector_plugin + connector_operation +
      prepare(ctx, actor, args) -> PreparedExternalCall +
      settle(ctx, result) -> DomainSettlement (reused identically on Connector.reconcile).
    """
    action: str                      # Namespaced action, e.g. 'trading.order.submit'
    description: str
    hints: ActionHints
    is_external_write_sink: bool     # Used by Gateway Stage 4 write-sink guard
    input_schema: Mapping[str, Any]
    handler: DomainActionHandler | None = None
    connector_plugin: str | None = None
    connector_operation: str | None = None
    prepare: DomainPrepareHandler | None = None
    settle: DomainSettleHandler | None = None


@dataclass(frozen=True)
class DomainProjectionSpec:
    projection_id: str
    title: str
    reader: DomainProjectionReader   # Pure read-only view for Control Plane UI / Gateway 'domain.projection.read'


class Domain(Protocol):
    """Pure declarative domain pack: 0% permissions/RBAC, 0% LLM loop, 0% scheduler/timers.

    Invariants:
    - Declares only domain schemas, actions, skills, event_topics, and read projections.
    - Company Identity & Policy owns all Roles, Grants, and Pauses over declared actions.
    - Company Event & Trigger owns all timers and event subscriptions.
    """
    domain_name: str
    version: str

    def schema_pack(self) -> Sequence[str]: ...
    def actions(self) -> Sequence[DomainActionSpec]: ...
    def skills(self) -> Mapping[str, str]: ...          # skill_name -> markdown (audience_scope='company')
    def event_topics(self) -> Sequence[str]: ...        # e.g. ('trading:order_filled', 'trading:drift_detected')
    def projections(self) -> Sequence[DomainProjectionSpec]: ...


# ============================================================================
# 4. RUNNER CONTRACT (Agent Zone — Stateless Single-Shift Executor)
# ============================================================================

@dataclass(frozen=True)
class RuntimeBinding:
    provider: str
    model: str
    adapter: str
    profile_id: str


@dataclass(frozen=True)
class WakeEnvelope:
    envelope_id: str
    company_id: str
    agent_id: str
    source_kind: Literal[
        "onboarding",
        "board_message",
        "peer_message",
        "request",
        "handoff",
        "timer",
        "domain_event",
    ]
    priority_tier: int
    resource_ref: str
    payload: Mapping[str, Any]
    correlation_id: str
    causation_id: str | None
    loop_depth: int
    run_id: str
    fencing_token: int


@dataclass(frozen=True)
class RunOutcome:
    status: Literal["completed", "waiting", "transient_error", "fatal_error", "interrupted"]
    input_tokens: int
    cached_input_tokens: int
    output_tokens: int
    cost_minor: int
    currency: str = "USD"
    error_code: str | None = None


class GatewayClient(Protocol):
    """Agent-zone IPC (0o600 UDS) or in-process bridge forwarding solely to Company Gateway."""
    def list_capabilities(self) -> CapabilityCatalog: ...
    def call(
        self,
        action: str,
        args: Mapping[str, Any],
        *,
        call_id: str,
        idempotency_key: str | None = None,
    ) -> GatewayResponse: ...


class DeskHandle(Protocol):
    """Sandboxed local Desk operations.

    Exposes read-only AGENTS.md + skills/ (audience_scope='company', non-tainting) and
    run-local ephemeral scratch (.desk/scratch/<run_id>/). Persistent private .desk/drafts/
    reads/writes route via Gateway ('desk.draft.read' / 'desk.draft.write'), setting
    agent_queue.private_desk_tainted = 1 for the active run_id.
    """
    desk_root: Path
    scratch_dir: Path

    def read_skill(self, skill_name: str) -> str: ...
    def materialize_prefix(self) -> tuple[str, str]: ...  # (stable_prefix, stable_prefix_sha256)


class Runner(Protocol):
    """Stateless shift runner: 0% direct SQLite DB, 0% Vault/secrets, 0% agent tool network egress.

    Invariants:
    - Never receives store_path, WriterLease, or Vault handles.
    - Remote API providers (openai, anthropic, gemini) route through a Company-hosted LLM
      Inference Proxy in Zone 2 (CompanyVault injects Keychain API keys and enforces Pause);
      local CLI adapters (codex_cli, gemini_cli) run in isolated 0o700 host CLI homes with
      all tools restricted strictly to GatewayClient over 0o600 UDS.
    - Returns RunOutcome (with token usage) to the Company dispatcher, which settles cost
      into Ledger (journal) inside a try/finally block—even on interruption or error.
    """
    def run_envelope(
        self,
        envelope: WakeEnvelope,
        gateway: GatewayClient,
        desk: DeskHandle,
        binding: RuntimeBinding,
    ) -> RunOutcome: ...
```

---

## 3. End-to-End Core Workflow Traces

### Trace 1: Onboarding (First Day — Founding & Hiring)

1. **Company Setup / Hiring Transaction (`company/`, `BEGIN IMMEDIATE`):**
   - Inserts `principal` (`kind='agent'`, `status='active'`, `runtime_binding_json`, `desk_path='<store>/desks/<agent_id>'`, `next_fencing_token=1`).
   - Inserts initial `grant` rows within the delegator's authority (e.g., Founder role or Manager-assigned role/scopes).
   - Ensures baseline `channel` rows (`channel_id='board'`, `kind='board'`, `name='#board'`; `channel_id='general'`, `kind='project'`, `name='#general'`) exist and, on founding, publishes the domain-agnostic Company Charter `artifact` (`artifact_id='company-charter'`, `kind='document'`, `visibility='company'`).
   - Inserts baseline `trigger_rule` rows using the standard `trigger_rule` interface (`topic_pattern='board:message'`, `topic_pattern='domain:installed'`, and an initial recurring `timer` rule labeled `operating_cadence` with `misfire_policy='coalesce_single'` and `overlap_policy='buffer_one'` seeded for Founder at founding so the company runs continuously without Board prompts; `topic_pattern='interaction:request_*'` and `interaction:handoff_*` prefix-glob notifications as configured).
   - Inserts the Day-1 row into `agent_queue` (`source_kind='onboarding'`, `priority_tier=2`, `state='queued'`, `next_attempt_at_ns=now_ns`).
2. **Post-Commit `Desk` Projection:**
   - Strictly after SQLite commit, Company materializes read-only `AGENTS.md` (including the projected `Company Charter`, active roles, and active domains) and `skills/<name>/SKILL.md` (`audience_scope = 'company'` Core skills plus active `Domain.skills()`) inside the Agent's `Desk` (`0o700` dirs, `0o600` files, `O_NOFOLLOW`, zero symlinks).
   - Whenever a new `Domain` plugin is registered on an already-founded company, `Gateway.register_domain(...)` emits `event(topic='domain:installed')` so Founder wakes autonomously to integrate the new capability toward the Charter without manual Board nudges.
3. **Claim & `Runner` Execution:**
   - Company dispatcher confirms `!gateway.is_paused(company_id, 'company:all')`, atomically claims the `onboarding` row (`state='running'`, increments `principal.next_fencing_token`, sets `run_id` and `lease_expires_at_ns`), instantiates `WakeEnvelope(envelope_id, company_id, agent_id, source_kind='onboarding', priority_tier=2, resource_ref, payload, correlation_id, causation_id, loop_depth, run_id, fencing_token)`, and invokes `Runner.run_envelope(envelope, gateway_client, desk_handle, binding)`.
   - `Runner` calls `desk.materialize_prefix()` and `gateway_client.list_capabilities()` (which evaluates `grant`s without cross-grant splicing and returns authorized capabilities + requestable actions), reads `SKILL.md` lazily on demand via `desk.read_skill(...)` (non-tainting), inspects channels via `gateway_client.call(...)`, reads domain projections via `gateway_client.call("domain.projection.read", {"domain_name": ..., "projection_id": ..., "params": ...}, call_id=...)`, and optionally arms self-scheduled `trigger_rule`s (`trigger.upsert`).
4. **Settlement (`try/finally`):**
   - `Runner.run_envelope(...)` returns `RunOutcome` with token counts; the Company dispatcher settles `provider_cost` into `journal` (balanced `tx_id`) inside `try/finally` and transitions `agent_queue.state` from `'running'` to `'done'`.

### Trace 2: Board Message

1. **Board Submission:** Human Board submits a message via Board Client / Control Plane -> `gateway.call(BoardPrincipal, "channel.post", {channel_id: "board", body}, call_id=...)` (targeting `#board`).
2. **Gateway & Event Emission (`BEGIN IMMEDIATE`):**
   - Gateway Stages 1–3 verify `BoardPrincipal` and `channel.post` `grant`.
   - Inserts `message(channel_id='board', wake_policy='default')` into `message`, inserts `event(topic='board:message', producer_domain='core', producer_actor_id=board_id, loop_depth=0)` into `event`, and records `gateway_call(decision='allow', effect_state='settled')`.
3. **Trigger Routing & Priority Steering:**
   - `TriggerRouter` verifies `!is_paused(company_id, 'company:all')`, matches Founder's `trigger_rule(topic_pattern='board:message')`, advances `last_event_seq`, and inserts an `agent_queue` row (`source_kind='board_message'`, `priority_tier=0`, `state='queued'`, `occurrence_key='event:<seq>'`).
   - If the Founder currently has an active `'running'` shift on a lower-priority envelope (`priority_tier=3`), the `tier=0` `agent_queue` row waits cleanly at the front of `agent_queue` without mutating or corrupting the in-flight run and is claimed first on the next cycle.
4. **Execution & Reply:**
   - Dispatcher claims the `tier=0` `agent_queue` row, materializes `WakeEnvelope(source_kind='board_message', priority_tier=0, ...)`, runs `Runner.run_envelope(...)`, settles token spend into `journal` in `try/finally`, and Founder replies via `gateway.call(Founder, "channel.post", {channel_id: "board", ...}, ...)`. Read-only Control Plane projections reflect the new `message`.

### Trace 3: Unified `Request` (`peer_request`, `handoff`, `permission`, `board_approval`)

1. **Sub-Flow A — Unauthorized Agent Requests Permission (`request_kind='permission'`):**
   - Agent A invokes `gateway.call(A, "trading.order.submit", {...})`. Stage 3 finds no single active `grant` covering `trading.order.submit` and target `resource_ref`, returning `GatewayResponse(ok=False, code='policy_denied', missing_action='trading.order.submit', resource_ref=..., requestable=True)`.
   - Agent A invokes `gateway.call(A, "request.create", {request_kind: "permission", action_pattern: "trading.order.submit", resource_pattern: "connector:sandbox:*", ttl_seconds: 3600, justification: "..."})`.
   - Gateway inserts `request(request_kind='permission', status='open', revision=1)` and emits `event(topic='interaction:request_opened')`. Company routes to an active Manager holding `request.decide` + the requested authority (or sets `request_kind='board_approval'` if Board escalation is required).
   - `TriggerRouter` wakes Approver -> Approver calls `gateway.call(Approver, "request.decide", {request_id, expected_revision: 1, decision: "accept", ttl_seconds: 3600})`.
   - Gateway atomically updates `request(status='accepted', decided_by=Approver)`, inserts `grant(principal_id=A, action_pattern=..., expires_at_ns=now + 3600s)`, and emits `event(topic='interaction:request_decided')`. Post-commit `Desk` sync updates Agent A's capability summary; `TriggerRouter` wakes Agent A (`priority_tier=1`), and Agent A retries `trading.order.submit` before `expires_at_ns`.
2. **Sub-Flow B — Formal Work Handoff (`request_kind='handoff'`):**
   - Agent A invokes `gateway.call(A, "request.create", {request_kind: "handoff", target_principal_id: B, artifact_id: X})`. Gateway reads `artifact(X).owner_epoch` and stores `expected_owner_epoch` inside `request.payload_json`. When Agent B calls `gateway.call(B, "request.decide", {request_id, expected_revision, decision: "accept"})`, Gateway atomically executes `UPDATE artifact SET custodian_id = B, owner_epoch = owner_epoch + 1, updated_at_ns = now_ns WHERE artifact_id = X AND owner_epoch = expected_owner_epoch` (checking `changes() == 1` inside `BEGIN IMMEDIATE`) and marks `request.status = 'accepted'`—**without** creating or transferring any `grant`s.
3. **Sub-Flow C — Peer Request (`request_kind='peer_request'`):**
   - `request.create` enforces transitive mutual-wait cycle detection (`A -> B -> A` rejected with `invalid_args`) and `hop_count` ceilings; lifecycle transitions `open -> answered | declined | expired | cancelled` emit `interaction:request_decided` without granting authority.
4. **Sub-Flow D — Board Approval (`request_kind='board_approval'`):**
   - High-trust actions or escalated permission requests create `request(request_kind='board_approval', status='open', revision=1)`. Only `BoardPrincipal` may call `request.decide` with `{request_id, expected_revision}` (zero timeout auto-approval; free-text channel replies never approve). Each approval applies strictly to the referenced `(request_id, revision)`.

### Trace 4: Self-Scheduled Timer

1. **Arming Timer:** An Agent holding `trigger.manage.self` calls `gateway.call(A, "trigger.upsert", {trigger_kind: "timer", interval_ns: 900_000_000_000, misfire_policy: "coalesce_single", overlap_policy: "buffer_one", label: "book_check"})`.
2. **Gateway Authorization & Persistence:** Gateway Stage 3 verifies `trigger.manage.self` and confirms `target_agent_id == A`. Inserts or updates `trigger_rule` (`rule_revision += 1`, `next_fire_at_ns = now_ns + interval_ns`).
3. **Timer Tick (`BEGIN IMMEDIATE`):**
   - When `now_ns >= next_fire_at_ns` and `!is_paused(company_id, 'company:all')`, `TriggerRouter` checks `overlap_policy`: if `overlap_policy == 'skip'` and Agent A already has a `'queued'` or `'running'` envelope for this `trigger_id`, it advances `next_fire_at_ns` without enqueuing; if `overlap_policy == 'buffer_one'`, it checks `EXISTS (SELECT 1 FROM agent_queue WHERE trigger_id = ? AND state = 'queued')` so at most **1** `'queued'` envelope accumulates per `trigger_id` across repeated ticks while an active run is in progress.
   - Otherwise, in one atomic transaction, it updates `next_fire_at_ns`, increments `fire_count`, and inserts an `agent_queue` row (`source_kind='timer'`, `priority_tier=3`, `state='queued'`, `trigger_id`, `trigger_revision`, `occurrence_key='timer:<scheduled_ns>'`), claimed at dispatch as `WakeEnvelope(source_kind='timer', priority_tier=3, ...)`.
4. **Level-Triggered Execution:** `Runner` wakes, reads current authoritative state through `Gateway`, acts only on the live delta, and returns `RunOutcome` for Company `try/finally` `journal` settlement.

### Trace 5: External Trading Event Subscription

1. **Plugin Registration & Agent Subscription:** At startup, the Composition Root registers the pure Trading `Domain` (`domain_plugin`: books/risk/settlement schemas bound via `DomainContext`, `actions()`, `skills()`, `event_topics()`, `projections()`) and secret-less `Connector` (`connector` with opaque `vault_key_ref`). The Control Plane UI renders Trading books and positions through Control Plane / `Gateway` via `Domain.projections()` (and `Gateway + Vault`-mediated read-only `Connector` queries—never bypassing `Gateway + Vault`). Agent A independently subscribes via `gateway.call(A, "trigger.upsert", {trigger_kind: "event", topic_pattern: "trading:order_filled"})`.
2. **External Fact Ingestion (Zero Unmodeled Domain Scheduler):** An inbound `Connector` feed/webhook OR an Agent-subscribed `trigger_rule` invoking `trading.reconcile` through `Gateway` observes a fill, runs `DomainActionSpec.handler(domain_ctx, actor, args) -> DomainSettlement` inside Company's `BEGIN IMMEDIATE` boundary to update Trading tables via `DomainContext`, and directs `Gateway` to emit `event(topic='trading:order_filled', producer_domain='trading', source_event_id=fill_id)` (deduplicated via `(company_id, producer_domain, source_event_id)`). Independently, Company `Gateway` outbox recovery (`service` principal) reconciles any `outcome_unknown` `gateway_call` rows via `Connector.reconcile` -> `DomainActionSpec.settle`.
3. **Trigger Routing:** `TriggerRouter` checks `!is_paused`, verifies `producer_actor_id != A` (anti-self-wake) and `loop_depth < 6`, advances `trigger_rule.last_event_seq`, and inserts an `agent_queue` row (`source_kind='domain_event'`, `priority_tier=3`, `state='queued'`, `resource_ref='trading:book:...'`, `occurrence_key='event:<seq>'`), claimed at dispatch as `WakeEnvelope(source_kind='domain_event', priority_tier=3, ...)`.
4. **Outbound Order via Boundary A/B/C + `CompanyVault`:**
   - `Runner` wakes, inspects live Trading state via `gateway_client.call("domain.projection.read", {"domain_name": "trading", "projection_id": "book_summary", "params": {...}}, call_id=...)`, and submits an order via `gateway_client.call("trading.order.submit", {...}, call_id=..., idempotency_key=...)`.
   - Gateway runs Stages 1–4 (fencing via `idx_agent_queue_run`, unconditional `Pause` check, single-Grant RBAC, `private_desk_tainted` write-sink/budget check). Inside `BEGIN IMMEDIATE` (**Boundary A**), Gateway invokes `DomainActionSpec.prepare(domain_ctx, A, args) -> PreparedExternalCall` (validating against Trading tables via `DomainContext` and returning `connector_payload`, `resource_ref`, `idempotency_key`) and writes `gateway_call(effect_state='prepared', dispatch_count=0)`.
   - Gateway CAS-updates `gateway_call` to `dispatch_started` / `dispatch_count=1` (**Boundary B**), resolves `connector.vault_key_ref` via Host `CompanyVault` into an ephemeral `MaskedSecret`, and calls `Connector.execute(verified_ctx, spec.connector_operation, prepared.connector_payload, secret, prepared.idempotency_key)` with POST/redirect auto-retries disabled.
   - Upon `ConnectorResult(status='settled' | 'failed')`, inside a single `BEGIN IMMEDIATE` transaction (**Boundary C**), Gateway invokes `DomainActionSpec.settle(domain_ctx, result) -> DomainSettlement` (updating Trading tables via `DomainContext` and returning balanced fill + fee `JournalIntent`s and `EventIntent(topic='trading:order_filled')`), verifies `SUM(amount_minor) == 0` per `tx_id`, writes `journal` (assigning 0-based `leg_index` across `DomainSettlement.journal_intents` under the shared `idempotency_key`, enforced by `UNIQUE (company_id, idempotency_key, leg_index)`) and `event` into `company.sqlite`, and marks `gateway_call(effect_state='settled')`. If a crash or timeout leaves the call in `outcome_unknown`, Company `Gateway` outbox recovery (`service` principal) calls `Connector.reconcile(verified_ctx, idempotency_key, secret)` and runs the exact same `DomainActionSpec.settle(domain_ctx, result)` inside Boundary C before any state mutation or budget release.

### Trace 6: Whole-Company `Pause` (PR #210 Aligned)

1. **Activation:** Board calls `gateway.call(Board, "pause.activate", {scope_ref: "company:all", cause_category: "board_pause" | "emergency_shutdown" | "safety_hold", reason}, call_id=...)`. Gateway inserts `pause(pause_id='P1', scope_ref='company:all', revision=1, status='active')`. Across **all** `cause_category` values, Company immediately interrupts all active `'running'` `agent_queue` shifts (each `Runner` settles incurred token spend into `journal` in `try/finally` with `RunOutcome.status='interrupted'`):
   - Under `'board_pause'` or `'safety_hold'`, active `agent_queue` rows transition `'running' -> 'queued'` (clearing `run_id`, `fencing_token`, and `lease_expires_at_ns`) so interrupted shifts resume cleanly post-pause.
   - Under `'emergency_shutdown'`, active `agent_queue` rows transition `'running' -> 'cancelled'` (clearing `run_id`, `fencing_token`, and `lease_expires_at_ns`) per PR #210 and trigger resident daemon shutdown.
2. **Global Freeze Enforcement:** While any `status = 'active'` row exists for `scope_ref = 'company:all'` (regardless of `cause_category`):
   - `TriggerRouter` halts immediately (inbound `event`s and overdue `trigger_rule` timers remain parked without data loss).
   - `AgentWorker` / Company dispatcher runs expired-lease reclamation only and stops claiming or starting **all** `agent_queue` envelopes (zero duty exemptions).
   - `gateway.call(...)` Stage 2 returns `FORBID` (`code='paused'`) for **all** `AgentPrincipal` calls—both read and mutating/external (zero exemptions).
   - Only `BoardPrincipal` read/control calls (`pause.release`, `pause.activate`, durable `channel.post` without waking Agents, Control Plane read-only projections including `/v1/meta` `operational_status`) and `service` outbox reconciliation (`Connector.reconcile` -> `DomainActionSpec.settle` for already-dispatched `outcome_unknown` `gateway_call` rows) proceed safely.
   - `Sourdough.app` remains open displaying the halted status; `sdRestart` respawns the daemon directly into the persisted `Paused` state.
   - Independent causes (`P2`) may stack simultaneously.
3. **Per-Cause Resume & Anti-Storm Recovery:** Board calls `gateway.call(Board, "pause.release", {pause_id: "P1", expected_revision: 1}, call_id=...)`. Gateway CAS-releases only `P1`; if `P2` remains active, the Company stays paused. Once zero active `company:all` pauses remain, `TriggerRouter` resumes: recurring timers configured with `misfire_policy = 'coalesce_single'` emit **at most 1** catch-up `agent_queue` row and advance `next_fire_at_ns` past `now_ns`, preventing post-pause wake storms.

---

## 4. Allowed and Prohibited Behavior

### Allowed Behavior

- **Gateway Mediation:** All Agent actions—internal Company mutations, `.desk/drafts/` reads/writes (`desk.draft.read` / `desk.draft.write`), `Artifact` publication, `Request` creation/decision, `Trigger` configuration, `domain.projection.read`, and `Connector`/`Domain` execution—flow exclusively through `GatewayClient -> gateway.call(...)`.
- **Agent-Driven Subscriptions & UI Transparency:** Control Plane UI renders read-only `trigger_rule` schedules, `agent_queue` items, whole-company `Pause` status (`operational_status`), and `Domain.projections()` / read-only `Connector` data routed strictly through Control Plane / `Gateway` (never bypassing `Gateway + Vault`), while each `Agent` chooses whether to subscribe to events via `trigger_rule`.
- **Safe `Desk` & Skill Access:** Agents read projected `AGENTS.md` and `audience_scope = 'company'` `skills/` via `DeskHandle` (non-tainting) and use ephemeral `.desk/scratch/<run_id>/`, read/write persistent private notes in `.desk/drafts/` via `Gateway` (setting `private_desk_tainted = 1`), and publish explicitly via Copy-on-Publish `Artifact`s.

### Prohibited Behavior

- **Agent Zone Violations:** Passing `store_path`, `WriterLease`, raw database connections, `CompanyVault` handles, raw vendor API keys, or direct external network egress to `Runner` or Agent tools (including bypassing the Company-hosted LLM Inference Proxy for remote API providers) is prohibited.
- **External Zone Violations:** Embedding RBAC/permission checks, `Grant` tables, LLM shift loops, or custom schedulers/timers inside `Domain` or `Connector` is prohibited. Storing raw secrets in `company.sqlite` or instantiating `CompanyVault` inside `external/` is prohibited.
- **UI Control Violations:** Exposing per-agent manual `Wake`, `Pause`, `Resume`, or schedule-editor buttons in the UI is prohibited. Whole-company `Pause` / `Resume` / `Emergency Shutdown` is the sole execution stop/start control in the Control Plane chrome.
- **Policy Bypass & Cross-Grant Splicing:** Combining two partial `Grant`s to satisfy one call, caching offline permission tokens across calls, auto-approving `board_approval` requests on timeout, or exempting specific Agent duties or read calls during `company:all` `Pause` is prohibited.
- **External-Research Leakage:** Including any external product, vendor, paper, video, person, comparison, URL, or private research-vault path in Sourdough code, specs, commits, or PRs is prohibited.

---

## 5. Lifecycle Failures & Zero-Legacy Compatibility

### Lifecycle Failure Semantics

1. **Runner Crash, Lease Expiry & `'waiting'` Yield:** If a `Runner` process terminates unexpectedly, its `agent_queue` row stays `'running'` until `lease_expires_at_ns` passes. The dispatcher reclaims expired leases back to `'queued'` (with exponential `next_attempt_at_ns` backoff up to `max_attempts`, then `'dead_letter'`), while `principal.next_fencing_token` increments on the next claim so stale callbacks from the dead run are rejected with `run_fenced`. If a `Runner` yields `RunOutcome(status='waiting')` (e.g., awaiting a blocking `Request`), the dispatcher transitions `agent_queue` `'running' -> 'waiting'` (clearing `run_id`, `fencing_token`, and `lease_expires_at_ns` to release `idx_agent_queue_one_running`) until `interaction:request_decided` or request expiry transitions it back to `'queued'`.
2. **Whole-Company `Pause` vs. In-Flight External Effects:** Activating `Pause` interrupts active `agent_queue` shifts (`'board_pause'` / `'safety_hold'` -> `'queued'`; `'emergency_shutdown'` -> `'cancelled'`) and settles incurred LLM spend in `try/finally`, while never erasing or blindly retrying an already-dispatched `gateway_call` in `dispatch_started` or `outcome_unknown`. `Connector.reconcile(ctx, idempotency_key, secret)` -> `DomainActionSpec.settle(domain_ctx, result)` resolves `outcome_unknown` records against the external source of record and posts balanced `journal` settlements across Boundary C if an external effect occurred.
3. **Expired `Grant` & Employee Retirement:** Temporary `Grant`s (`expires_at_ns`) expire automatically on the next `gateway.call(...)` without background sweep lag. Retiring an employee (`principal.status = 'retired'`) atomically revokes all active `grant`s, disables targeting `trigger_rule`s, cancels queued `agent_queue` work, interrupts active runs, and preserves shared `artifact` custody on `custodian_id` (transferable via `owner_epoch` CAS) so company assets outlive their author.
4. **Cascade Loop & Poison-Pill Protection:** `TriggerRouter` refuses to enqueue any `event` with `loop_depth >= 6` and enforces per-event anti-self-wake. Fatal `policy_denied`, `run_fenced`, or `invalid_args` envelope failures transition to `'failed'` rather than spinning in retry loops.

### Zero-Legacy Compatibility

- **No Dual-Write or Legacy Shims:** Prior to Sourdough's first complete `v1` release, zero deprecated tables, fallback profile columns, selective pause exemptions, or legacy IPC aliases are supported.
- **Conceptual PR Mapping:**
  - **PR #210 concepts** (`emergency_shutdown`, `company:all`, `(pause_id, revision)`, `operational_status`, `Sourdough.app` `sdRestart` into persisted `Paused` state) live cleanly in Primitive 1 (`pause`) and read-only Control Plane projections, without `board_pause`/`operator_pause` exemptions or loose scope aliases.
  - **PR #211 concepts** (isolated host CLI homes, Keychain-backed `CompanyVault` + Company LLM Inference Proxy, single-source `principal.runtime_binding_json`, model-tier/cached-token `journal` pricing, `audience_scope = 'company'` skill reads) live cleanly in Primitives 1, 2, 3, and 6, without `execution_profile` dual-writes, `allow_paper`/`'paper'` special cases, or Agent-side Vault access. During implementation, PR #211's in-place `principal.runtime_binding_json` updates supersede the older immutable execution profile sentence in `docs/glossary.md` (follow-up doc sync).

---

## 6. Requirement-Linked Acceptance Evidence

| Requirement | Acceptance Criterion | Deterministic Verification Evidence |
|---|---|---|
| **R1 — 7 Primitives & 15 `STRICT` Tables** | Spec defines strictly the 7 primitives backed by 15 `STRICT` SQLite tables with zero unapproved ceremony/learning/qualification tables. | Schema DDL inspection & SQLite execution check confirm exactly 15 `CREATE TABLE ... STRICT` statements (`principal`, `role`, `grant`, `pause`, `gateway_call`, `agent_queue`, `event`, `trigger_rule`, `channel`, `message`, `request`, `artifact`, `journal`, `connector`, `domain_plugin`) with valid PKs, FKs, and indexes. |
| **R1 / R3 — Strict Three-Zone Isolation** | `Agent` has 0% DB/Vault/network; `Domain` has 0% RBAC/LLM/scheduler; `Connector` is secret-less; `Gateway` is sole choke point. | Section 2.1–2.2 & Section 2.5 define AST/runtime boundaries, zero `store_path`/`WriterLease`/`Vault` in `Runner`, pure declarative `Domain` (`actions`, `skills`, `event_topics`, `projections` only), and single `gateway.call(...)` enforcement. |
| **R2 — Typed Interface Contracts** | Explicit typed Python `Protocol` & `@dataclass` contracts for `Gateway`, `Connector`, `Domain`, and `Runner`. | Section 2.5 specifies full typed signatures, DTOs (`CallerPrincipal`, `GatewayResponse`, `MaskedSecret`, `ConnectorResult`, `DomainContext`, `PreparedExternalCall`, `DomainSettlement`, `DomainActionSpec`, `WakeEnvelope`, `RunOutcome`), error codes, and invariants. |
| **R2 — Six Core Workflow Traces** | Step-by-step E2E traces for Onboarding, Board Message, Unified `Request`, Self-Scheduled Timer, External Trading Event Subscription, and Whole-Company `Pause`. | Section 3 traces all 6 workflows end-to-end across zones, naming exact tables mutated, `gateway.call` checks, events emitted, `try/finally` `Journal` settlement, and failure recovery. |
| **R1 / R3 — UI & PR #210/#211 Alignment** | UI shows scheduled/queued triggers without per-agent wake/pause/resume buttons; UI renders Domain data via Domain/Connector; zero legacy shims; brief PR #210/#211 alignment. | Sections 1, 2.2, 4, and 5 enforce UI trigger visibility, zero per-agent controls, Domain/Connector UI rendering, zero legacy shims, and concise PR #210/#211 mapping. |
| **R4 — English, Spec-Only & Privacy** | Written 100% in English inside `docs/engineering/flow-three-zone-managed-agent-os/spec.md` only; zero third-party product/vendor/paper/video names, comparisons, URLs, or private research paths. | Manual audit + `reference_guard.py staged` exit `0` with empty stderr/stdout; `git status --short` shows only `docs/engineering/flow-three-zone-managed-agent-os/spec.md`; zero commits/pushes. |
