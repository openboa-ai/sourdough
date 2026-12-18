# Sovereign Node, SQLite WAL Schema & Workspaces

One `sourdough-server` instance binds to **one physically self-contained company directory (`<company_dir>`)** on local disk or a dedicated persistent volume. Moving, backing up, or deleting a company is a single-directory operation with zero shared multi-tenant state.

---

## 1. Sovereign Node Directory Layout

```text
<company_dir>/
├── node.lock                 # Exclusive flock preventing split-brain dual writers
├── host.token                # 0600 CSPRNG bearer token for 127.0.0.1 Control Plane (/api/v1)
├── state.db                  # Embedded SQLite 3.45+ WAL operational ledger (13 STRICT tables)
├── state.db-wal / -shm       # SQLite WAL journal files
├── charter/                  # Founder-only Charter & Taste Anchors (never worker-writable)
│   ├── COMPANY.md            # Sovereign company Charter
│   └── founder-decisions.md  # Auto-mirrored founder resolution notes
├── company/                  # Agent-writable shared Company workspace (memory/, skills/)
├── vault.enc                 # AES-256-GCM encrypted server-side SecretStore
├── vault.key                 # 0600 per-company 256-bit master key (or KMS envelope key)
├── logs/                     # Append-only scrubbed JSONL logs (<run_id>.jsonl)
├── sandboxes/                # Work-scoped persistent sandboxes (repo/ + harness-home/ + responses/)
└── clones/                   # Ephemeral per-run work clones (reaped on exit/recovery)
```

---

## 2. SQLite 3.45+ WAL Durability Contract (`platform/db.py`)

- **Strict Connection Pragmas & Fail-Closed Schema Version:** Every connection enables `PRAGMA foreign_keys = ON`, `PRAGMA recursive_triggers = ON`, `PRAGMA journal_mode = WAL`, `PRAGMA synchronous = FULL`, and `PRAGMA busy_timeout = 5000`. Databases initialize from declarative `schema.sql` (`PRAGMA user_version = 5`, zero ORM runtime dependency, zero legacy migration shims) and fail closed with `schema_version_mismatch` on mismatched or retired legacy versions.
- **Single-Writer Serialization:** Every mutating transaction opens with `BEGIN IMMEDIATE` under the company's exclusive `node.lock`, paired with a concurrent read-only WAL connection for low-latency snapshots. All external network, Git, `SecretStore`, `WorkerPort`, and `SandboxProvider` I/O executes strictly **outside** open SQLite transactions.
- **Canonical Timestamps, Exact Numerics & Optional Derived Search:** All timestamps use fixed-width 27-character UTC ISO-8601 strings (`YYYY-MM-DDTHH:MM:SS.ffffffZ`) enforced via `GLOB` `CHECK` constraints so lexicographic ordering equals chronological ordering. All money and budget columns use `INTEGER` micro-units (`*_micros >= 0`). Optional lexical memory search uses a strictly disposable SQLite `FTS5` derived index—never treated as primary truth.
- **Immutability Triggers:** `audit_log` enforces append-only permanence via SQLite `BEFORE UPDATE` and `BEFORE DELETE` triggers calling `RAISE(ABORT, 'audit_log is append-only')`.

---

## 3. Canonical Relational Schema (13 Tables)

### 3.1 Organization, Work & Workspaces (`6` Tables)

