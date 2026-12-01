# Engineering Spec: Clean-Sheet Three-Zone Managed Agent OS (`flow-three-zone-managed-agent-os`)

Status: **Implemented Specification** · Target Branch: `feat/flow-unified-always-on-onboarding` · Owner: Core Company OS, Agent Harness, Control Plane & External Plugin Boundaries

---

## 1. Intent & Architectural Principles

Sourdough is a managed operating system for an AI-staffed company. Every employee `Agent` operates as an isolated worker with **one single inbound `Inbox`** (Actor Mailbox with atomic Event batching), one personal filesystem `Desk`, and one stateless `Runner`, driven by a pure Event-first **`Timer` (`follow_up` + `schedule`) -> `Event Bus` (`Event` + `Subscription`) -> `Inbox`** pipeline governed by a central `Company` control plane and connected to the outside world strictly through secret-less `Connector` adapters and pure declarative `Domain` plugins.

This specification defines a clean-sheet architecture across **three isolated zones** (`Agent`, `Company`, `External`) backed by **16 normalized `STRICT` SQLite tables**:

1. **Workplace-Grounded Naming + Standard Technical Mechanisms:** Company, governance, and collaboration concepts use Sourdough's workplace vocabulary (`Company`, `Board`, `Principal`, `Employee`/`Agent`, `Role`, `Grant`, `Pause`, `Timer`, `Inbox`, `Channel`, `Message`, `Approval`, `Artifact`, `Journal`), while runtime mechanisms use clear technical terms (`Event`, `Event Bus`, `Subscription`, `Desk`, `Runner`, `Skill`, `Gateway`, `Vault`, `Connector`, `Domain`).
2. **Pure Event-First Execution (Zero Special Paths):** Every wake signal—one-shot `follow_up` reminders, recurring `schedule` timers, Board directives, colleague DMs/`@mentions`, governance approval notifications, newly installed domains, and external domain facts—flows through the exact same immutable `event` log and `EventBus` into each employee's single `inbox` (with `FOREIGN KEY (company_id, event_id)` and `UNIQUE (company_id, agent_id, event_id)`). There is zero bespoke `onboarding` envelope path, zero hybrid timer+event table, and zero per-subscription offset fan-out multiplication.
3. **Single Communication Path & Governance-Only Approvals:** All agent-to-agent and Board communication flows exclusively through `Message` (`channel.post` -> `message` -> `Event(topic='message:posted')`). Direct channels (`dm:*`) automatically address peer members; shared channels stay quiet by default unless `@<principal_id>` mentions (or `mentions[]`) address specific teammates. The `approval` table exists strictly for atomic JIT `permission` Grant issuance and `board_approval` governance decisions, preserving optional `deferred_action`/`deferred_args` and echoing `request_payload` inside `Event(topic='approval:decided')`.
4. **Strict Three-Zone Isolation:** `Agent` has zero direct SQLite database access, zero Vault/secret access, and zero direct external network egress from agent tools (`Runner` accesses remote LLM providers strictly via a Company-hosted LLM Inference Proxy in Zone 2, or runs local CLI adapters inside isolated `0o700` host CLI homes with all tools restricted to `GatewayClient`). `Company` owns authoritative state, policy, `Vault`, `TimerScheduler`, `Event Bus`, `Inbox`, interactions, and ledger without embedding domain-specific rules. `External` (`Connector` and `Domain`) has zero RBAC/permission logic, zero LLM execution loops, and zero schedulers or timers.
5. **Single Policy Choke Point:** Every internal and external mutation or read across the Company boundary flows through `gateway.call(actor, action, args)`. Authority is never inferred from titles, messages, UI controls, or tool presence.
6. **Zero Legacy Compatibility:** Prior to Sourdough's first complete `v1` release, this specification defines the canonical clean-sheet `v1` architecture with **zero legacy compatibility shims, dual-write columns, fallback aliases, or migration scaffolding**.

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
      • 1 single Inbox          • Identity & Policy         • Connector (secret-less
        (Actor Mailbox +          (Principal + last_seq,      pure protocol adapter)
         Event Batching)           Role, Grant, Pause)      • Domain (pure declarative
      • 1 isolated Desk         • Gateway + Host Vault        schemas, actions, skills,
        (AGENTS.md, skills/,    • TimerScheduler              event_topics, projections)
         drafts, scratch)         (follow_up + schedule)
      • 1 stateless Runner      • Event Bus (Event log +
        (0% DB / Vault / Net)     stateless Subscription)
                                • Inbox Dispatcher
                                • Interactions
                                  (Channel, Message,
                                   Approval, Artifact)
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
| `company/` **(Zone 2)** | `foundation/`, `errors` | `agent/`, `external/`, `resident`, `cli`, hardcoded domain literals | `company.sqlite` (16 `STRICT` Core tables), `CompanyVault`, Company LLM Inference Proxy, `Gateway`, RBAC/Pause, `TimerScheduler`, `Event Bus`, `Inbox`, `Interactions`, `Journal`, Control Plane |
| `external/` **(Zone 3)** | `foundation/`, `errors` | `agent/`, `company/`, `resident`, `cli`, `CompanyVault`, `company.sqlite` Core writes, RBAC/Grant checks, LLM loops, timers/schedulers | Pure protocol `Connector` adapters (using ephemeral `MaskedSecret` passed per call by `Gateway`), pure declarative `Domain` plugins & domain-owned SQLite tables (via Composition-Root-bound `DomainContext`) |
| `resident`, `cli` **(Tier 2)** | `foundation/`, `agent/`, `company/`, `external/` | Business policy logic, RBAC evaluation, domain rules | Startup wiring, `GatewayClient` transport (`0o600` UDS or in-process), Company LLM Inference Proxy wiring, `DomainContext` SQLite binding, `Domain` & `Connector` registration |

