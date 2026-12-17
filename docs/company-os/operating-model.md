# Company Operating Model, Verification Gate, Memory & Autonomy

Sourdough treats the **organization—not a single chat or ticket—as the unit of autonomy**, built for **99% human absence** inside a living asynchronous world.

---

## 1. Charter (`COMPANY.md`), `.sourdough/**` & Living `Agents`

- **`COMPANY.md` (`Charter`):** Lives at the root of `main` in the built-in `company` `Workspace` (`company.git`). Declares purpose, strategy, taste priorities, risk posture, and non-goals. Owned exclusively by the founder (`authority_expansion` `Proposal` required for any agent-proposed edit).
- **`.sourdough/checks.json`:** Lives on `main` in any `Workspace` (`company` or `attached_git`, protected from unilateral agent mutation) declaring deterministic standing-check commands (`name`, `command: list[str]`, `timeout_seconds`) executed air-gapped at `$0` LLM cost by `Verification Gate`. Malformed `.sourdough/checks.json` **fails closed**.
- **Living Persistent `Agents`:** Registered in SQLite `agents` with stable `slug`, standing **`mandate`** (what area of the company and external world the agent owns and monitors), open `harness` + `harness_options` binding, `writable_paths` (`<workspace_slug>:<glob>`), `allowed_connectors`, `daily_budget_micros`, `max_concurrent_runs`, and isolated **`Agent Memory`** (`company:memory/agents/<slug>/`). Paused agents hold queued work until resumed; retiring an agent disables its `Triggers`, cancels unstarted queued `Work`, and freezes its `Agent Memory` archive permanently.

---

## 2. Unified `Work`, Partitioned Priority Queue & Peer Commons

### 2.1 Single Unified `Work` Surface (No Artificial Event-vs-Work Split)
Founder goals, agent-created initiatives, unclaimed open board items, peer requests, `Trigger` checks, and routed external `Signals` all enter **one unified durable queue and shared Work Board (`work`)** with zero Git merge columns:

- **Agent Decides Outcome:** Whether an arriving stimulus deserves silence (`no_op`), a quick reply, `$0`-idle asynchronous `waiting`, or a multi-day initiative with multiple `Changesets` is judged by the `Agent`, not pre-classified into rigid OS inbox tables.
- **Zero-Trust Provenance (`CHECK`-Enforced):** `origin` (`founder | agent | peer | trigger | signal`) and `trust_level` (`founder | system | internal_peer | untrusted_external`) guarantee `origin = 'signal'` iff `trust_level = 'untrusted_external'`. Untrusted signal payloads are wrapped in data delimiters and never steer server policy.
- **Nine Clean States:**
  - Active / Suspended (`5`): **`open`** (`agent_id IS NULL`, unclaimed on shared Work Board), **`queued`** (`agent_id IS NOT NULL`), **`running`** (exactly 1 active `Run`), **`waiting`** (unified `$0`-idle sleep on external `Signal`, deadline `available_at`, and/or `depends_on`), **`blocked`** (halted on a pending `Proposal`).
  - Terminal (`4`): **`done`**, **`no_op`** *(honest silence—audited, hidden from Briefing and active Work Board)*, **`failed`**, **`cancelled`** *(cascades cleanly to non-terminal dependent child work)*.
- **Three Structural Modes (`mode`):**
  1. **`execute`** — Full autonomous execution within hard permissions (`Workspace` `Changesets`, outbound `Actions`, `Findings`, `sourdough_work`, `sourdough_wait`, or silent `no_op`).
  2. **`audit`** — Clean-room independent reality verification on a read-only snapshot at `changeset.checked_sha` with zero write privileges; may query policy-allowlisted external **`read`-only** connectors to cross-check external reality (writes and financial calls remain forbidden); completes strictly via a verbatim-evidence `Finding` (`approved | changes_requested`).
  3. **`isolated_research`** — Fresh empty directory with zero company or attached repository files mounted; allowed external `read` research connectors only to prevent private-workspace exfiltration; completes via an evidence-backed `Finding`.

### 2.2 Lane-Free Partitioned Priority Queue (`domain/scheduling.py`)
Sourdough uses four standard distributed queuing primitives directly on `work` rather than hardcoded workload lanes:

1. **`partition_key` (Keyed Concurrency = 1):** Partial unique index `idx_work_running_partition` guarantees at most one `running` `Work` per `partition_key` (e.g., same workstream, same external thread `sig:<connector>:<correlation_key>`, or same trigger `trigger:<id>`). Different `partition_key`s execute concurrently **even on the same `Agent`** up to `agent.max_concurrent_runs`.
2. **`priority` (`1 > 2 > 3`) + P1 Slot Reservation + Aging:** With global `max_concurrent_runs = N` and `p1_reserved_slots = R`, priority `1` work uses all `N` slots while priority `2`/`3` enter only when `running < N - R` (eliminating Head-of-Line Blocking). Waiting past `priority_aging_seconds` promotes effective priority `3 -> 2` without consuming P1 emergency slots.
3. **`available_at`:** Single indexed timestamp unifying immediate dispatch, retry backoff, and mandatory `waiting` deadlines (`wake_at`).
4. **`lease_until`:** Visibility timeout renewed while the `Run` is alive and reclaimed deterministically by `start == recover`.

