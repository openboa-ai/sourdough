# Company Operating Model, Verification Gate, Memory & Autonomy

Sourdough treats the **organization—not a single chat or ticket—as the unit of autonomy**, built for **99% human absence** inside a living asynchronous world.

---

## 1. Charter (`COMPANY.md`), `.sourdough/**` & Living `Agents`

- **`COMPANY.md` (`Charter`):** Lives at the root of `main` in the built-in `company` `Workspace` (`company.git`). Declares purpose, strategy, taste priorities, risk posture, and non-goals. Owned exclusively by the founder (`authority_expansion` `Proposal` required for any agent-proposed edit).
- **`.sourdough/checks.json`:** Lives on `main` in any `Workspace` (`company` or `attached_git`, protected from unilateral agent mutation) declaring deterministic standing-check commands (`name`, `command: list[str]`, `timeout_seconds`) executed air-gapped at `$0` LLM cost by `Verification Gate`. Malformed `.sourdough/checks.json` **fails closed**.
- **Living Persistent `Agents`:** Registered in SQLite `agents` with stable `slug`, standing **`mandate`** (what area of the company and external world the agent owns and monitors), open `harness` + `harness_options` binding, optional `writable_paths` (`[]` by default = open to all non-protected workspace paths, or explicit `<workspace_slug>:<glob>` narrowing), `allowed_connectors`, `daily_budget_micros`, and `max_concurrent_runs`. Paused agents hold queued work until resumed; retiring an agent disables its `Triggers` and cancels unstarted queued `Work`.

---

## 2. Unified `Work`, Partitioned Priority Queue & Composable `RunCapabilities`

### 2.1 Single Unified `Work` Surface (No Artificial Event-vs-Work Split)
Founder goals, agent-created initiatives, unclaimed open board items, peer requests, `Trigger` checks, and routed external `Signals` all enter **one unified durable queue and shared Work Board (`work`)** with zero Git merge columns:

- **Agent Decides Outcome:** Whether an arriving stimulus deserves silence (`no_op`), a quick reply, `$0`-idle asynchronous `waiting`, or a multi-day initiative with multiple `Changesets` is judged by the `Agent`, not pre-classified into rigid OS inbox tables.
- **Zero-Trust Provenance (`CHECK`-Enforced):** `origin` (`founder | agent | peer | trigger | signal`) and `trust_level` (`founder | system | internal_peer | untrusted_external`) guarantee `origin = 'signal'` iff `trust_level = 'untrusted_external'`. Untrusted signal payloads are wrapped in data delimiters and never steer server policy.
- **Nine Clean States:**
  - Active / Suspended (`5`): **`open`** (`agent_id IS NULL`, unclaimed on shared Work Board), **`queued`** (`agent_id IS NOT NULL`), **`running`** (exactly 1 active `Run`), **`waiting`** (unified `$0`-idle sleep on external `Signal`, deadline `available_at`, and/or `depends_on`), **`blocked`** (halted on a pending `Proposal`).
  - Terminal (`4`): **`done`**, **`no_op`** *(honest silence—audited, hidden from Briefing and active Work Board)*, **`failed`**, **`cancelled`** *(cascades cleanly to non-terminal dependent child work)*.