**Concurrency & Batching Boundary:** Each active `Agent` has strictly **one** single `Inbox` and executes at most **one** `'running'` shift at a time (enforced in `inbox` by `idx_inbox_one_running` on `state = 'running'`). When multiple due events are queued for that agent simultaneously, `claim_next_inbox_item(..., max_batch_size=10)` atomically marks the highest-priority item `'running'` and up to `max_batch_size - 1` sibling due items `'batched'` under the same `(run_id, fencing_token, lease_expires_at_ns)`, delivering all of them together in `InboxItem.bundled_events` so the agent processes rapid bursts in one coherent shift. Completion, lease expiration reclamation, and Pause interruption atomically transition both `'running'` and `'batched'` rows belonging to that `run_id` together.

---

### 2.2 Core Architecture & Primitives

| # | Primitive | Zone | Core Concepts & SQLite Tables | Owned Responsibilities |
|---|---|---|---|---|
| 1 | **Identity & Policy** | Company | `principal`, `role`, `grant`, `pause` | `Principal` (`company`, `board`, `agent`, `service`; `runtime_binding_json`, `last_event_seq` consumer offset); reusable `Role` definitions; RBAC `Grant`s (`role_id` or direct `action_pattern` + `resource_pattern` + optional JIT `expires_at_ns` / live `revoked_at_ns`); unconditional whole-company `Pause` (`company:all`) and action-scope holds. |
| 2 | **Gateway + Vault** | Company | `gateway_call` (+ Host `CompanyVault` outside SQLite) | Sole choke point `gateway.call(actor, action, args)`: authentication & run-fencing, fail-closed `Pause`, default-deny RBAC `Grant` check (zero cross-grant splicing), `Desk`/write-sink confidentiality containment, subscription Grant checks, `CompanyVault` ephemeral `MaskedSecret` injection, Boundary A/B/C external outbox, and redacted audit logging. |
| 3 | **Agent & Inbox** | Agent / Company | `inbox` (Company-persisted) + Filesystem `Desk` + Stateless `Runner` | Strictly 1 single `Inbox` per agent (`InboxItem` + `bundled_events` batching + fenced active-run lease + `UNIQUE(company_id, agent_id, event_id)`), 1 isolated `Desk` (`AGENTS.md`, `skills/`, `.desk/drafts/`, `.desk/scratch/`), and 1 stateless `Runner` (`Runner.run_item(...) -> RunOutcome`, cost settled into `Journal` in `try/finally`). |
| 4 | **Timer & Event Bus** | Company | `timer`, `event`, `subscription` | **`Timer` (`timer`):** unified pure time producer supporting one-shot `follow_up` timers (`interval_ns IS NULL`, fires once -> `status='done'`) and recurring `schedule` timers (`interval_ns > 0`, automatic Pause catch-up coalesce) emitting `Event(topic='timer:due')`. **`Event Bus` (`event`, `subscription`):** append-only monotonic `seq` log + 1 consumer offset per agent (`principal.last_event_seq`) + built-in `target_ids` Inbox rule + stateless broadcast `Subscription` filters (zero wildcard `*`). |
| 5 | **Interaction** | Company | `channel`, `message`, `approval`, `artifact` | Single `Message` path (`channel.post`, DM auto-addressing & `@mention` parsing into `Event.target_ids`); governance-only `Approval` (`permission` JIT Grant + `board_approval` with deferred-action `request_payload` echo on `approval:decided`); durable shared `Artifact` (`company-charter`, Copy-on-Publish, `artifact.transfer` with `owner_epoch` CAS). |
| 6 | **Ledger** | Company | `journal` | Double-entry accounting `Journal` (`tx_id`-balanced `amount_minor` postings where `SUM(amount_minor) = 0` per `tx_id`) for provider turn costs, connector fees, capital, and settlements. |
| 7 | **External Plugin** | External | `connector`, `domain_plugin` | Secret-less pure protocol `Connector` (`describe_operations`, `execute`, `reconcile`) and pure declarative `Domain` (`schema_pack()`, `actions()`, `skills()`, `event_topics()`, `projections()`—0% permissions/RBAC, 0% LLM loop, 0% scheduler/timers). |

