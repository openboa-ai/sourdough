# Work-Centric Unified Collaboration, Elicitation & Post-Outcome Learning Specification

Document Class: **Normative Change Specification** · Status: **Verified (PR #269 Backend + PR 2 Client, Canonical Docs & Live `gpt-6-luna` Rehearsal Complete)** · Conventions: RFC 2119 (`MUST`, `MUST NOT`, `SHALL`, `SHOULD`, `MAY`) · [Product Intent](../../intent.md) · [System Specification (`SPEC.md`)](../../SPEC.md) · [Core OS Zero-Base Design](../core-os-design.md) · [Agent Internal Architecture](../agent-design.md) · [Shift Execution Protocol](../shift-protocol.md) · [Agent Interface & Admin API](../interface-design.md) · [Board Client UI](../client-design.md) · [AI-Native SDLC & Evals](../eval-design.md) · [Autonomous Runtime Architecture](../autonomous-runtime-architecture/spec.md) · [Implementation Architecture](../implementation-architecture.md) · [Code Standards](../code-standards.md) · [Delivery Lifecycle](../lifecycle.md)

---

## 1. Intent, Scope & Structural Problem Statement

### 1.1 Product & Operator Intent
Sourdough operates as an industry-neutral autonomous operating system for an AI-staffed organization (`1 Instance = 1 Company = 1 Repo`). Earlier Core collaboration paired a free-form channel messenger (`channels`, `channel_members`, `messages`, `collab.*`) with a dependency-aware shared work board (`work_items`, `work_dependencies`). Operational verification demonstrated that state-driven `WorkItem` transitions and bounded State-Carrying Wake Context carry routine multi-agent coordination cleanly, whereas free-form broadcast channels introduce dual-silo fragmentation, context bleed, and structural coupling debt:

1. **Synthetic Channel Hijacking & Fragile String Parsing:** Recording peer-review feedback on a `WorkItem` forced `WorkBoardService` to locate or silently synthesize `#general`, post dummy root messages (`[Work wrk_...] ...`), leak those roots into Executive Briefings, and parse prose prefixes (`[Changes Requested`) to compute review rounds and repeated feedback.
2. **Session Fragmentation & Missing Shift-to-Work Attribution:** `shifts` stored no durable `work_id`, forcing work-activity staleness checks to approximate via agent-wide timestamps and preventing direct per-work token/cost aggregation. Channel-triggered wakes mentioning a work ID fell into `"ops"` rather than the task's `work-<id>` isolated session.
3. **Missing Mid-Flight Peer & Board Elicitation:** Removing free-form channels requires a first-class, zero-idle-cost mechanism for an executing employee to ask a colleague or the `Board` a scoped question mid-task, pause cleanly until answered, and resume in the identical `work-<id>` session without creating hub-and-spoke bottlenecks or mutual-wait deadlocks.
4. **Exception-Based Recurring Operations:** Routine scheduled operations (daily financial close, periodic compliance checks, risk audits) MUST execute quietly via `timers` without flooding the Work board with repetitive routine tickets, raising `triage` `WorkItem`s strictly on anomalies or exceptions.
5. **Closed Post-Completion Outcome & Institutional Learning Loop:** In a real company, execution completion (`done`) is distinct from observed business outcome (financial result, metric delta, executive evaluation, or incident root-cause retrospective arriving hours, days, or weeks later). Outcomes MUST attach structurally back to the originating `WorkItem`, spawn traceable follow-up works (`follows_up`), and feed `Memory Consolidation` so employees compound outcome-verified operational procedures rather than summarizing raw tool logs alone.

### 1.2 Strict Non-Goals & Preserved Core Invariants
This specification MUST NOT violate any locked architectural boundary in [SPEC.md](../../SPEC.md) or [core-os-design.md](../core-os-design.md):
- **Core Schema Simplification (`20 -> 18` Core Tables):** Core `StateStore` MUST hold exactly **18** normalized domain tables (`channels`, `channel_members`, `messages`, `work_dependencies` deleted; `work_entries` and `work_relations` introduced in a single clean cut with zero backward-compatibility shims).
- **Strict 3-SSOT Partition (`ADR-09`, `ADR-22`):** Authored documents, reports, code, and skills remain strictly inside Plane 3 `/repo` (`company/**`, `agents/<id>/**`). SQL `work_items` and `work_entries` store coordination state, concise structured remarks, receipts, and `links_json` pointers only—never duplicating Git file bodies.
- **Zero Pre-Call Financial Budget Locks (`REQ-FIN-04`):** MUST NOT add pre-call monetary lock/cap columns on `work_items`, `agents`, or `config.json`. Per-work token and spend attribution via `shifts.work_id -> usage_records` remains strictly post-hoc telemetry.
- **Zero Role-Based Authorization (`ADR-10`):** `company/access/` MUST NEVER read `agents.role`. All `work.*` authorization continues using `work:<work_id>` resource scoping and `policy_bindings`.
- **Zero Untrusted Plane 1 Execution (`ADR-03`):** Verification commands in `/repo/.sourdough/checks.json` execute strictly inside Plane 2 `sd verify`; Plane 1 persists only structured verification receipts via `work.comment(kind="verification")`.
- **Strict 3-Tier DIP (`implementation-architecture.md §2`):** Tier 1 packages (`runtime/`, `agent/`, `company/`, `external/`) remain 100% mutually disjoint behind `foundation/contracts/`.

---

## 2. Architectural Decisions (`ADR-41`..`ADR-44`)

### ADR-41: Retire Free-Form Channels & Consolidate on `18`-Table Unified `Work` Core (Supersedes `ADR-12`)
- **Objective:** Replace dual-silo free-form channel messaging with a single domain-neutral Work operating model (`work_items`, `work_entries`, `work_relations`) plus durable `shifts.work_id` attribution.
- **Forces & Rejected Alternatives:**
  - *Retaining `channels`/`messages` while discouraging use via prompt guidance* preserves schema bloat, 4 redundant `collab.*` actions, Board Client snapshot HTTP fan-out, and `#general` hijacking.
  - *Creating separate `initiatives`, `projects`, `issues`, `cycles`, and `teams` tables* increases table count, introduces deep multi-level taxonomy fragmentation, imposes artificial human sprint cadences (`cycles`) on 24/7 asynchronous agents, and conflicts with role-free authorization (`ADR-10`).
  - *Adding a separate unanchored peer mailbox table* splits work context back into `"ops"` sessions and reintroduces unowned conversation loops.
- **Decision:**
  1. Retire `channels`, `channel_members`, `messages`, `work_dependencies`, `work_items.thread_root_id`, `MessengerService`, and all 4 `collab.*` actions (`20 -> 18` tables, `27 -> 25` Core actions).
  2. Standardize `work_items.kind IN ('initiative', 'work')` with server-enforced shallow hierarchy (`parent_id` depth `<= 3`, i.e., `depth 0..2`; `initiative` permitted only as root or child of another `initiative`).
  3. Introduce `work_entries` as the first-class typed thread table directly keyed by `work_id`, and `work_relations` as the typed directed graph (`blocks`, `follows_up`, `relates_to`, `duplicates`) enforcing DFS DAG acyclicity on `blocks` and `follows_up`.
  4. Add nullable `work_id FK(work_items)` and `session_scope TEXT NOT NULL DEFAULT 'ops'` to `shifts`, populated atomically by `CompanyDispatcher` on single-work shift claims to power exact per-work cost/token telemetry and stall detection.
  5. Preserve actionable self-correcting error steering (`REQ-API-06`) when legacy callers invoke retired `collab.*` actions, returning `not_found` with a hint pointing to `work.comment`.

### ADR-42: Work-Scoped `Elicitation` (`needs_input`) & Deadlock-Free Peer/Board Queries
- **Objective:** Enable executing employees to request structured clarification or decisions from colleagues or the `Board` mid-task with `$0` waiting cost, zero hub-and-spoke CEO bottlenecks, and deterministic deadlock prevention.
- **Decision:**
  1. `work.comment(work_id=..., kind="elicitation", target_id=..., body=..., await_input=true)` atomically:
     - Rejects self-elicitation and validates `target_id` is an active employee or `board:*`.
     - Executes a **Plane 1 DFS mutual-wait cycle check** across all active `needs_input` `WorkItem`s (`assignee_id -> open elicitation target_id`), failing closed (`409 precondition_failed`) on any direct or transitive mutual-wait cycle (`A -> B -> A`).
     - Persists `work_entries(kind="elicitation", meta_json={"target_id": ..., "await_input": ..., "question_schema": ..., "resolved": false, "resolved_by_entry_id": null})`.
     - If `await_input=true`, `actor` matches `assignee_id`, and `work.status IN ('open', 'in_progress')`, transitions `work_items.status` to `needs_input` (incrementing `version`).
     - Publishes `work.input_requested` (`priority = 1`, `target_ids = (target_id,)` if active agent, else `()` for Board SSE/notification).
  2. Replying via `work.comment(work_id=..., reply_to_entry_id=<elicitation_id>, body=...)` atomically:
     - Validates single-level reply semantics on the same `work_id`.
     - Marks the target `elicitation` resolved (`resolved = true`, `resolved_by_entry_id = <reply_id>`).
     - If zero unresolved `await_input=true` elicitations remain and `work.status == "needs_input"`, restores `work.status = "in_progress"` and publishes `work.input_provided` (`target_ids = (assignee_id,)`, `priority = 0` when authored by `board:*`, else `1`).
  3. Unresolved `await_input=true` elicitations block premature transition of a `needs_input` item directly to `in_review` or `done` (`409 precondition_failed`).
  4. `HealthWatchdog` inspects open elicitations targeting retired/inactive employees (`orphaned_elicitation`) and `needs_input` items stalled past threshold (`stalled_needs_input_work`, excluding Board-targeted waits), emitting deduplicated `company.health_alert` events to `ceo` so no waiting work strands permanently.

### ADR-43: Closed Post-Completion `Outcome` Loop, `follows_up` Lineage & Outcome-Grounded `Memory Consolidation`
- **Objective:** Close the loop between execution completion (`done`), delayed real-world business outcomes, corrective follow-up work, and institutional memory crystallization.
- **Decision:**
  1. Keep execution lifecycle (`status`) strictly orthogonal to business evaluation (`outcome_status IN ('none', 'pending', 'exceeded', 'met', 'missed', 'mixed')`, `expected_outcome`, `outcome_summary`, `outcome_review_at_ns`, `completed_at_ns`) so downstream execution DAGs unblock immediately upon `done` without waiting for delayed results.
  2. When a `WorkItem` reaches `done`, stamp `completed_at_ns`. If `expected_outcome` is non-empty or `outcome_review_at_ns IS NOT NULL`, set `outcome_status = 'pending'`. If `outcome_review_at_ns IS NOT NULL`, schedule an idempotent one-shot timer (`label = "outcome-review-<work_id>"`, `payload = {"topic": "work.outcome_due", "work_id": work_id}`) targeting `assignee_id` (fallback `parent.assignee_id` -> `ceo`).
  3. Allowlist `work.outcome_due` alongside `memory.consolidation_due` in `TimerScheduler`, propagating `work_id` into top-level event payload so `Context VM` routes outcome evaluation into `work-<short_work_id>` with `loop_depth = 0`.
  4. Provide `work.record_outcome` operating on `done` or `cancelled` works: atomically inserts `work_entries(kind="outcome")`, updates `work_items.outcome_status` and `outcome_summary`, cancels any pending `outcome-review-<work_id>` timer, creates optional `follow_ups` works linked via `work_relations(relation_kind="follows_up")`, and publishes `work.outcome_recorded`.
  5. **Anti-Storm Outcome Wake Rule:** `work.outcome_recorded` wakes zero employees by default when `verdict IN ('met', 'exceeded')` and no explicit `mentions` are supplied (harvested at `$0` extra shift cost by the next `Memory Consolidation`). When `verdict IN ('missed', 'mixed')` or explicit `mentions` are provided, it wakes targeted owners to initiate corrective action.
  6. **Outcome-Grounded `Memory Consolidation`:** Extend `ConsolidationPlanner` with an atomic `last_consolidated_entry_id` cursor alongside `last_consolidated_shift_id`. When `memory.consolidation_due` fires, Plane 1 queries `work_entries(kind="outcome")` recorded since cursor for works where the employee was `assignee_id` or `reviewer_id`, stages `/tmp/consolidation_input/recent_outcomes.jsonl` alongside `recent_shifts.jsonl` (triggering consolidation even when zero new execution shifts ran if new outcomes arrived), and advances both cursors strictly after a clean `main` push succeeds.

### ADR-44: Work-Projected Executive Briefings, Exception-Based Routines & Board Client Integration
- **Objective:** Eliminate raw channel scraping in `:8080 /v1/admin/briefings`, close the Board inline-reply loop, unify Board approvals with Board elicitations, and establish exception-based recurring operations.
- **Decision:**
  1. `GET /v1/admin/briefings` projects directly from `work_entries` where `kind IN ('status_update', 'outcome', 'escalation')` scoped to Board-relevant works (`audience == 'board'`, `work_items.kind == 'initiative'`, or Board-escalated works), joined with parent work metadata and 1-level `reply_to_entry_id` replies.
  2. Board inline replies in `BriefingsWorkspace` and `CompanyWorkspace` invoke `work.comment(work_id=..., reply_to_entry_id=..., body=...)`, immediately rendering in-thread and waking the work owner at `priority = 0` (preserving `interrupt_redirect` steer option without double-waking).
  3. `Needs Decision` surfaces both Board-targeted `in_review` deliverables AND `needs_input` works carrying an open `elicitation` targeting `board:*`.
  4. `DirectCeoSheet` remains channel-free: `"Track as Company Initiative"` invokes `work.create(kind="initiative", assignee_id="ceo", reviewer_id="board:owner")`; lightweight steering invokes `POST /v1/admin/agents/ceo/steer` (`board.steer`).
  5. `POST /v1/admin/bootstrap` (`start=true`) creates an idempotent founding `Initiative` (`idempotency_key="bootstrap:kickoff:v1"`, returning `kickoff_work_id`) instead of posting a channel kickoff message.
  6. Standing operational routines run silently on `timers` (`ShiftReceipt` only) and create `status = 'triage'` `WorkItem`s strictly when anomalies or exceptions occur.

---

## 3. Exact Schema, Action, Event & Wire Contracts

### 3.1 Core Database Tables (`18` Tables)
- **Deleted (`Alembic 0004`):** `channels`, `channel_members`, `messages`, `work_dependencies`, `work_items.thread_root_id`.
- **Upgraded (`Alembic 0004`):**
  - `shifts`: add `work_id TEXT FK(work_items.work_id)` (nullable), `session_scope TEXT NOT NULL DEFAULT 'ops'`, partial index `idx_shifts_work (work_id, started_at_ns DESC) WHERE work_id IS NOT NULL`.
  - `work_items`: add `kind TEXT NOT NULL DEFAULT 'work' CHECK (kind IN ('initiative', 'work'))`, `health TEXT CHECK (health IS NULL OR health IN ('on_track', 'at_risk', 'off_track'))`, `expected_outcome TEXT NOT NULL DEFAULT ''`, `outcome_status TEXT NOT NULL DEFAULT 'none' CHECK (outcome_status IN ('none', 'pending', 'exceeded', 'met', 'missed', 'mixed'))`, `outcome_summary TEXT NOT NULL DEFAULT ''`, `outcome_review_at_ns INT64`, `completed_at_ns INT64`; widen `status CHECK` to `('triage', 'open', 'blocked', 'in_progress', 'needs_input', 'in_review', 'done', 'cancelled')`; add `idx_work_items_parent` and `idx_work_items_pending_outcome`.
- **Added (`Alembic 0004`):**
  - `work_entries`: `entry_id INT64 PK AUTOINCREMENT`, `work_id TEXT NOT NULL FK(work_items)`, `author_id TEXT NOT NULL`, `kind TEXT NOT NULL CHECK (kind IN ('comment', 'elicitation', 'status_update', 'review_feedback', 'verification', 'escalation', 'outcome'))`, `reply_to_entry_id INT64 FK(work_entries)`, `idempotency_key TEXT UNIQUE`, `body TEXT NOT NULL`, `body_hash TEXT NOT NULL DEFAULT ''`, `mentions_json TEXT NOT NULL DEFAULT '[]'`, `links_json TEXT NOT NULL DEFAULT '[]'`, `meta_json TEXT NOT NULL DEFAULT '{}'`, `shift_id TEXT FK(shifts)`, `created_at_ns INT64 NOT NULL`.
  - `work_relations`: `source_work_id TEXT NOT NULL FK(work_items)`, `target_work_id TEXT NOT NULL FK(work_items)`, `relation_kind TEXT NOT NULL CHECK (relation_kind IN ('blocks', 'follows_up', 'relates_to', 'duplicates'))`, `created_by TEXT NOT NULL`, `created_at_ns INT64 NOT NULL`, `PRIMARY KEY (source_work_id, target_work_id, relation_kind)`, `CHECK (source_work_id <> target_work_id)`.

### 3.2 `25`-Action Core Catalog (`work.*` = 6 Actions; `collab.*` Deleted)
- `work.list`: filters `kind`, `status`, `outcome_status`, `parent_id`, `assignee_id`, `reviewer_id`, `priority_max`, `concise=true`, cursor pagination.
- `work.get`: returns `WorkItem` + `parent_summary` + `children` + `blocked_by` + `blocks` (`dependents`) + `follows_up` + `followed_by` + `relates_to` + `open_elicitations` + `entries` (cursor paginated) + `execution_stats` (`shift_count`, `total_tokens`, `total_cost_minor`, `last_shift_id`).
- `work.create`: supports `kind`, `status ('open'|'triage')`, `expected_outcome`, `outcome_review_at_ns`, `blocked_by`, `follows_up`, `relates_to`, `parent_id` (depth `<= 3`).
- `work.update`: CAS `expected_version`; supports `claim`, `status`, `parent_id`, `expected_outcome`, `outcome_review_at_ns`, `add_blocked_by`, `remove_blocked_by`, `add_follows_up`, `add_relates_to`, `review_feedback` (persisted directly into `work_entries(kind='review_feedback', body_hash=...)`).
- `work.comment`: appends `comment | elicitation | status_update | verification` to `work_entries`, enforces DFS mutual-wait guard and 1-level reply validation, resolves elicitations and resumes `needs_input -> in_progress`, updates `work_items.health` on `status_update`, and emits targeted wakes with causal propagation.
- `work.record_outcome`: records `outcome` entry on `done`/`cancelled` work, updates `outcome_status`/`outcome_summary`, cancels pending `outcome-review` timer, creates optional `follow_ups` works (`follows_up` relation), and applies the anti-storm wake rule.

### 3.3 `Wake Context Snapshot` (`<= 12 KiB`) & `Context VM`
- All `work.*` events carry `payload.work_id`, routing shifts cleanly into `work-<short_work_id>`.
- `Wake Context` renders: Work header + Parent Initiative 1-line ancestry + `expected_outcome` / `outcome_summary` + relations (including 1-line prior `outcome_summary` for `follows_up`) + highlighted Open Elicitations + latest 5 typed `work_entries` + linked branch diffstat.

---

## 4. Authority Boundaries & Clean Schema Migration

- **Single Clean Migration (`0004_work_centric_os.py`):** Upgrades existing databases by migrating `work_dependencies` into `work_relations(relation_kind='blocks')`, adding `work_entries`, `work_relations`, and extended `work_items`/`shifts` columns, and dropping `work_dependencies`, `messages`, `channel_members`, `channels`, and `work_items.thread_root_id` completely with zero dual-write shims.
- **Policy Boundaries:** Founding policies and `templates/founding/team.yaml` grant `work.*` (covering all 6 `work.*` actions) with zero `collab.*` grants.

---

## 5. Normative Requirements & Acceptance Matrix (`REQ-WRK-01`..`14`)

- `REQ-WRK-01`: Core schema holds exactly `18` tables (`channels`/`channel_members`/`messages`/`work_dependencies` deleted) via clean Alembic `0004_work_centric_os`.
- `REQ-WRK-02`: Shallow `kind` (`initiative`|`work`) and `parent_id` depth `<= 3` enforced fail-closed (`422`).
- `REQ-WRK-03`: `work_relations` enforces DFS acyclicity on `blocks` and `follows_up` and emits `work.unblocked` once per resolved blocker.
- `REQ-WRK-04`: `elicitation` transitions `open`/`in_progress -> needs_input`, blocks transitive mutual-wait cycles (`409`), and resumes `needs_input -> in_progress` atomically on reply.
- `REQ-WRK-05`: `review_feedback` writes typed `work_entries` with SHA-256 `body_hash` (zero channel dependency, zero prose-prefix parsing) and triggers `max_review_rounds` / repeated-hash escalation with `work_entries(kind="escalation")`.
- `REQ-WRK-06`: Plane 2 `sd verify --work-id <id> --post-thread` posts structured `work.comment(kind="verification")` receipts.
- `REQ-WRK-07`: `work.record_outcome` atomically persists `outcome`, updates `outcome_status`/`outcome_summary`, cancels pending `outcome-review` timer, spawns `follow_ups` with `follows_up` relation, and enforces the anti-storm wake rule.
- `REQ-WRK-08`: Completing work with `outcome_review_at_ns` registers a one-shot `work.outcome_due` timer emitted with `loop_depth = 0`.
- `REQ-WRK-09`: `ConsolidationPlanner` stages post-cursor `work_entries(kind="outcome")` into `/tmp/consolidation_input/recent_outcomes.jsonl` and advances both shift and entry cursors strictly post-push.
- `REQ-WRK-10`: `shifts.work_id` persists primary work attribution for exact `work.get.execution_stats` and `HealthWatchdog` stall detection.
- `REQ-WRK-11`: `Wake Context` (`<= 12 KiB`) injects parent Initiative ancestry, hypothesis/outcome, `follows_up` context, open elicitations, latest 5 typed entries, and branch diffstat.
- `REQ-WRK-12`: Core catalog exposes `25` actions (`0` `collab.*`) with self-correcting steering hints for retired `collab.*` names.
- `REQ-WRK-13`: `GET /v1/admin/briefings` projects from `work_entries` and Board inline replies persist via `work.comment` inside the same briefing thread.
- `REQ-WRK-14`: End-to-end live autonomous rehearsal completes `Initiative -> DAG -> peer elicitation -> sd verify + SoD merge -> outcome evaluation -> follow-up -> consolidation` with zero chat channels.