| Table | Primary Key & Core Columns | Invariants & Purpose |
|---|---|---|
| **`company`** | `company_id TEXT PRIMARY KEY`, `singleton_slot INTEGER NOT NULL UNIQUE CHECK (singleton_slot = 1)`, `name`, `status` (`active \| paused`), `pause_reason`, `policy_json`, `created_at`, `updated_at` | Exactly one row per Sovereign Node. Stores the hard policy ceilings (`company_daily_limit_micros`, `company_monthly_limit_micros`, `financial_auto_approve_micros`, `financial_monthly_limit_micros`, `max_concurrent_runs`, `default_lease_seconds`, `max_tree_cost_micros`) and live pause state. |
| **`agents`** | `agent_id TEXT PRIMARY KEY`, `slug TEXT UNIQUE`, `name`, `mandate`, `harness`, `harness_options_json`, `model`, `allowed_connectors_json`, `daily_budget_micros INTEGER CHECK (daily_budget_micros >= 0)`, `max_concurrent_runs INTEGER CHECK (max_concurrent_runs >= 1)`, `status` (`active \| paused \| retired`), `created_at`, `updated_at` | Persistent living company members. `harness` is an open string validated against `HarnessRegistry` (never locked to a rigid SQLite enum); `harness_options_json` carries declarative runtime options. Retiring an agent disables its triggers and cancels unstarted queued work. |
| **`workspaces`** | `workspace_id TEXT PRIMARY KEY`, `slug TEXT UNIQUE`, `kind` (`company \| git \| directory`), `root_path`, `default_branch`, `enabled INTEGER CHECK (enabled IN (0, 1))`, `created_at`, `updated_at` | Work surfaces attached to the Company. `company/init` automatically seeds the built-in `slug = 'company'` workspace (`company/` for shared agent memory & skills, physically separated from founder-only `charter/`). External repositories attach as `kind = 'git'` (cloned per-work preserving native upstream `origin`) and plain directories attach as `kind = 'directory'`. |
| **`triggers`** | `trigger_id TEXT PRIMARY KEY`, `agent_id` *(nullable for `signal` routing to unclaimed board)*, `kind` (`cron \| timer \| signal`), `schedule_expr`, `connector_id`, `signal_filter_json`, `precheck_cmd_json`, `work_template_json`, `enabled INTEGER CHECK (enabled IN (0, 1))`, `next_fire_at`, `last_fired_at`, `consecutive_failures INTEGER CHECK (consecutive_failures >= 0)`, `created_at`, `updated_at` | `$0`-idle wake and signal-routing rules. `cron`/`timer` prechecks run air-gapped (`shell=False`, founder-configured): exit `1` skips quietly at `$0`, while exit `>= 2` or timeout increments `consecutive_failures` toward circuit breaker logging in `audit_log`. Active `claim_key` prevents trigger pile-up. |
| **`work`** | `work_id TEXT PRIMARY KEY`, `parent_work_id`, `root_work_id`, `agent_id`, `trigger_id`, `workspace_id`, `title`, `instructions`, `origin` (`founder \| agent \| peer \| trigger \| signal`), `trust_level` (`founder \| system \| internal_peer \| untrusted_external`), `status` (`queued \| running \| waiting \| blocked \| done \| failed \| cancelled`), `partition_key`, `priority INTEGER CHECK (priority IN (1, 2, 3))`, `available_at`, `lease_until`, `claim_key`, `depends_on_json`, `wait_connector_id`, `wait_correlation_key`, `wait_since_at`, `updates_json`, `latest_update_seq`, `failure_retries`, `max_tree_cost_micros`, `harness_session_id`, `harness_session_harness`, `harness_session_agent_id`, `created_at`, `updated_at`, `completed_at` | Unified Work Board and lane-free partitioned priority queue. Unclaimed board items are `status = 'queued' AND agent_id IS NULL`. Enforces `CHECK ((origin = 'signal' AND trust_level = 'untrusted_external') OR (origin != 'signal' AND trust_level != 'untrusted_external'))` and `CHECK (status IN ('queued', 'cancelled') OR agent_id IS NOT NULL)`. Partial unique indexes enforce `UNIQUE(partition_key) WHERE status = 'running'` (keyed concurrency = 1) and `UNIQUE(claim_key) WHERE claim_key IS NOT NULL AND status IN ('queued','running','waiting','blocked')`. |
| **`runs`** | `run_id TEXT PRIMARY KEY`, `work_id`, `agent_id`, `harness`, `model`, `status` (`running \| completed \| failed \| cancelled \| interrupted`), `sandbox_id`, `trace_id`, `started_at`, `finished_at`, `input_tokens INTEGER`, `cached_input_tokens INTEGER`, `output_tokens INTEGER`, `cost_micros INTEGER CHECK (cost_micros IS NULL OR cost_micros >= 0)`, `cost_basis` (`exact_proxy \| partial_proxy \| harness_reported \| unpriced_tokens \| unknown_killed`), `exit_code`, `log_path`, `summary` | Partial unique index `UNIQUE(work_id) WHERE status = 'running'` guarantees at most one live `Run` per `Work`. `trace_id` links causal OpenTelemetry GenAI (`gen_ai.*`) spans across `runs` and `audit_log` with payload-redacted defaults. Raw token counts are persisted unconditionally even when a model lacks local pricing (`unpriced_tokens`, `cost_micros = NULL`); interrupted runs before usage honestly record `unknown_killed` (`cost_micros = NULL`, never synthetic `$0`). |

