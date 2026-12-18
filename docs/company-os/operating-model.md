# Company Operating Model, Memory & Autonomy

Sourdough treats the **organization—not a single chat or ticket—as the unit of autonomy**, built for **99% human absence** inside a living asynchronous world.

---

## 1. Charter (`charter/COMPANY.md`) & Living `Agents`

- **`charter/COMPANY.md` (`Charter`):** Lives physically inside `<company_dir>/charter/` separated from the agent-writable `company/` workspace. Declares purpose, strategy, taste priorities, risk posture, and non-goals. Owned exclusively by the founder via the Control Plane (`PUT /api/v1/workspaces/company/protected-file`).
- **Living Persistent `Agents`:** Registered in SQLite `agents` with stable `slug`, standing **`mandate`** (what area of the company and external world the agent owns and monitors), open `harness` + `harness_options` binding, `allowed_connectors`, `daily_budget_micros`, and `max_concurrent_runs`. Paused agents hold queued work until resumed; retiring an agent disables its `Triggers` and cancels unstarted queued `Work`.

---

## 2. Unified `Work` & Partitioned Priority Queue

### 2.1 Single Unified `Work` Surface (No Artificial Event-vs-Work Split)
Founder goals, agent-created initiatives, unclaimed open board items, peer requests, `Trigger` checks, and routed external `Signals` all enter **one unified durable queue and shared Work Board (`work`)**:

- **Agent Decides Outcome:** Whether an arriving stimulus deserves silence (`no_op`), a quick reply, `$0`-idle asynchronous `waiting`, or multi-day execution inside an attached `git` or `directory` workspace is judged by the `Agent`, not pre-classified into rigid OS inbox tables.
- **Zero-Trust Provenance (`CHECK`-Enforced):** `origin` (`founder | agent | peer | trigger | signal`) and `trust_level` (`founder | system | internal_peer | untrusted_external`) guarantee `origin = 'signal'` iff `trust_level = 'untrusted_external'`. Untrusted signal payloads are wrapped in data delimiters and never steer server policy.
- **Nine Clean States:**
  - Active / Suspended (`5`): **`open`** (`agent_id IS NULL`, unclaimed on shared Work Board), **`queued`** (`agent_id IS NOT NULL`), **`running`** (exactly 1 active `Run`), **`waiting`** (unified `$0`-idle sleep on external `Signal`, deadline `available_at`, and/or `depends_on`), **`blocked`** (halted on a pending `Proposal`).
  - Terminal (`4`): **`done`**, **`no_op`** *(honest silence—audited, hidden from Briefing and active Work Board)*, **`failed`**, **`cancelled`** *(cascades cleanly to non-terminal dependent child work)*.

### 2.2 Lane-Free Partitioned Priority Queue (`domain/scheduling.py`)
Sourdough uses four standard distributed queuing primitives directly on `work` rather than hardcoded workload lanes:

1. **`partition_key` (Keyed Concurrency = 1):** Partial unique index `idx_work_running_partition` guarantees at most one `running` `Work` per `partition_key` (e.g., same workstream, same external thread `sig:<connector>:<correlation_key>`, or same trigger `trigger:<id>`). Different `partition_key`s execute concurrently **even on the same `Agent`** up to `agent.max_concurrent_runs`.
2. **`priority` (`1 > 2 > 3`):** Ordered by `(priority, available_at, created_at, work_id)` within global `policy.max_concurrent_runs` and per-agent `agent.max_concurrent_runs`.
3. **`available_at`:** Single indexed timestamp unifying immediate dispatch, retry backoff, and mandatory `waiting` deadlines (`wake_at`).
4. **`lease_until`:** Visibility timeout renewed while the `Run` is alive and reclaimed deterministically by `start == recover`.

### 2.3 Ownership, Freshness & Anti-Bureaucracy Peer Commons
- **Claim Dedup & Acyclic `depends_on`:** Active `claim_key` deduplicates concurrent work via partial `UNIQUE` index. `depends_on_json` is validated acyclic at post time; if a dependency terminates as `failed` or `cancelled`, any `waiting` caller wakes **immediately** with diagnostic context instead of stalling until `wake_at`.
- **Shared Work Board & Transactive Roster:** Any active `Agent` may post `open` work (`agent_id = NULL`) or targeted peer requests (bounded by `max_tree_cost_micros`), inspect peers' mandates via `sourdough_company_state`'s **Transactive Roster**, and atomically claim `open` work (`WHERE status = 'open' AND agent_id IS NULL`). **Zero peer-permission requests exist:** authority is 100% decided by OS policy, eliminating multi-agent permission bureaucracy.
- **Zero-Lost-Update Freshness (`updates_json` + `observed_update_seq`):** Mid-work founder steers or arriving signals increment `latest_update_seq`. Calling `sourdough_company_state` refreshes the active run's `observed_update_seq`; if an unseen steer arrived before clean `exit 0`, Sourdough automatically requeues `work -> queued` instead of silently closing `done`.