#### Key Execution Rules

1. **Timer (`TimerScheduler` — `company/timers.py`):**
   - Pure time producer completely decoupled from `Inbox` and `Subscription`; `TimerScheduler.tick()` NEVER touches `inbox` directly and publishes strictly to `EventBus` (`Event(topic='timer:due')`).
   - Supports two categories in one `timer` table:
     - **`follow_up` (one-shot):** Created mid-run via `timer.create(timer_kind='follow_up', delay_seconds=... | due_at_ns=..., note=..., payload=...)`. When `now_ns >= due_at_ns`, emits `Event(topic='timer:due', payload={'timer_id', 'timer_kind': 'follow_up', 'label', 'payload', 'note', ...})` and transitions atomically to `status = 'done'`.
     - **`schedule` (recurring):** Created or updated via `timer.create(timer_kind='schedule', label=..., interval_seconds=... | interval_ns=...)`. When `now_ns >= due_at_ns` and `!is_paused(company_id, 'company:all')`, emits `Event(topic='timer:due', source_event_id='timer:<tid>:<scheduled_ns>')` and advances `due_at_ns` past `now_ns` by skipping all missed intervals (`steps_missed = (now_ns - scheduled_ns) // interval_ns`), guaranteeing automatic single catch-up coalescing after any Pause or downtime.
   - Personal timers (`owner_id = agent_id`) set `target_ids = [owner_id]`; company timers (`owner_id = company_id`) set `target_ids = []` so interested agents subscribe explicitly.
   - `timer.cancel` verifies actual DB `owner_id` in Gateway Stage 3 so `timer.manage.self` can cancel only the caller's own timers while managers holding `timer.cancel` can cancel team timers.
2. **Event Bus (`company/events.py`):**
   - Immutable append-only `event` log with global monotonic `seq`, `topic`, `producer_domain`, `actor_id`, `resource_ref`, `target_ids_json`, `source_event_id` dedupe, `correlation_id`, `causation_id`, `loop_depth`, and `payload_json`.
   - Each active agent holds exactly **one** consumer offset (`principal.last_event_seq`, anchored to `latest_event_seq` on hire so new employees never replay historical events).
   - `EventBus.route()` scans `event WHERE seq > principal.last_event_seq` per active agent, skips self-authored events (`actor_id == agent_id`) and cascades (`loop_depth >= 6`), and delivers matched events into the agent's single `Inbox` when EITHER:
     - **Built-in Inbox Rule (always on):** `agent_id in target_ids` (DMs, channel `@mentions`, personal `Timer`s, `Approval` notifications), OR
     - **Stateless Broadcast `Subscription` Filter:** An enabled `subscription` row for that agent matches `topic_pattern` (exact or trailing `*` prefix; bare `*` forbidden) and optional `resource_filter`. Subscriptions are authorized strictly within the agent's existing `Grant`s (`domain.projection.read` for domain topics, `channel.read` for channels).
   - **Priority Tiers:** `0` = Board-authored event, `1` = directly addressed (`agent_id in target_ids`), `2` = broadcast subscription match.
3. **Actor Single `Inbox` with Event Batching (`company/inbox.py`):**
   - One single `inbox` table per agent with `FOREIGN KEY (company_id, event_id) REFERENCES event(company_id, event_id)` and `UNIQUE (company_id, agent_id, event_id)`, guaranteeing an Event that matches multiple filters or both direct addressing and a subscription enters the agent's `Inbox` **at most once**.
   - `UNIQUE (company_id, agent_id) WHERE state = 'running'` enforces strict single-shift-per-agent actor isolation.
   - `claim_next_inbox_item(..., max_batch_size=10)` atomically promotes the highest-priority due item to `state = 'running'` and up to `max_batch_size - 1` sibling due items for the same agent to `state = 'batched'` under the identical `(run_id, fencing_token, lease_expires_at_ns)`, populating `InboxItem.bundled_events` so `Runner` presents all co-claimed events in one shift.
   - `complete_inbox_item`, `reclaim_expired_runs`, and `interrupt_running_items` transition both `'running'` and `'batched'` rows belonging to `run_id` atomically together.
   - Yielding `RunOutcome(status='waiting')` releases the active running lock (`run_id`, `fencing_token`, `lease_expires_at_ns` cleared) until `approval:decided` wakes waiting items back to `'queued'`.