### 3.2 External World, Governance & Audit (`7` Tables)

| Table | Primary Key & Core Columns | Invariants & Purpose |
|---|---|---|
| **`proposals`** | `proposal_id TEXT PRIMARY KEY`, `work_id`, `run_id`, `agent_id`, `external_action_id`, `dedup_key`, `stop_kind` (`financial_threshold \| authority_expansion \| irreversible_external \| unresolvable_deadlock`), `action_kind` (`external_action \| decision`), `title`, `summary`, `payload_sha256`, `payload_json`, `status` (`pending \| approved \| steered \| rejected \| reconciled \| superseded`), `resolution_note`, `fulfillment_status` (`none \| pending \| completed \| failed`), `created_at`, `resolved_at` | Permanent ledger of the 4 Irreducible Human Stops. Partial unique indexes deduplicate pending `external_action_id` and voluntary decision `dedup_key` proposals. `payload_sha256` prevents stale approval smuggling; non-empty `resolution_note` auto-mirrors into `charter/founder-decisions.md`. |
| **`connectors`** | `connector_id TEXT PRIMARY KEY`, `slug TEXT UNIQUE`, `kind` (`http \| mcp`), `base_url`, `allowed_hosts_json`, `default_write_policy` (`approve \| allow`), `operation_rules_json`, `reconcile_rules_json`, `secret_id`, `webhook_secret_id`, `auth_injection_json`, `enabled INTEGER CHECK (enabled IN (0, 1))`, `created_at`, `updated_at` | Server-owned host allowlist, default write policy (`approve` fail-closed by default, or `allow` for autonomous writes while explicit rules and financial stops still hold), risk rules (`operation_rules_json`), optional read-only Query-First reconciliation rules (`reconcile_rules_json`), and optional inbound webhook HMAC signing secret (`webhook_secret_id`). Unregistered hosts fail closed. |
| **`secrets`** | `secret_id TEXT PRIMARY KEY`, `slug TEXT UNIQUE`, `scope` (`connector \| llm_provider`), `version INTEGER CHECK (version >= 1)`, `status` (`active \| revoked`), `created_at`, `rotated_at`, `revoked_at` | Server-side metadata index for encrypted secrets in `SecretStore` (plaintext never enters SQLite). `scope` enforces strict separation between `OutboundGateway` and `LlmBudgetProxy`. |
| **`external_actions`** | `external_action_id TEXT PRIMARY KEY`, `idempotency_key TEXT UNIQUE`, `work_id`, `run_id`, `agent_id`, `connector_id`, `action_risk` (`read \| external_write \| financial`), `amount_micros INTEGER`, `budget_window_key`, `budget_reserved INTEGER CHECK (budget_reserved IN (0, 1))`, `method`, `path`, `request_sha256`, `request_json`, `status` (`held \| executing \| succeeded \| failed \| unknown \| reconciled \| cancelled`), `reconcile_probe_status` (`none \| matched_committed \| matched_failed \| inconclusive`), `response_status INTEGER`, `response_summary_json`, `created_at`, `updated_at` | Outbound external world ledger. `read` actions never enter `unknown` or founder deadlocks. `financial` rows enforce explicit `amount_micros >= 0` even while `held`, and `budget_window_key` + `budget_reserved` guarantee exact cross-month refund conservation on both Query-First and founder reconciliation. |
| **`external_signals`** | `external_signal_id TEXT PRIMARY KEY`, `connector_id`, `external_event_id`, `correlation_key`, `occurred_at`, `received_at`, `payload_sha256`, `payload_json`, `routed_work_id REFERENCES work(work_id)` | Symmetric inbound external world ledger. `UNIQUE(connector_id, external_event_id)` drops duplicate webhook/poll deliveries at `$0`; indexed `(connector_id, correlation_key, received_at)` guarantees zero lost wakeups on `Signal-Before-Wait` races and immutable untrusted auditability. |
| **`budget_windows`** | `window_kind TEXT` (`company_daily \| company_monthly \| agent_daily`), `scope_ref`, `window_key`, `spent_micros INTEGER CHECK (spent_micros >= 0)`, `financial_committed_micros INTEGER CHECK (financial_committed_micros >= 0)`, `call_count INTEGER CHECK (call_count >= 0)`, `updated_at`, `PRIMARY KEY (window_kind, scope_ref, window_key)` | Exact integer windows for company daily/monthly spend, monthly financial commitments, and per-agent daily operating budgets. |
| **`audit_log`** | `audit_id TEXT PRIMARY KEY`, `occurred_at`, `trace_id`, `span_id`, `actor_type` (`founder \| agent \| system`), `actor_id`, `event_type`, `resource_type`, `resource_id`, `detail_json` | Scrubbed, append-only audit trail correlated by W3C `trace_id`/`span_id` and protected by SQLite `BEFORE UPDATE` and `BEFORE DELETE` abort triggers. |