- **Composable `RunCapabilities` & Three Mode Presets (`mode`):**
  Every `Run` resolves an explicit `RunCapabilities` grant (`can_push_main`, `can_use_git_workspace`, `can_read_external`, `can_write_external`, `can_post_work`, `can_manage_triggers`, `can_record_verdict`, `allowed_connectors`) by intersecting any work-level `capabilities` override with the mode preset and `agent.allowed_connectors` (strictly narrowing, never elevating, and inherited by child works/triggers):
  1. **`execute`** — Full autonomous execution within hard permissions (`can_push_main`, `can_use_git_workspace`, `can_read_external`, `can_write_external`, `can_post_work`, `can_manage_triggers` all enabled by default; native Git pushes, outbound `Actions`, `Findings`, `sourdough_work`, `sourdough_wait`, natural `exit 0` completion).
  2. **`audit`** — Clean-room independent verification on a fresh writable clone pinned to `changeset.checked_sha` (so auditors can run tests/compilers freely without touching `main` or the author's sandbox), with `can_use_git_workspace = true`, `can_push_main = false` (Git pushes `403`), `can_read_external = true`, `can_write_external = false`, `can_post_work = false`, `can_manage_triggers = false`, and `can_record_verdict = true`; completes via a `Finding` (`approved | changes_requested`, `audited_changeset_id`).
  3. **`isolated_research`** — Fresh empty directory with zero company or attached repository files mounted (`can_use_git_workspace = false`, `can_push_main = false`, `can_read_external = true`, `can_write_external = false`, `can_post_work = false`, `can_manage_triggers = false`) to prevent private-workspace exfiltration; completes via an evidence-backed `Finding`.

### 2.2 Lane-Free Partitioned Priority Queue (`domain/scheduling.py`)
Sourdough uses four standard distributed queuing primitives directly on `work` rather than hardcoded workload lanes:

1. **`partition_key` (Keyed Concurrency = 1):** Partial unique index `idx_work_running_partition` guarantees at most one `running` `Work` per `partition_key` (e.g., same workstream, same external thread `sig:<connector>:<correlation_key>`, or same trigger `trigger:<id>`). Different `partition_key`s execute concurrently **even on the same `Agent`** up to `agent.max_concurrent_runs`.
2. **`priority` (`1 > 2 > 3`):** Ordered by `(priority, available_at, created_at, work_id)` within global `policy.max_concurrent_runs` and per-agent `agent.max_concurrent_runs`.
3. **`available_at`:** Single indexed timestamp unifying immediate dispatch, retry backoff, and mandatory `waiting` deadlines (`wake_at`).
4. **`lease_until`:** Visibility timeout renewed while the `Run` is alive and reclaimed deterministically by `start == recover`.

### 2.3 Ownership, Freshness & Anti-Bureaucracy Peer Commons
- **Claim Dedup & Acyclic `depends_on`:** Active `claim_key` deduplicates concurrent work via partial `UNIQUE` index. `depends_on_json` is validated acyclic at post time; if a dependency terminates as `failed` or `cancelled`, any `waiting` caller wakes **immediately** with diagnostic context instead of stalling until `wake_at`.
- **Shared Work Board, Evidence Board & Transactive Roster:** Any active `Agent` with `can_post_work` may post `open` work (`agent_id = NULL`) or targeted peer requests (bounded by `max_tree_cost_micros`), inspect peers' mandates via `sourdough_company_state`'s **Transactive Roster**, atomically claim `open` work (`WHERE status = 'open' AND agent_id IS NULL`), and share evidence on `findings`. **Zero peer-permission requests exist:** authority is 100% decided by OS policy, eliminating multi-agent permission bureaucracy.
- **Zero-Lost-Update Freshness (`updates_json` + server-pinned `submitted_update_seq`):** Mid-work updates increment `latest_update_seq`. `sourdough_company_state` is strictly read-only (with an optional `sections` filter for focused queries). Agents push natively via `git push` with zero update-sequence ceremony; when a push is held for asynchronous Tier-1 `audit` or Tier-2 founder `Proposal`, the server snapshots `work.latest_update_seq` internally and rejects landing (`stale_context`) if the founder subsequently steered the work.

---

## 3. `$0`-Idle Async Living Rhythm (`Triggers`, 4-Step `Signal` Routing & `waiting`)

- **`Triggers` (`cron | timer | signal`):** `cron` (`cronsim`) and `timer` rules evaluate in-process at `$0` LLM cost and skip duplicates via active `claim_key`. Air-gapped `precheck_cmd_json` (`shell=False`) separates exit `1` (quiet skip at `$0`) from exit `>= 2` or timeout (increments `consecutive_failures` -> circuit breaker + deduplicated `Finding`).
- **4-Step Atomic `Signal` Routing (`POST /api/v1/signals`, inside one `BEGIN IMMEDIATE`):**
  1. Insert into `external_signals` (`UNIQUE(connector_id, external_event_id)` drops duplicate deliveries at `$0`).
  2. If a `Work` row is `waiting` on `(wait_connector_id, wait_correlation_key)`, append the untrusted signal update (`latest_update_seq += 1`), transition `waiting -> queued`, set `available_at = now`, and wake the scheduler via in-process `asyncio.Event` (`< 0.01ms`).
  3. Else if a non-terminal `Work` owns `(wait_connector_id, wait_correlation_key)` or `partition_key = "sig:" + connector_slug + ":" + correlation_key`, attach the signal update (`latest_update_seq += 1`). If that running agent subsequently calls `sourdough_wait(..., since_at=...)`, the OS inspects `external_signals` and immediately returns `signal_already_arrived` (**zero lost `Signal-Before-Wait` wakeups and zero split threads**).
  4. Else match enabled `Trigger(kind='signal')` rules to enqueue `Work(origin='signal', trust_level='untrusted_external')`; unmatched signals persist durably in `external_signals` at `$0`.
- **Unified `$0` `waiting` (`sourdough_wait`):** Requires a bounded deadline `wake_at`, hibernates the work-scoped persistent `Sandbox` (`sandboxes/<work_id>/`) at `$0` compute while preserving local workspace & native harness session state, and resumes upon matching `Signal`, dependency termination, or deadline expiry.

---

## 4. Three-Tier Reality Verification Ladder (`Verification Gate`)

Agents publish repository commits natively over the authenticated Worker Plane Git Smart-HTTP endpoint (`git push` -> `/git/{workspace_slug}.git/git-receive-pack`) and complete work via natural `exit 0`:

1. **Tier 0 (`$0` Deterministic Git Receive-Pack Gate):**
   - Pre-body `_GitRpcLimiter` bounds concurrent and per-run Git writes (`<= 50`), then unpacks the incoming push inside an isolated ephemeral bare repository seeded strictly from `default_branch` (`core.hooksPath=/dev/null`, `transfer.fsckObjects=true`, `receive.fsckObjects=true`, `transfer.unpackLimit=1`, zero `alternates` to hidden refs)—never mutating `repo_path` before validation passes.
   - Rejects ref deletions, non-`refs/heads/*` pushes, non-fast-forward/stale `main` pushes (`stale_branch_base` / `non_fast_forward`), Git submodules/gitlinks, `.git`/`.gitmodules` edits, escaping/absolute/`.git`/`.sourdough` symlinks (while allowing safe relative intra-repo symlinks), `> 16 MiB` blobs, active secret leaks across every newly introduced commit message and blob in `pinned_main..new_sha`, explicit `writable_paths` violations (when configured; open by default outside protected paths), and failing air-gapped `.sourdough/checks.json` (streaming exact failing check output back over the Git sideband).
   - Tier-0 pushes land immediately via 3-step CAS merge while keeping `work.status = 'running'` so the agent can continue working or exit cleanly.
   - **Natural `exit 0` Settlement:** When an `execute` `Run` exits `0` cleanly while `work.status = 'running'`, Sourdough settles `work -> done` directly. Non-zero exits increment `failure_retries` (retrying up to `3` attempts before marking `failed`).
2. **Tier 1 (High-Risk Clean-Room Independent `audit`):**
   - Triggered when a `Changeset` touches `policy.audit_required_paths` (non-protected). Selects a distinct active peer (`auditor != author`, preferring distinct model/harness and least privilege), spawns an `audit` `Work` containing the original `Work` specification and exact `base_sha -> checked_sha` diff target (auditors query `work_external_actions` on demand via `sourdough_company_state`), and puts author `Work` in `$0` `waiting`.
   - **Auto-Convergence on `approved`:** When the peer records a `Finding` with `outcome = 'approved'` matching `audited_changeset_id`, `Verification Gate` **directly executes the 3-step CAS `main` merge** on the pinned `Changeset` without wasting an extra author `Run`.
   - **`changes_requested` & Caps:** Wakes author `Work` with diagnostic feedback up to `3` audit rounds (`MAX_AUDIT_ROUNDS`), then escalates cleanly to Tier 2 `Proposal`.
3. **Tier 2 (4 Irreducible Human Stops `Proposal`):**
   - Protected paths (`COMPANY.md`, `.sourdough/**`, `memory/company/founder-decisions.md`, `require_owner_approval_paths`), `financial_threshold`, `irreversible_external`, or `unresolvable_deadlock` halt via `proposals` (`work -> blocked`).
   - Every landed `Changeset` supports independent, idempotent 1-click `[Undo]` (`POST /api/v1/changesets/{changeset_id}/undo`).

---

## 5. Institutional Memory & Founder Taste Anchors (`company/memory.py`)

Agents organize shared and personal Markdown knowledge (`company:memory/`, `company:skills/`, project docs) natively inside Git using standard harness file and Git tools—with zero artificial OS byte caps or server-side GC daemons competing over workspace files:

1. **Founder Taste Anchor Auto-Mirror (`company:memory/company/founder-decisions.md`):** Whenever the founder resolves any `Proposal` with a non-empty `resolution_note`, Sourdough automatically commits an immutable timestamped Taste Anchor into `company:memory/company/founder-decisions.md` under `workspace_git_lock`. Because this path is built-in protected, agents can read it natively on every run while unilateral edits require founder approval.
2. **Lossless Operational Ledger:** Every `Work`, `Run`, `Changeset`, `Finding`, `Proposal`, `Action` (including scrubbed, untrusted-fenced response summaries), and `Signal` remains permanently queryable in `state.db` and Git history.

---

## 6. Crash Convergence (`start == recover`) & Calm `Briefing`

- **Unified `start == recover`:** On every startup, `sourdough-server` (1) reaps orphaned sandboxes and `clones/`/`staging/` directories, (2) scans workspace `main` branches for persisted `changesets.pending_merge_id` trailers and converges landed merges idempotently while rolling back unlanded Step-A intents, (3) settles pending approved proposals safely, (4) marks interrupted `running` `Runs` `interrupted`/`unknown_killed` and reclaims expired `work.lease_until` leases to `queued`, (5) transitions interrupted `executing` `Actions` (`read -> failed`, writes `-> unknown` + Query-First reconciliation probe), and (6) resumes scheduling if `company.status = 'active'`.
- **Natural `exit 0` & Honest Failure Semantics:** Clean `exit 0` on an `execute` `Run` settles `work -> done` directly without requiring a separate submit RPC; non-zero exits increment `failure_retries` (retrying up to `3` attempts before failing) and killed runs requeue cleanly without faking `done`.
- **Calm 99%-Absence `Briefing` (`GET /api/v1/briefing`):** Strict `Presence` priority (`waiting_on_you > working > quiet`), surfacing pending `Proposals` (`payload_sha256`), recent landed `Changesets` with 1-click `[Undo]` IDs, open `Findings`, and exact integer spend—while cleanly omitting `no_op` silence from operator noise.
