# Runtime Self-Healing, Company Event Normalization, Prebuilt Skills & Dreaming Evolution Specification

Document Class: **Normative Change Specification** · Status: **Verified (PR A #271, PR B #272 & PR C complete; live Docker + `gpt-6-luna` verified)** · Conventions: RFC 2119 (`MUST`, `MUST NOT`, `SHALL`, `SHOULD`, `MAY`) · [Product Intent](../../intent.md) · [System Specification (`SPEC.md`)](../../SPEC.md) · [Core OS Zero-Base Design](../core-os-design.md) · [Agent Internal Architecture](../agent-design.md) · [Shift Execution Protocol](../shift-protocol.md) · [Agent Interface & Admin API](../interface-design.md) · [Board Client UI](../client-design.md) · [Work-Centric Collaboration](../work-centric-collaboration/spec.md) · [Implementation Architecture](../implementation-architecture.md) · [Code Standards](../code-standards.md) · [Delivery Lifecycle](../lifecycle.md)

---

## 1. Intent, Scope & Structural Problem Statement

### 1.1 Product & Operator Intent
Live multi-agent rehearsals on the `19`-table / `25`-action Work-Centric OS (`ADR-41`..`ADR-44`, incl. `board_state`) exposed structural failure classes across execution lifecycle management, inbox batching, domain event completeness, employee onboarding, memory consolidation, and per-shift token efficiency that cannot be resolved with prompt tweaks or edge-case retries:

1. **Process & Token Lifecycle Exhaustion in Warm Sandboxes:** Passing `--ttl 0` to `acpx` configures an infinite idle queue-owner lifetime rather than immediate shutdown. Every distinct `session_scope` leaked an immortal queue-owner and harness process tree (~60 OS threads per scope), saturating `PidsLimit=256` after four scopes, crashing containers (`exit_134`), and pinning expired `ShiftToken` environments across consecutive warm shifts (`Authentication required` failures). Containers also lacked PID 1 zombie reaping (`Init: True` / `tini`), never destroyed poisoned containers (`release(..., destroy=True)`), hardcoded a `300.0s` HTTP Docker exec timeout, and had Claude/Gemini harness staging asymmetries.
2. **Mixed-Scope Inbox Batching & Consolidation Hijack:** `SqlSchedulerStore.claim_next_batch()` grouped up to `16` due rows across unrelated `work_id`s, `memory.consolidation_due`, and `board.steer`. Mixed `work_id` batches collapsed `shifts.work_id` to `NULL` and `session_scope` to `"ops"`; worse, batching `memory.consolidation_due` with normal work or steer events caused a `$0` consolidation idle-skip to mark the entire batch `done`, silently dropping `work.assigned` and `board.steer`.
3. **Incomplete Company Event Surface & Watchdog Signal Inversion:** Missing emissions on `triage -> open` (unassigned), work reopen (`done/cancelled/blocked -> open`), `remove_blocked_by`, `work.cancelled`, top-level Board `work.comment`, ledger reversals, and `agent.retire()` cleanup left work stranded. Unscoped `agent.sync_conflict` subscriptions broadcast-woke every employee while suppressing the conflicted employee; blanket self-wake filtering dropped `work.unblocked` and `work.children_completed` graph continuations; `HealthWatchdog` raised repeated false alerts on parent `in_progress` initiatives whose incomplete children were legitimately awaiting `board:*`; and `reclaim_expired_shifts()` ran only at startup rather than periodically.
4. **Bootstrap Template Loss & Missing Employee Desk / Shared Skill Architecture:** `run_bootstrap()` hired founding employees before seeding repository files, causing generic 2-line stubs to block `templates/founding/agents/**` from landing in `/repo`. Employees lacked a structured Desk directory, shared Day-0 prebuilt company skills (including Native Python Code Mode batching), and a universal non-bespoke employee cadence (`work-checkin` + `dreaming`) provisioned uniformly for every hired employee.
5. **Consolidation Self-Recursion & Truncation Defects:** `ConsolidationPlanner` failed to filter out `shift_kind == "consolidation"` shifts (breaking `$0` idle skip), dumped 4 KiB raw stdout/stderr tails per shift, truncated JSONL on raw byte offsets (corrupting UTF-8 and line 1 JSON), scanned all session files instead of newest-first, omitted `created_by` delegated outcomes and critique/denial feedback, and had no structured skill crystallization or redaction gate for private-to-shared skill promotion.
6. **`ShiftReceipt` Pollution, `Wake Context` Freeze & Turn/Token Waste:** `_extract_acp_text()` concatenated internal `agent_thought_chunk` reasoning and error strings into `outcome_summary` and missed JSON-RPC `error` objects; `wake_context.py` queried `list_work_entries(limit=25)` in ascending order (freezing after entry #25) and provided empty context on non-work wakes; and employees spent 7–14 LLM requests per simple shift re-reading `SKILL.md`, describing actions, and calling `sd` sequentially.

### 1.2 Strict Non-Goals & Preserved Core Invariants
This specification MUST NOT violate any locked architectural boundary in [SPEC.md](../../SPEC.md) or [core-os-design.md](../core-os-design.md):
- **Locked `19`-Table Schema & `25`-Action Core Catalog:** Core `StateStore` MUST remain at **19** normalized domain tables (18 `ADR-41` tables + `board_state`) and **25** Core actions (`REQ-WRK-01`, `REQ-WRK-12`, `REQ-REF-15`).
- **Pure Cron `TimerScheduler` (Zero DB-Peeking Heuristics):** `TimerScheduler` MUST remain pure cron/interval infrastructure and MUST NOT query `work_items`, `triage`, or `CHARTER.md` to decide whether to fire timers. Proactive judgment belongs strictly to the waking employee guided by shared skills and Desk instructions.
- **Zero Bespoke Role-Hardcoded Founding Timers:** Founding templates MUST NOT hardcode role-specific review/reconciliation schedules. Every employee receives the universal 2-rhythm baseline (`work-checkin` + `dreaming`) at `AgentService.hire()` and self-manages domain-specific schedules via `timer.set`.
- **Zero Pre-Call Financial Budget Locks (`REQ-FIN-04`):** Retain post-hoc telemetry only.
- **Strict 3-Tier DIP (`implementation-architecture.md §2`):** Tier 1 packages (`runtime/`, `agent/`, `company/`, `external/`) remain mutually disjoint behind `foundation/contracts/` with `<= 500` LOC (`<= 300` LOC for adapters/runtime).

---

## 2. Architectural Decisions (`ADR-45`..`ADR-49`)

### ADR-45: Self-Healing Execution Kernel, Bounded ACP Lifecycle (`--ttl 2`), Harness Parity & Clean `ShiftReceipt` Parsing
- **Objective:** Eliminate thread/zombie exhaustion, stale `ShiftToken` warm-resume failures, poisoned container reuse, silent git safety-net leaks, and polluted `ShiftReceipt` summaries.
- **Decision:**
  1. **Bounded ACP Owner Lifecycle (`--ttl 2` + Graceful Drain):** `AcpAdapter` MUST invoke `acpx` with `--ttl 2` (2-second idle shutdown) instead of `--ttl 0` (`keep alive forever`). Before releasing a healthy warm container for reuse, `AgentShiftRunner` executes an optional adapter drain check waiting briefly (`<= 3.0s`) for `~/.acpx/queues/` lock/socket files to clear so `__queue-owner` flushes its session lifecycle snapshot cleanly and never carries a revoked `ShiftToken` into the next shift.
  2. **Three-Harness Parity (Vendor-Neutral `/repo`):**
     - `openai_codex`: `/home/agent/.codex/AGENTS.md` + `config.toml` (`[memories] enabled = false`), `INITIAL_AGENT_MODE=agent-full-access` (so both fresh and warm-resumed sessions avoid nested bubblewrap/Guardian calls inside the already-isolated container), native `.agents/skills/` discovery.
     - `anthropic_claude`: `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1`, Layer 1 passed via `--append-system-prompt` (removing unused `/tmp/sourdough/system.md`), and prepare-phase untracked symlinks `/repo/.claude/skills -> /repo/.agents/skills` + `/repo/<agent_dir>/.claude/skills -> .agents/skills` excluded via `/repo/.git/info/exclude` (zero Git dirtiness).
     - `google_gemini`: `/home/agent/.gemini/settings.json` configures `"context": {"fileName": ["GEMINI.md", "AGENTS.md"]}` so both Layer 1 `GEMINI.md` and `/repo` `AGENTS.md` load cleanly.
  3. **Zombie-Free & Self-Healing Sandbox Runtime:**
     - `DockerSandboxRuntime` and `HttpDockerClient` MUST create containers with `Init: True`, bundle `tini` in `deploy/agent-sandbox.Dockerfile`, set `/home/agent` tmpfs to `512m` (capped by `disk_mb`), and include `disk_mb` in `_compute_policy_sha()`.
     - `_HttpDockerApi` MUST derive per-exec HTTP read timeout dynamically from `exec_req.timeout_seconds + 30.0` rather than a hardcoded `300.0s`.
     - `AgentShiftRunner` MUST call `sandbox.release(handle, destroy=True)` on fatal container failures (`timed_out`, `exit_134`, `exit_137`, `exit_139`, prepare failure, or unhandled sync/stage exceptions) and MUST record a tainted `shift_end` `SessionRecord` even when `_pull_repo()` or staging raises an exception.
     - `ControlPlaneOrchestrator` MUST periodically invoke `reclaim_expired_shifts()` (every 30s) and enforce `SandboxResourceLimits.idle_timeout_seconds` via an injected `sweep_idle_sandboxes` callback so idle warm containers are reclaimed cleanly.
  4. **Git Safety-Net Integrity:** `git_reconcile.py` removes stale `.git/index.lock` before reconciliation; both `preserve_own_edits_if_dirty()` and `commit_and_push_safety_net()` scope `git commit` strictly with `-- <agent_dir>` so unrelated staged shared paths can never leak into personal commits; `_divert_branch()` checks `git push` exit status fail-closed.
  5. **Clean `ShiftReceipt` Boundary Parsing (`agent/receipt.py`):** `_extract_acp_text()` MUST filter ACP `params.update` frames strictly to `sessionUpdate == "agent_message_chunk"` (excluding `agent_thought_chunk`, `tool_call`, `tool_call_update`, and error frames), support both dict and list content blocks, and separate turns cleanly. `_extract_acp_error()` MUST set `saw_system_error = True` on JSON-RPC `error` objects as well as `type == "systemError"`.

### ADR-46: Unified Company Event Contract, Scope-Partitioned Inbox Batching & Pure Cron Universal 2-Rhythm Model
- **Objective:** Prevent mixed-scope batch corruption/data loss, close every Work/Org event blind spot, keep `TimerScheduler` 100% pure cron, and give every employee universal baseline rhythms.
- **Decision:**
  1. **Scope-Partitioned `claim_next_batch()`:** `SqlSchedulerStore.claim_next_batch()` MUST partition due inbox rows by the highest-priority anchor row's bucket: `("consolidation", None)` | `("work", work_id)` | `("ops", None)`. Consolidation triggers NEVER mix with normal work or `board.steer` events; distinct `work_id` events NEVER collapse into `"ops"` or clear `shifts.work_id`.
  2. **Unified Company Event Emissions:**
     - Emit `work.ready_unassigned` to `("ceo",)` when a `triage` item is accepted to `open` without an assignee or an unassigned `open` item is created.
     - Emit `work.assigned` when reopening (`done`/`cancelled`/`blocked` -> `open`) an assigned item.
     - Emit `work.unblocked` on `remove_blocked_by` when all remaining blockers are `done`, and allow graph self-continuation (`actor_id="system"`, preserving `loop_depth`) on `work.unblocked` and `work.children_completed`.
     - Emit `work.cancelled` on cancellation: cancel pending `outcome-review-*` timers, evaluate parent `work.children_completed` rollup across remaining non-cancelled siblings, and notify owners of dependent works blocked by the cancelled work.
     - Emit `work.commented` to `(assignee_id or "ceo",)` on Board-authored top-level work comments without requiring `@mention`.
     - Scope `agent.sync_conflict` subscriptions with `resource_filter=f"agent:{agent_id}"` and emit with `actor_id="system"`, `target_ids=(agent_id, "ceo")` to eliminate company-wide broadcast storms.
     - Emit `ledger.posted` consistently for both `post` and `reverse` modes.
     - On `agent.retire()`, cancel active timers and queued inbox items for the retired employee, destroy any warm sandbox via injected callback, and alert `ceo` with any orphaned open/in-progress works.
  3. **Pure Cron `TimerScheduler` + Universal 2-Rhythm Employee Baseline:**
     - `TimerScheduler` stays strictly pure cron/interval (zero DB inspection of work backlog), adding only an active-agent guard (skipping non-active agents) and preserving `fire_count` on cancel.
     - `AgentService.hire()` automatically provisions two staggered universal rhythms for **every** employee (founding and autonomous hires alike): `work-checkin` (recurring staggered `timer.due`) and `dreaming` (recurring staggered daily `memory.consolidation_due`). Role-specific schedules are removed from `templates/founding/team.yaml`; employees manage domain-specific routines autonomously via `timer.set`.
     - `HealthWatchdog` excludes `in_progress` parent items whose incomplete children all legitimately await `board:*` and excludes `interrupted` shifts from consecutive failure streaks.

### ADR-47: Structured Employee Desk Layout, Prebuilt Company Shared Skills & Bootstrap/Pre-Receive Integrity
- **Objective:** Establish a consistent open-harness Desk structure for every employee, deliver Day-0 prebuilt shared company skills, and fix bootstrap template shadowing.
- **Decision:**
  1. **Standard `/repo` & Employee Desk Layout:**
     - Company shared Tier 3 paths: `CHARTER.md`, `AGENTS.md`, `.sourdough/checks.json`, `.agents/skills/<name>/SKILL.md` (with optional `references/` or `scripts/`).
     - Per-employee Desk (`/repo/agents/<id>/`): `AGENTS.md` (`<= 200L / 16 KiB`), `MEMORY.md` (`<= 200L / 16 KiB`), `memory/daily/`, `memory/topics/`, `state/progress.json`, `.agents/skills/`.
  2. **Four Prebuilt Day-0 Company Shared Skills (`templates/founding/.agents/skills/`):**
     - `code-mode-batching` (with `references/recipes.py` demonstrating 1-turn `sourdough_client` batching)
     - `work-execution-protocol` (shallow DAGs, peer elicitation, `sd verify`, SoD merge, outcome evaluation)
     - `proactive-operations` (advancing parallel unblocked work when blocked on Board input, triage discipline, `CHARTER.md` alignment, self-managed `timer.set`)
     - `financial-reconciliation` (integer micro-dollar accounting, 3-bucket reconciliation, reversal-only corrections)
  3. **Bootstrap Ordering & Pre-Receive Hardening:**
     - `run_bootstrap()` seeds repository template files before or atomically with founding employee provisioning so template `AGENTS.md`, `MEMORY.md`, `.agents/skills/**`, and `.sourdough/checks.json` are never shadowed by generic stubs.
     - `pre_receive.py` adds `.sourdough/` to `TIER3_PREFIXES` and enforces the `200L / 16 KiB` size cap on `agents/<id>/{AGENTS.md, MEMORY.md}` across both `main` and `work/*` branches.

### ADR-48: 3-Stage Dreaming Engine, Contrastive Learning Signals & Private-to-Shared Skill Promotion Gate
- **Objective:** Repair all six `consolidation.py` defects and elevate memory consolidation into an outcome-grounded 3-Stage Dreaming and technical skill growth flywheel.
- **Decision:**
  1. **Six Structural Fixes:**
     - Exclude `shift_kind == "consolidation"` records from activity detection and shift digests so `$0` idle skip works deterministically without self-recursion.
     - Drop raw 4 KiB `stdout_tail`/`stderr_tail` from consolidation digests; serialize only compact structured `ShiftReceipt` fields.
     - Replace raw byte-tail slicing (`raw[-MAX:]`) with line-aligned newest-first JSONL accumulation preserving valid UTF-8 and valid JSON on line 1.
     - Scan `sessions/` files newest-first in `JsonlSessionStore.read_recent()` and stop once `limit` records are collected.
     - Broaden learning inputs: include `created_by` delegated outcomes in `recent_outcomes.jsonl` and stage `/tmp/consolidation_input/recent_feedback.jsonl` (`<= 12 KiB`) containing recent `review_feedback`, `escalation`, `verification` failures, and denied `audit_log` records.
     - Record a diversion marker when a dreaming shift diverts to `consolidation-review/*` and suppress redundant re-runs until new non-consolidation activity arrives or review clears.
  2. **Activity Threshold & 3-Stage Technical Growth:**
     - Daily staggered `dreaming` checks execute at `$0` idle skip unless activity thresholds are met (`>= 3` substantive shifts, `>= 1` outcome, or `>= 2` feedback/critique events, or explicit force).
     - Stage 1: Contrastive `ADD / PATCH / DEPRECATE` updates to `MEMORY.md` and `memory/topics/`.
     - Stage 2: Crystallize repeatable verified procedures into `agents/<id>/.agents/skills/<name>/SKILL.md` with mandatory `negative_triggers`.
     - Stage 3: Promote cross-role verified skills via `work/<id>/skill-*` PR + independent SoD merge into `/repo/.agents/skills/<name>/SKILL.md`.
  3. **Private-to-Shared Redaction Gate (`pre_receive.py`):** Reject (`403`) any branch touching `.agents/skills/**` that embeds hardcoded private desk paths (`/repo/agents/<id>/`), credential patterns, or prompt-override strings.

### ADR-49: Agent Turn/Token Economics, Self-Contained Wake Context Hydration & Board Client Observability Parity
- **Objective:** Cut routine shift turn/token overhead by >50% and close visual observability discrepancies in the Board Client.
- **Decision:**
  1. **KV-Frozen Layer 1 Cheat-Sheet (`agent/state_dir.py`):** Embed a concise (~250-token) 7-action signature cheat-sheet (`work.list`, `work.get`, `work.create`, `work.update`, `work.comment`, `work.record_outcome`, `company.publish`) and four execution-efficiency rules (no redundant `work.get`, response JSON is receipt, batch 2+ calls via `sourdough_client`, advance parallel work before `NO_OP`).
  2. **Self-Contained `Wake Context` + `Company Actionable Radar` + `MEMORY.md` Hydration (`wake_context.py`, `stores_work.py`):**
     - Fix the 25-entry freeze by querying `list_recent_work_entries(work_id, limit=8)` in `entry_id DESC` order and reversing chronologically.
     - Include `children_summary`, `due_at_ns`, `outcome_review_at_ns`, open elicitation `entry_id`s, and `<= 1.5 KiB` description.
     - Inject a 5-line `Company Actionable Radar` (`<= 1 KiB`) on every wake (including `timer.due`, `health_alert`, `board.steer`) and hydrate up to `<= 2 KiB` of `/repo/agents/<id>/MEMORY.md` on fresh sessions.
  3. **Adaptive `--max-turns` & Optional `dreaming_profile_ref`:** Wire `acpx --max-turns <N>` per event class (`work.input_requested`/`work.triaged_in`: `8`, `memory.consolidation_due`: `14`, general `work.*`/`timer.due`: `20`, configurable in `SandboxPolicyConfig`) and allow an optional `CompanyConfig.dreaming_profile_ref` (same `(adapter, provider)`) for lightweight dreaming shifts.
  4. **Board Client Observability Parity (`apps/client/`):** Unify top-bar `awaiting decision` count (`in_review + board_elicitation`), apply truncation/basename formatting to employee card path chips, and display active work title/scope on `Working` employee cards.

---

## 3. Normative Requirements & Acceptance Matrix (`REQ-EVL-01`..`18`)

- `REQ-EVL-01` (**PR A**): `AcpAdapter` uses `--ttl 2`, drains idle queue owners before warm container reuse, configures Gemini `["GEMINI.md", "AGENTS.md"]`, and provisions untracked `.claude/skills` symlinks excluded via `.git/info/exclude`.
- `REQ-EVL-02` (**PR A**): `DockerSandboxRuntime` & `HttpDockerClient` enable `Init: True`, dynamic HTTP exec timeout (`timeout_seconds + 30.0`), `512m` `/home/agent` tmpfs, `disk_mb` in `policy_sha`, and `tini` in `deploy/agent-sandbox.Dockerfile`.
- `REQ-EVL-03` (**PR A**): `AgentShiftRunner` calls `release(handle, destroy=True)` on fatal failures (`timed_out`, `exit_134/137/139`, prepare failure, unhandled exceptions) and always writes a tainted `shift_end` JSONL record.
- `REQ-EVL-04` (**PR A**): `git_reconcile.py` clears stale `.git/index.lock`; `git_sync.py` & `git_reconcile.py` scope commits with `-- <agent_dir>` and fail-closed on `_divert_branch` push failure.
- `REQ-EVL-05` (**PR A**): `parse_acp_ndjson()` filters `params.update` strictly to `agent_message_chunk` (excluding thoughts/tools/errors), supports list content blocks, and flags JSON-RPC `error` objects via `saw_system_error=True`.
- `REQ-EVL-06` (**PR A**): `SqlSchedulerStore.claim_next_batch()` partitions due items strictly by `("consolidation", None)` | `("work", work_id)` | `("ops", None)`, preventing consolidation idle-skip data loss and cross-work scope collapse.
- `REQ-EVL-07` (**PR A**): `ControlPlaneOrchestrator` periodically runs `reclaim_expired_shifts()` and reclaims warm sandboxes idle beyond `idle_timeout_seconds`.
- `REQ-EVL-08` (**PR B**): Complete company event contract (`work.ready_unassigned`, reopen `work.assigned`, `remove_blocked_by` unblock, graph self-continuation on `work.unblocked`/`children_completed`, `work.cancelled` cleanup/notification, Board top-level `work.commented`, scoped `agent.sync_conflict`, reversal `ledger.posted`, `agent.retire()` cleanup).
- `REQ-EVL-09` (**PR B**): `TimerScheduler` stays 100% pure cron/interval (zero DB work-backlog inspection) with active-agent guard and `fire_count` preservation on cancel; `HealthWatchdog` eliminates Board-wait parent false alerts and `interrupted` failure streak miscounts.
- `REQ-EVL-10` (**PR B**): `run_bootstrap()` preserves all founding `AGENTS.md`, `MEMORY.md`, `.sourdough/checks.json`, and 4 prebuilt `.agents/skills/` files without stub shadowing.
- `REQ-EVL-11` (**PR B**): `AgentService.hire()` provisions the full Desk layout and universal 2-rhythm baseline (`work-checkin` + `dreaming`) for every employee; founding `team.yaml` contains zero role-hardcoded timers.
- `REQ-EVL-12` (**PR B**): `pre_receive.py` protects `.sourdough/` as Tier 3, enforces `200L/16KiB` desk caps on `work/*`, and enforces the Private-to-Shared Redaction Gate on `.agents/skills/**`.
- `REQ-EVL-13` (**PR B**): `ConsolidationPlanner` excludes consolidation shifts from activity/digests (`$0` idle skip without self-loop), omits 4 KiB raw tails, uses line-aligned JSONL trimming, scans newest-first, ingests `created_by` outcomes + `recent_feedback.jsonl`, suppresses re-run on diversion, and implements 3-Stage Dreaming guidance.
- `REQ-EVL-14` (**PR C**): Layer 1 prompt embeds the ~250-token 7-action cheat-sheet and 4 execution-efficiency rules.
- `REQ-EVL-15` (**PR C**): `Wake Context` reads latest 8 entries in `DESC` order (zero 25-entry freeze), includes children/deadlines/elicitations, injects the 5-line `Company Actionable Radar` on all wakes, and hydrates bounded `MEMORY.md` on fresh sessions.
- `REQ-EVL-16` (**PR C**): `AcpAdapter` applies event-class `--max-turns` and `CompanyDispatcher` supports optional `dreaming_profile_ref`.
- `REQ-EVL-17` (**PR C**): Board Client matches top-bar/right-pane awaiting-decision counts, truncates long path chips cleanly, and displays active work title/scope on `Working` cards.
- `REQ-EVL-18` (**PR C**): Live Docker + `gpt-6-luna` closed-loop verification confirms `0` `Authentication required` warm-resume errors, `< 30` container threads & `0` zombies across multi-scope runs, proactive parallel work progression on `work-checkin`, `>= 50%` turn/token reduction, and end-to-end 3-Stage Dreaming skill creation/promotion.