### 2.3 Ownership, Freshness & Anti-Bureaucracy Peer Commons
- **Claim Dedup, Exclusive `owned_paths` & Acyclic `depends_on`:** Active `claim_key` deduplicates concurrent work via partial `UNIQUE` index. `owned_paths` (`<workspace_slug>:<prefix>`) enforces segment-boundary write-lease disjointness across active non-ancestor work. `depends_on_json` is validated acyclic at post time; if a dependency terminates as `failed` or `cancelled`, any `waiting` caller wakes **immediately** with diagnostic context instead of stalling until `wake_at`.
- **Shared Work Board, Evidence Board & Transactive Roster:** Any active `Agent` may post `open` work (`agent_id = NULL`) or targeted peer requests (bounded by `peer_post_window` hourly quota and `max_tree_cost_micros` cost envelope), inspect peers' mandates via `sourdough_company_state`'s **Transactive Roster**, atomically claim `open` work (`WHERE status = 'open' AND agent_id IS NULL`), and share verbatim evidence on `findings`. **Zero peer-permission requests exist:** authority is 100% decided by OS policy, eliminating multi-agent permission bureaucracy.
- **Zero-Lost-Update Freshness (`updates_json` + `expected_update_seq`):** Mid-work updates increment `latest_update_seq`. `sourdough_company_state` is strictly read-only; `sourdough_submit` requires explicit `expected_update_seq == work.latest_update_seq` (verified pre-check and again inside `BEGIN IMMEDIATE`), returning `{status: "stale_context", latest_update_seq, missed_updates}` on mismatch.

---

## 3. `$0`-Idle Async Living Rhythm (`Triggers`, 4-Step `Signal` Routing & `waiting`)

- **`Triggers` (`cron | timer | signal`):** `cron` (`cronsim`) and `timer` rules evaluate in-process at `$0` LLM cost and skip duplicates via active `claim_key`. Air-gapped `precheck_cmd_json` (`shell=False`) separates exit `1` (quiet skip at `$0`) from exit `>= 2` or timeout (increments `consecutive_failures` -> circuit breaker + deduplicated `Finding`).
- **4-Step Atomic `Signal` Routing (`POST /api/v1/signals`, inside one `BEGIN IMMEDIATE`):**
  1. Insert into `external_signals` (`UNIQUE(connector_id, external_event_id)` drops duplicate deliveries at `$0`).
  2. If a `Work` row is `waiting` on `(wait_connector_id, wait_correlation_key)`, append the untrusted signal update (`latest_update_seq += 1`), transition `waiting -> queued`, set `available_at = now`, and wake the scheduler via in-process `asyncio.Event` (`< 0.01ms`).
  3. Else if a non-terminal `Work` owns `(wait_connector_id, wait_correlation_key)` or `partition_key = "sig:" + connector_slug + ":" + correlation_key`, attach the signal update (`latest_update_seq += 1`). If that running agent subsequently calls `sourdough_wait(..., since_at=...)`, the OS inspects `external_signals` and immediately returns `signal_already_arrived` (**zero lost `Signal-Before-Wait` wakeups and zero split threads**).
  4. Else match enabled `Trigger(kind='signal')` rules to enqueue `Work(origin='signal', trust_level='untrusted_external')`; unmatched signals persist durably in `external_signals` at `$0`.
- **Unified `$0` `waiting` (`sourdough_wait`):** Requires a bounded deadline `wake_at`, checkpoints dirty workspace WIP to `refs/wip/<work_id>`, terminates the `Sandbox` (`$0` idle), and resumes on fresh `main` + WIP patch upon matching `Signal`, dependency termination, or deadline expiry.

---

## 4. Three-Tier Reality Verification Ladder (`Verification Gate`)

When an `execute` agent calls `sourdough_submit(action: "complete" | "checkpoint" | "no_op", workspace_slug, summary, expected_update_seq)`:

1. **Tier 0 (`$0` Deterministic & Ledger Gate):**
   - Verifies `work.status = 'running'`, `submit_attempts < cap`, `expected_update_seq == work.latest_update_seq`, and (for `complete`) zero unresolved blocking dependencies.
   - **`action = 'no_op'`:** Verifies zero dirty uncommitted changes across all mounted workspaces (preventing accidental diff loss) and transitions `work -> no_op`.
   - **Workspace diff present (`complete` or `checkpoint`):** Host-stages each dirty workspace via `O_NOFOLLOW` walk -> rejects secret leaks, cross-agent `Agent Memory` writes (`company:memory/agents/<other>/`), `Company Memory` byte-cap breaches, `writable_paths` / `owned_paths` violations, invalid `SKILL.md` frontmatter, and failing air-gapped `.sourdough/checks.json` (returning exact failures directly to the live `Run`).
   - **Zero workspace diff on `action = 'complete'`:** Requires at least one verifiable ledger effect produced by this `Work` (`succeeded` `Action`, persisted `Finding`, posted `Work`, or prior merged `Changeset`)—rejecting empty self-attestation with `422 no_observable_effect`. When `policy.audit_external_actions = true` and the `Work` executed external `Actions`, completion clears through Tier-1 clean-room `audit` (`target_changeset_id = NULL`) against live read-only external reality—or escalates to a Tier-2 founder completion `Proposal` once `policy.max_audit_rounds_per_work` is reached (refusing stale `expected_update_seq` approvals cleanly).