---

## 3. `$0`-Idle Async Living Rhythm (`Triggers`, 4-Step `Signal` Routing & `waiting`)

- **`Triggers` (`cron | timer | signal`):** `cron` (`cronsim`) and `timer` rules evaluate in-process at `$0` LLM cost and skip duplicates via active `claim_key`. Air-gapped `precheck_cmd_json` (`shell=False`) separates exit `1` (quiet skip at `$0`) from exit `>= 2` or timeout (increments `consecutive_failures` -> circuit breaker event in `audit_log`).
- **4-Step Atomic `Signal` Routing (`POST /api/v1/signals`, inside one `BEGIN IMMEDIATE`):**
  1. Insert into `external_signals` (`UNIQUE(connector_id, external_event_id)` drops duplicate deliveries at `$0`).
  2. If a `Work` row is `waiting` on `(wait_connector_id, wait_correlation_key)`, append the untrusted signal update (`latest_update_seq += 1`), transition `waiting -> queued`, set `available_at = now`, and wake the scheduler via in-process `asyncio.Event` (`< 0.01ms`).
  3. Else if a non-terminal `Work` owns `(wait_connector_id, wait_correlation_key)` or `partition_key = "sig:" + connector_slug + ":" + correlation_key`, attach the signal update (`latest_update_seq += 1`). If that running agent subsequently calls `sourdough_wait(..., since_at=...)`, the OS inspects `external_signals` and immediately returns `signal_already_arrived` (**zero lost `Signal-Before-Wait` wakeups and zero split threads**).
  4. Else match enabled `Trigger(kind='signal')` rules to enqueue `Work(origin='signal', trust_level='untrusted_external')`; unmatched signals persist durably in `external_signals` at `$0`.
- **Unified `$0` `waiting` (`sourdough_wait`):** Requires a bounded deadline `wake_at`, hibernates the work-scoped persistent `Sandbox` (`sandboxes/<work_id>/`) at `$0` compute while preserving local workspace & native harness session state, and resumes upon matching `Signal`, dependency termination, or deadline expiry.

---

## 4. Natural Completion, Native Workflows & External Governance

Agents execute natively inside their workspace (`company/`, standalone `git` clone preserving upstream `origin`, or mounted `directory`) using standard tests, linters, branches, and upstream CI/PR workflows without Sourdough intercepting local file or Git mutations:

- **Natural `exit 0` Settlement:** When a `Run` exits `0` cleanly while `work.status = 'running'`, Sourdough checks whether unseen updates arrived since `observed_update_seq` (requeuing to `queued` if so), otherwise settles `work -> done` and wakes dependent work. Non-zero exits increment `failure_retries` (retrying up to `3` attempts before marking `failed`).
- **External Stops (`proposals`):** Financial thresholds, irreversible external writes, and unresolvable deadlocks halt deterministically via `proposals` (`work -> blocked`) pinned by `payload_sha256`.

---

## 5. Institutional Memory & Founder Taste Anchors

Agents organize shared and personal Markdown knowledge (`company/memory/`, `company/skills/`, project docs) natively using standard file tools—with zero artificial OS byte caps or server-side GC daemons competing over workspace files:

1. **Founder Taste Anchor Auto-Mirror (`charter/founder-decisions.md`):** Whenever the founder resolves any `Proposal` with a non-empty `resolution_note`, Sourdough automatically appends an immutable timestamped Taste Anchor into `charter/founder-decisions.md`. Because `charter/` is physically excluded from worker write access, agents cannot unilaterally overwrite sovereign founder judgments.
2. **Lossless Operational Ledger:** Every `Work`, `Run`, `Proposal`, `Action` (including scrubbed, untrusted-fenced response summaries), and `Signal` remains permanently queryable in `state.db`.

---

## 6. Crash Convergence (`start == recover`) & Calm `Briefing`

- **Unified `start == recover`:** On every startup, `sourdough-server` (1) reaps orphaned sandboxes and `clones/` directories, (2) settles pending approved proposals safely, (3) marks interrupted `running` `Runs` `interrupted`/`unknown_killed` and reclaims expired `work.lease_until` leases to `queued`, (4) drains leftover retired-agent work idempotently, (5) transitions interrupted `executing` `Actions` (`read -> failed`, writes `-> unknown` + Query-First reconciliation probe), and (6) resumes scheduling if `company.status = 'active'`.
- **Natural `exit 0` & Honest Failure Semantics:** Clean `exit 0` settles `work -> done` directly without requiring a separate submit RPC; non-zero exits increment `failure_retries` (retrying up to `3` attempts before failing) and killed runs requeue cleanly without faking `done`.
- **Calm 99%-Absence `Briefing` (`GET /api/v1/briefing`):** Strict `Presence` priority (`waiting_on_you > working > quiet`), surfacing pending `Proposals` (`payload_sha256`), active work counts, and exact integer spend—while cleanly omitting `no_op` silence from operator noise.