4. **Single `Message` Path & Governance-Only `Approval` (`company/interactions.py`):**
   - Every workplace message posts through `channel.post`, producing `Event(topic='message:posted', resource_ref='channel:<channel_id>', target_ids=...)`.
   - DM channels (`kind='direct'`) automatically populate peer member IDs into `target_ids`. Shared channels parse `@<principal_id>` mentions (plus optional explicit `mentions[]`) into `target_ids`; unmentioned shared-channel messages have `target_ids = []` (quiet unless explicitly subscribed).
   - `artifact.transfer` updates `custodian_id` via optimistic `owner_epoch` CAS without ever transferring Grants.
   - `approval` (`approval_kind IN ('permission', 'board_approval')`) handles strictly atomic JIT `Grant` issuance and Board approvals (`approval:opened` / `approval:decided`, decisions `'approve' | 'decline' | 'withdraw' | 'cancel'`). `approval.create` preserves optional `deferred_action` and `deferred_args` inside `payload`, and `decide_approval` echoes `request_payload` in `Event(topic='approval:decided')` so the waking run resumes with full intent.
5. **Domain-Agnostic Autonomous Founding & Hiring (`company/workplace.py`):**
   - `found_company()` stores `Company Charter` (`artifact_id='company-charter'`, projected into every active employee's `AGENTS.md`), creates `#board`, `#general`, and `dm:agent-founder`, seeds Founder's recurring `timer(timer_kind='schedule', label='operating', due_at_ns=ts, interval_ns=900s)` so Founder wakes immediately on the first tick without manual Board prompts, and adds 2 broadcast subscriptions (`channel:board` and `domain:installed`).
   - `hire_employee()` anchors `last_event_seq = latest_event_seq`, creates `dm:<principal_id>`, assigns attenuated role Grants, projects `AGENTS.md` + Core/Domain skills post-commit, and optionally seeds a recurring `schedule` `Timer` (`label='operating'`) when `timer_interval_seconds` is provided. Default production model binding is `gpt-6.2-sol`.
6. **Whole-Company `Pause` & UI Transparency:**
   - Any active `company:all` `Pause` halts `TimerScheduler.tick()`, `EventBus.route()`, `CompanyDispatcher.step()`, interrupts all active `'running'` and `'batched'` `inbox` shifts (`board_pause` / `safety_hold` -> `'queued'`, `emergency_shutdown` -> `'cancelled'`), and causes `Gateway` Stage 2 to return `FORBID (code='paused')` for ALL `AgentPrincipal` calls.
   - Control Plane UI displays read-only `Inbox`, `Timer`s (`follow_up` and `schedule`), `Subscription`s, `Approval`s, and `Domain.projections()`, with **zero per-agent manual Wake, Pause, or Resume buttons**.

---

### 2.3 Complete Core Data Model (16 `STRICT` Tables)

| # | Table Name | Single-Owner Module | Role in Clean-Sheet OS |
|---|---|---|---|
| 1 | `principal` | `company/access.py` | Unified actor registry (`company`, `board`, `agent`, `service`), `runtime_binding_json`, `desk_path`, `next_fencing_token`, `last_event_seq` |
| 2 | `role` | `company/access.py` | Reusable named RBAC role templates (`action_patterns_json`) |
| 3 | `grant` | `company/access.py` | Active RBAC assignments (`role_id` or direct `action_pattern` + `resource_pattern`), `approval_id`, optional JIT `expires_at_ns`, live `revoked_at_ns` |
| 4 | `pause` | `company/access.py` | Whole-company (`company:all`) and action-scope holds keyed by `(pause_id, revision)` |
| 5 | `gateway_call` | `company/gateway.py` | Call idempotency, Boundary A/B/C external outbox state machine, redacted audit log |
| 6 | `inbox` | `company/inbox.py` | Single Actor Mailbox per agent (`FK(company_id, event_id)`, `UNIQUE(company_id, agent_id, event_id)`, `UNIQUE(company_id, agent_id) WHERE state='running'`, co-claimed `'batched'` siblings) |
| 7 | `event` | `company/events.py` | Append-only Event Bus log (`seq`, `topic`, `actor_id`, `resource_ref`, `target_ids_json`, `source_event_id` dedupe, `loop_depth`) |
| 8 | `timer` | `company/timers.py` | Unified one-shot `follow_up` and recurring `schedule` timers (`owner_id`, `timer_kind`, `label`, `status`, `due_at_ns`, `interval_ns`, `payload_json`, `fire_count`) emitting `Event(topic='timer:due')` |
| 9 | `subscription` | `company/events.py` | Stateless broadcast Event Bus filters (`agent_id`, `label`, `enabled`, `topic_pattern`, `resource_filter`) |
| 10 | `channel` | `company/interactions.py` | Board, project, and direct (`dm:*`) channels |
| 11 | `message` | `company/interactions.py` | Single unified immutable message stream |
| 12 | `approval` | `company/interactions.py` | Governance-only approvals (`permission`, `board_approval`) with optional deferred action context |
| 13 | `artifact` | `company/interactions.py` | Durable shared Copy-on-Publish assets (`company-charter`, reports, docs) with `custodian_id` and `owner_epoch` CAS |
| 14 | `journal` | `company/ledger.py` | Double-entry accounting ledger (`SUM(amount_minor) = 0` per `tx_id`) |
| 15 | `connector` | `company/gateway.py` | Secret-less external connector registry (`vault_key_ref`, `environment`, `endpoint_allowlist_json`) |
| 16 | `domain_plugin` | `company/gateway.py` | Registered pure declarative `Domain` manifests (`domain_name`, `version`, `manifest_json`) |

*(Domain-specific operational tables such as `trading_*` are owned by their respective `Domain` plugin via `Domain.schema_pack()` and excluded from the 16 Core OS tables.)*

#### Entity-Relationship & Pipeline Overview

```text
                       ┌───────────────────┐
                       │     principal     │ (last_event_seq = 1 offset/agent)
                       └─────────┬─────────┘
      ┌──────────────────────────┼──────────────────────────┐
      ▼                          ▼                          ▼
┌───────────┐             ┌─────────────┐            ┌──────────────┐
│   timer   │─(follow_up/►│    event    │◄───(emit)──│   message    │ (DM / @mention)
│ (1-shot / │  schedule)  │ (Event Bus) │◄───(emit)──│   approval   │ (permission/board)
│ recurring)│             └──────┬──────┘◄───(emit)──│    domain    │ (order_filled, etc)
└───────────┘                    │
              ┌──────────────────┴──────────────────┐
              │ built-in target_ids + stateless     │
              │ subscription filters (1 offset)     │
              ▼                                     ▼
        ┌───────────┐                         ┌───────────┐
        │   inbox   │ (Agent A, batched shift)│   inbox   │ (Agent B, batched shift)
        └─────┬─────┘                         └─────┬─────┘
              └──────────────────┬──────────────────┘
                                 ▼
                         ┌──────────────┐       ┌─────────┐
                         │ gateway_call │──────►│ journal │
                         └──────────────┘       └─────────┘
```

#### Core SQLite DDL (`src/sourdough/foundation/storage/core.sql`)

All 16 Core tables reside in `company.sqlite` with `STRICT`, `PRAGMA foreign_keys = ON`, `PRAGMA trusted_schema = OFF`, `PRAGMA journal_mode = WAL`, `PRAGMA synchronous = FULL` (plus `fullfsync = ON` and `checkpoint_fullfsync = ON` on macOS), exclusive non-blocking `flock` writer leases, and `BEGIN IMMEDIATE` write transactions. Key execution tables:

```sql
CREATE TABLE timer (
    timer_id        TEXT PRIMARY KEY,
    company_id      TEXT NOT NULL REFERENCES principal(principal_id),
    owner_id        TEXT NOT NULL REFERENCES principal(principal_id),
    timer_kind      TEXT NOT NULL CHECK (timer_kind IN ('follow_up', 'schedule')),
    label           TEXT NOT NULL,
    status          TEXT NOT NULL CHECK (status IN ('active', 'done', 'cancelled')) DEFAULT 'active',
    due_at_ns       INTEGER NOT NULL,
    interval_ns     INTEGER CHECK (interval_ns IS NULL OR interval_ns > 0),
    payload_json    TEXT NOT NULL DEFAULT '{}',
    fire_count      INTEGER NOT NULL DEFAULT 0,
    created_by      TEXT NOT NULL REFERENCES principal(principal_id),
    created_at_ns   INTEGER NOT NULL,
    updated_at_ns   INTEGER NOT NULL,
    CHECK (
        (timer_kind = 'follow_up' AND interval_ns IS NULL)
        OR (timer_kind = 'schedule' AND interval_ns IS NOT NULL AND interval_ns > 0)
    )
) STRICT;

CREATE TABLE event (
    seq             INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id        TEXT NOT NULL,
    company_id      TEXT NOT NULL REFERENCES principal(principal_id),
    topic           TEXT NOT NULL,
    producer_domain TEXT NOT NULL,
    actor_id        TEXT REFERENCES principal(principal_id),
    resource_ref    TEXT NOT NULL DEFAULT '',
    target_ids_json TEXT NOT NULL DEFAULT '[]',
    source_event_id TEXT,
    correlation_id  TEXT NOT NULL,
    causation_id    TEXT,
    loop_depth      INTEGER NOT NULL DEFAULT 0,
    payload_json    TEXT NOT NULL DEFAULT '{}',
    occurred_at_ns  INTEGER NOT NULL,
    UNIQUE (company_id, event_id)
) STRICT;

CREATE TABLE subscription (
    subscription_id TEXT PRIMARY KEY,
    company_id      TEXT NOT NULL REFERENCES principal(principal_id),
    agent_id        TEXT NOT NULL REFERENCES principal(principal_id),
    label           TEXT NOT NULL,
    enabled         INTEGER NOT NULL CHECK (enabled IN (0, 1)) DEFAULT 1,
    topic_pattern   TEXT NOT NULL CHECK (topic_pattern != '*'),
    resource_filter TEXT,
    created_by      TEXT NOT NULL REFERENCES principal(principal_id),
    created_at_ns   INTEGER NOT NULL,
    updated_at_ns   INTEGER NOT NULL,
    UNIQUE (company_id, agent_id, label)
) STRICT;

CREATE TABLE inbox (
    item_id              TEXT PRIMARY KEY,
    company_id           TEXT NOT NULL REFERENCES principal(principal_id),
    agent_id             TEXT NOT NULL REFERENCES principal(principal_id),
    event_id             TEXT NOT NULL,
    topic                TEXT NOT NULL,
    priority_tier        INTEGER NOT NULL CHECK (priority_tier BETWEEN 0 AND 4),
    state                TEXT NOT NULL CHECK (state IN ('queued', 'running', 'batched', 'waiting', 'done', 'failed', 'cancelled', 'dead_letter')) DEFAULT 'queued',
    resource_ref         TEXT NOT NULL DEFAULT '',
    payload_json         TEXT NOT NULL DEFAULT '{}',
    correlation_id       TEXT NOT NULL,
    causation_id         TEXT,
    loop_depth           INTEGER NOT NULL DEFAULT 0,
    attempt_count        INTEGER NOT NULL DEFAULT 0,
    next_attempt_at_ns   INTEGER NOT NULL,
    run_id               TEXT,
    fencing_token        INTEGER,
    lease_expires_at_ns  INTEGER,
    private_desk_tainted INTEGER NOT NULL DEFAULT 0 CHECK (private_desk_tainted IN (0, 1)),
    last_error           TEXT,
    created_at_ns        INTEGER NOT NULL,
    updated_at_ns        INTEGER NOT NULL,
    FOREIGN KEY (company_id, event_id) REFERENCES event(company_id, event_id),
    UNIQUE (company_id, agent_id, event_id)
) STRICT;
```

---

### 2.4 Typed Cross-Zone Contracts (`foundation/contracts.py`)

All cross-zone boundaries use immutable `@dataclass(frozen=True)` DTOs and `typing.Protocol` interfaces:

- **`Gateway`:** `call(actor, action, args, *, call_id, idempotency_key=None) -> GatewayResponse`, `list_capabilities(actor) -> CapabilityCatalog`, `is_paused(company_id, scope_ref='company:all') -> bool`.
- **`Connector`:** `describe_operations()`, `execute(ctx, operation, payload, secret: MaskedSecret | None, idempotency_key) -> ConnectorResult`, `reconcile(ctx, idempotency_key, secret) -> ConnectorResult`.
- **`Domain`:** `schema_pack()`, `actions() -> Sequence[DomainActionSpec]`, `skills()`, `event_topics()`, `projections()`. Local actions implement `handler(ctx, actor, args) -> DomainSettlement`; two-phase external actions implement `prepare(...) -> PreparedExternalCall` + `settle(ctx, result) -> DomainSettlement`.
- **`InboxItem` & `Runner`:** `InboxItem(item_id, company_id, agent_id, event_id, topic, priority_tier, resource_ref, payload, correlation_id, causation_id, loop_depth, run_id, fencing_token, bundled_events=())`; `Runner.run_item(item, gateway, desk, binding) -> RunOutcome`.

---

## 3. End-to-End Core Workflow Traces

### Trace 1: Autonomous Founding & Hiring (Pure Timer -> Event -> Inbox)

1. `found_company()` inserts `principal` rows (company, Board, Founder with `last_event_seq=0`), publishes `artifact(artifact_id='company-charter')`, ensures `#board`, `#general`, and `dm:agent-founder`, seeds Founder's `timer(timer_kind='schedule', label='operating', due_at_ns=ts, interval_ns=900s)`, and adds Founder's broadcast `subscription`s (`channel:board`, `domain:installed`). Post-commit `Desk` projection writes `AGENTS.md` (containing `Company Charter`) and `skills/<name>/SKILL.md`.
2. On the first resident tick (`ResidentCompanyService.tick_once()`):
   - `TimerScheduler.tick()` emits `Event(topic='timer:due', target_ids=['agent-founder'])`.
   - `EventBus.route()` delivers that Event into Founder's `inbox` (`priority_tier=1`) and advances Founder's `last_event_seq`.
   - `CompanyDispatcher.step()` claims the `inbox` item (`state='running'`, plus any co-due `'batched'` siblings, increments `next_fencing_token`), calls `Runner.run_item(...)`, and settles `provider_cost` into `journal` in `try/finally`.
3. Founder hires a colleague (`principal.hire` -> `last_event_seq = latest_event_seq`, creates `dm:<pid>`, projects Desk) and posts a kickoff `Message` in `dm:<pid>` (`channel.post` -> `Event(topic='message:posted', target_ids=[pid])`), waking the new hire directly in their `Inbox`.

### Trace 2: Board Directive (`channel.post` on `#board`) & Event Batching

1. Board posts to `#board` via Control Plane -> `gateway.call(Board, 'channel.post', {channel_id: 'board', body})`.
2. `interactions.post_message()` writes `message` and emits `Event(topic='message:posted', actor_id=board_id, resource_ref='channel:board')`.
3. `EventBus.route()` matches Founder's `board_channel` broadcast `subscription` and enqueues into Founder's `inbox` at `priority_tier=0` (Board actor priority). If multiple messages or events are already due for Founder, `claim_next_inbox_item()` bundles them into one shift (`InboxItem.bundled_events`) so Founder replies coherently in a single turn.

### Trace 3: Collaboration (`Message` + `artifact.transfer`) & Deferred-Context Governance `Approval`

1. **Colleague Collaboration:** Agents collaborate solely via `channel.post` (DMs auto-address peers; shared channels use `@<principal_id>` mentions) and `artifact.publish` / `artifact.transfer` (optimistic `owner_epoch` CAS, never transferring Grants).
2. **Permission Escalation (`approval_kind='permission'`):** An unauthorized call returns `policy_denied (requestable=True)`. The agent calls `approval.create(approval_kind='permission', action_pattern=..., ttl_seconds=..., deferred_action=..., deferred_args=...)` -> `Event(topic='approval:opened', target_ids=[manager_id])`. The manager approves via `approval.decide(..., decision='approve')`, atomically issuing the time-bounded `Grant` and emitting `Event(topic='approval:decided', target_ids=[requester_id], payload={..., 'request_payload': apr['payload']})` so the waking agent immediately executes its deferred action without losing intent.
3. **Board Approval (`approval_kind='board_approval'`):** Strictly requires a `BoardPrincipal` decider with exact `expected_revision` CAS (zero timeout auto-approval; free-text `#board` messages never approve).

### Trace 4: One-Shot `follow_up` & Recurring `schedule` Timers with Pause Coalescing

1. Mid-run, an agent sets a one-shot reminder via `timer.create(timer_kind='follow_up', delay_seconds=300, note='Verify settlement status')`. When due, `TimerScheduler.tick()` emits `Event(topic='timer:due')` carrying `note` and transitions that row to `status='done'` so it fires strictly once.
2. For recurring cadences, an agent calls `timer.create(timer_kind='schedule', label=..., interval_ns=...)`. `TimerScheduler.tick()` emits `Event(topic='timer:due')` whenever `now_ns >= due_at_ns`. If 10 intervals elapsed during a Pause or outage, `TimerScheduler.tick()` emits at most **1** catch-up Event and jumps `due_at_ns` cleanly past `now_ns`.

### Trace 5: External Domain Subscription & Outbox Reconciliation

1. An agent subscribes to `trading:order_filled` via `subscription.upsert` (verified against existing `domain.projection.read` Grant; bare `*` forbidden).
2. Orders execute via Boundary A (`DomainActionSpec.prepare` -> `gateway_call(effect_state='prepared')`) -> Boundary B (`dispatch_started`, ephemeral `MaskedSecret` from `CompanyVault`, `Connector.execute`) -> Boundary C (`DomainActionSpec.settle` -> Trading tables + balanced `journal` + `Event(topic='trading:order_filled')`).
3. Ambiguous transport failures enter `outcome_unknown` and are reconciled deterministically on tick via `Connector.reconcile` -> `DomainActionSpec.settle`. `EventBus.route()` independently fans out `trading:order_filled` to all subscribed agents (respecting anti-self-wake and `UNIQUE(company_id, agent_id, event_id)`).

### Trace 6: Whole-Company `Pause`

1. Board calls `pause.activate(scope_ref='company:all', cause_category='board_pause' | 'emergency_shutdown' | 'safety_hold')`.
2. All active `'running'` and co-claimed `'batched'` `inbox` shifts are immediately interrupted (`board_pause` / `safety_hold` -> `'queued'`; `emergency_shutdown` -> `'cancelled'`), `TimerScheduler.tick()`, `EventBus.route()`, and `CompanyDispatcher.step()` halt unconditionally, and `Gateway` Stage 2 returns `FORBID (code='paused')` for ALL `AgentPrincipal` calls.
3. Stacked causes (`P1`, `P2`) require per-cause `(pause_id, expected_revision)` release before resuming. Once resumed, missed `schedule` `Timer` intervals coalesce into at most 1 catch-up `timer:due` Event.

---

## 4. Allowed and Prohibited Behavior

### Allowed Behavior
- **Gateway Mediation:** All Agent actions—internal Company mutations, `.desk/drafts/` access (`desk.draft.read`/`write`), `Artifact` publication/transfer, `Approval` creation/decision, `Timer` (`follow_up` / `schedule`) and `Subscription` management, `domain.projection.read`, and `Connector`/`Domain` execution—flow strictly through `GatewayClient -> gateway.call(...)`.
- **Read-Only UI Visibility:** Control Plane UI displays read-only `Inbox`, `Timer`s, `Subscription`s, `Approval`s, `Message`s, whole-company `Pause` status, and `Domain.projections()`.

### Prohibited Behavior
- **Zone Boundary Violations:** Passing `store_path`, `WriterLease`, raw SQLite connections, `CompanyVault` handles, raw vendor API keys, or direct external network egress to `Runner` or Agent tools is prohibited. Embedding RBAC checks, LLM loops, or schedulers inside `Domain` or `Connector` is prohibited.
- **UI Control Violations:** Exposing per-agent manual `Wake`, `Pause`, `Resume`, or schedule-editor buttons in the Board Client UI is prohibited.
- **Subscription & Policy Violations:** Bare `*` broadcast subscriptions, cross-grant splicing, cross-agent `timer.cancel` without delegated permission, offline cached permission tokens, auto-approving `board_approval` on timeout, or exempting Agent reads/duties during `company:all` `Pause` are prohibited.

---

## 5. Requirement-Linked Acceptance Evidence

| Requirement | Acceptance Criterion | Deterministic Verification Evidence |
|---|---|---|
| **R1 — 16 Normalized `STRICT` Core Tables & Single-Owner Writes** | Exactly 16 `STRICT` tables in `core.sql` (`timer` replacing `routine`, `'batched'` state in `inbox`), zero hybrid timer+event tables, clean single-owner SQL write audit. | `tests/unit/test_storage_schema_and_ownership.py`: `len(CORE_TABLES) == 16`, `verify_all_tables_strict`, `PRAGMA foreign_key_check == []`, `audit_table_write_ownership() == []`. |
| **R2 — Strict Three-Zone AST Isolation** | Zero cross-zone imports, zero DB/Vault in `agent/`, zero hardcoded domain terms in `company/`, zero RBAC/Vault/Runner in `external/`. | `tests/unit/test_architecture_layers.py`. |
| **R3 — Timer (`follow_up` + `schedule`) + Event Bus Fan-out + Batched Actor `Inbox`** | One-shot `follow_up` transitions to `'done'`, recurring `schedule` coalesces missed intervals after Pause, Stage 3 DB `owner_id` enforcement on `timer.cancel`, 1 consumer offset (`principal.last_event_seq`), independent Fan-out, `UNIQUE(company_id, agent_id, event_id)` deduplication, atomic `'running'`+`'batched'` claim/complete/reclaim/interrupt, anti-self-wake & loop breaker. | `tests/unit/test_timers_events_inbox_and_pause.py`. |
| **R4 — Single `Message` Path, `Artifact` CAS Transfer, Deferred-Context `Approval`, Double-Entry `Journal`** | DMs & `@mentions` route directly to `Inbox`, unmentioned channel messages stay quiet, `artifact.transfer` CAS never transfers Grants, `approval:decided` echoes `request_payload` (`deferred_action`/`deferred_args`), balanced `journal`. | `tests/unit/test_interactions_workplace_and_ledger.py`. |
| **R5 — Gateway RBAC, Taint Guard, Vault, Outbox, Control Plane & MCP Bridge** | Single-Grant RBAC without splicing, subscription Grant checks, private-desk taint blocks external write sinks while skill reads do not, outbox reconcile, UDS Control Plane + WebBridge + MCP bridge. | `tests/unit/test_gateway_and_access.py`, `tests/unit/test_trading_domain_and_control_plane.py`. |
| **R6 — Connected End-to-End Flow & Board Client UI Parity** | Full autonomous `schedule` & `follow_up` `Timer`s -> DM kickoff -> Subscription -> Deferred-Context Permission Approval -> Artifact Transfer -> Order Fill -> Outbox Reconcile -> Stacked Pause + Coalesce Recovery, plus clean Client build/tests. | `tests/flows/flow-unified-always-on-onboarding/test_flow.py` (3x consecutive), `npm --prefix apps/client run typecheck && check:yogurt && test && build`. |