2. **Tier 1 (High-Risk Clean-Room Independent `audit`):**
   - Triggered when a `Changeset` touches `policy.audit_required_paths` (non-protected) or when `policy.audit_external_actions = true` on external-action-only completion. Selects a distinct active peer (`auditor != author`, preferring distinct model/harness and least privilege), spawns an `audit` `Work` containing the original `Work` specification, exact `base_sha -> checked_sha` diff target (for `Changesets`), authoritative `external_actions` ledger summary, and clearly fenced untrusted author self-report, and puts author `Work` in `$0` `waiting`.
   - **Auto-Convergence on `approved`:** When the peer records a verbatim-evidence `Finding` with `outcome = 'approved'` matching `checked_sha` (or matching an external-action `audit` work with `audited_changeset_id = NULL`), `Verification Gate` **directly executes the 3-step CAS `main` merge** on the pinned `Changeset` (or closes the external-action `Work` `done`) without wasting an extra author `Run`.
   - **`changes_requested` & Caps:** Wakes author `Work` with summary **and verbatim `evidence.observations`** up to `policy.max_audit_rounds_per_work`, then escalates cleanly to Tier 2 `Proposal`. Exhausting `audit_daily` (`audit_budget_cap_bps`) pauses **only** new `audit` runs with a deduplicated `Finding` while leaving `execute` work unblocked.
3. **Tier 2 (4 Irreducible Human Stops `Proposal`):**
   - Protected paths (`COMPANY.md`, `.sourdough/**`, meta-skills, `require_owner_approval_paths`), `financial_threshold`, `irreversible_external`, or `unresolvable_deadlock` halt via `proposals` (`work -> blocked`).
   - Every landed `Changeset` supports independent, idempotent 1-click `[Undo]` (`POST /api/v1/changesets/{changeset_id}/undo`).

---

## 5. Three-Plane Compounding `Memory` & Anti-Bloat (`company/memory.py`)

To defeat context rot and 20:1 rule bloat, memory is separated mechanically into three planes:

1. **`Company Memory` (`company:memory/company/`):** Shared institutional truth, verified lessons, and taste anchors. Guarded by the **Promotion Gate** (hard active byte cap `policy.max_company_memory_bytes`, required metadata, optional peer `audit`), **`[EXPIRED]` temporal supersession**, and a periodic **Sleep-Time GC** `Trigger` that reclaims expired/superseded active space under strict Git CAS (aborting cleanly if a concurrent promotion landed) while never erasing Git/SQLite history.
2. **Founder Taste Anchor Auto-Mirror:** Whenever the founder resolves any `Proposal` with a non-empty `resolution_note`, Sourdough automatically commits an immutable timestamped Taste Anchor into `company:memory/company/founder-decisions.md` under `workspace_git_lock`. Sleep-Time GC may never silently delete active Founder Taste Anchors.
3. **`Agent Memory` (`company:memory/agents/<slug>/`) & Lossless Ledger:** Exclusively writable by `<slug>`, frozen/archived permanently on agent retirement, and injected at `Run` start alongside `Company Memory` and `Skills` strictly as a **`<= 2 KiB` lazy directory index** (agents read specific files on demand). Full lossless episodic history remains permanently queryable in `state.db` and Git history.

---

## 6. Crash Convergence (`start == recover`) & Calm `Briefing`

- **Unified `start == recover`:** On every startup, `sourdough-server` (1) reaps orphaned sandboxes and `clones/`/`staging/` directories, (2) scans workspace `main` branches for persisted `changesets.pending_merge_id` trailers and converges landed merges idempotently while rolling back unlanded Step-A intents, (3) settles pending approved proposals safely, (4) marks interrupted `running` `Runs` `interrupted`/`unknown_killed` and reclaims expired `work.lease_until` leases to `queued`, (5) transitions interrupted `executing` `Actions` (`read -> failed`, writes `-> unknown` + Query-First reconciliation probe), and (6) resumes scheduling if `company.status = 'active'`.
- **Honest Exit Semantics:** If an `execute` `Run` exits `0` without calling `sourdough_submit` or `sourdough_wait` and is not `blocked`, Sourdough increments `failure_retries` (retrying up to `3` attempts before failing) or marks `failed` honestly—never faking `done`.
- **Calm 99%-Absence `Briefing` (`GET /api/v1/briefing`):** Strict `Presence` priority (`waiting_on_you > working > quiet`), surfacing pending `Proposals` (`payload_sha256`), recent landed `Changesets` with 1-click `[Undo]` IDs, open verbatim-evidence `Findings`, and exact integer spend—while cleanly omitting `no_op` silence from operator noise.