---

## 4. Physical Charter Isolation & Native Workspaces (`platform/git_cli.py`)

Sourdough separates founder sovereignty physically on disk and lets agents work natively inside their assigned workspaces without custom Git server interception:

1. **Physical Founder-Only `charter/` vs. Agent-Writable `company/`:** Founder-owned `charter/COMPANY.md` and `charter/founder-decisions.md` live outside the worker-writable `company/` workspace directory (`company/memory/`, `company/skills/`). Sandbox containment excludes `charter/`, `state.db`, `vault.enc`, `vault.key`, and `host.token` from worker compute so agents read charter context from the OS prompt and cannot unilaterally mutate sovereign charter files.
2. **Three Workspace Kinds (`company | git | directory`):**
   - `company`: binds directly to `<company_dir>/company/` for shared memory, skills, and operational notes.
   - `git`: provisions a work-scoped persistent standalone clone at `sandboxes/<work_id>/repo` via standard host `git` CLI (`shell=False`, explicit timeouts), preserving the repository's upstream `origin` remote URL so agents use standard Git branches, tests, and upstream PR/CI workflows natively.
   - `directory`: binds directly to a registered local host directory with zero Git clone overhead.
3. **Work-Scoped Persistent Sandboxes (`sandboxes/<work_id>/`):** Every active `Work` owns `sandboxes/<work_id>/harness-home`, a server-owned read-only `responses/` directory for large HTTP read spills, and `repo/` for `git` workspaces, hibernating at `$0` compute across `waiting` and `blocked` turns while preserving local build caches and native harness session state. On terminal `done`, `harness-home/`, `responses/`, and compute are destroyed immediately while `git` workspace `repo/` commits remain retained at `sandboxes/<work_id>/repo` (audited via `work.git_artifact_retained`) for offline/OCI handoff; `failed`, `cancelled`, and `company`/`directory` sandboxes purge completely (and are reaped on `start == recover`).
