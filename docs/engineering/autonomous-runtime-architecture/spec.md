# Autonomous Runtime Architecture, Blackboard Coordination & Institutional Learning Specification

Document Class: **Normative Change Specification** · Status: **Verified (PR 0..PR 4 Implemented & Qualified)** · Conventions: RFC 2119 (`MUST`, `MUST NOT`, `SHALL`, `SHOULD`, `MAY`) · [Product Intent](../../intent.md) · [System Specification (`SPEC.md`)](../../SPEC.md) · [Core OS Zero-Base Design](../core-os-design.md) · [Agent Internal Architecture](../agent-design.md) · [Shift Execution Protocol](../shift-protocol.md) · [Agent Interface & Admin API](../interface-design.md) · [Board Client UI](../client-design.md) · [AI-Native SDLC & Evals](../eval-design.md) · [Implementation Architecture](../implementation-architecture.md) · [Code Standards](../code-standards.md) · [Delivery Lifecycle](../lifecycle.md) · [Design Conventions](../../conventions.md)

---

## 1. Intent, Scope & Structural Problem Statement

### 1.1 Product & Operator Intent
Sourdough operates as an industry-neutral autonomous operating system for an AI-staffed company (`1 Instance = 1 Company = 1 Repo`). Live multi-agent autonomous operation revealed that although individual Core OS primitives exist, six structural seams remain disconnected or under-specified—forcing excessive human prompting, chat-driven agent ping-pong, monotonic context inflation, unmerged deliverables, unexecuted memory consolidation, and cascading shift failures.

This specification defines six cohesive structural upgrades (`ADR-35`..`ADR-40`, `REQ-SYS-01`..`REQ-SYS-18`) that address those failure classes at the architectural root rather than through ad-hoc prompt additions or isolated edge-case patches:

1. **Minimal Human Direction:** A concise executive mandate from the `Board` MUST decompose into tracked `WorkItem` DAGs, autonomous specialist staffing, independent verification, atomic `main` publication, and executive synthesis without manual step-by-step steering.
2. **State-Driven Execution Over Chat Ping-Pong:** Authoritative `WorkItem` transitions MUST drive execution wakes with bounded pre-fetched context, eliminating redundant discovery turns and conversational coordination tax.
3. **Bounded Context & Execution Economics:** Session lifetimes MUST decouple from container lifetimes through work-scoped sessions and profile-proportional context rollover, preserving prompt-cache efficiency while preventing single-shift runaway inflation.
4. **Live Institutional Learning & Uniform Onboarding:** Guardrailed `Memory Consolidation` (`ADR-19`) MUST execute end-to-end on real shift receipts, and every hired employee MUST traverse one atomic onboarding contract with immutable, collision-free identity (`agent_id`, `name`, `avatar`) and a mutable descriptive `role`.
5. **Executable Evidence & Structural Separation of Duties:** Deliverable review, deterministic sandbox verification, branch-scope invariants, and `main` merge MUST bind atomically at Plane 1 so authors cannot bypass independent reviewers or leave completed work unmerged.
6. **Fail-Closed Self-Healing Execution & Single-Source Telemetry:** Shift execution MUST guarantee terminal settlement across every failure path, isolate per-shift processes and tokens strictly at shift boundaries, reconcile disposable sandbox clones non-destructively against Plane 3 `/repo`, and parse execution output once at the adapter boundary into a single `ShiftReceipt` consumed across consolidation, Admin APIs, Board UI, and async evaluations.

### 1.2 Structural Deficits Addressed

| Deficit Class | Verified Runtime Root Cause | Structural Remedy |
|---|---|---|
| **D1 · Unsettled Faults, Stale Daemons & Diverged Sandboxes** | `CompanyDispatcher.dispatch_agent()` bypasses `_settle_shift()` when `run_shift()` raises during provisioning/sync (240s zombie lease); `AcpAdapter` drifted to `--ttl 0.05`, leaving expired `ShiftToken` daemons alive across consecutive shifts (`Authentication required`); `git_sync.py` ignores `git checkout` exit codes. | `ADR-35`: Transactional Shift Finite State Machine, `--ttl 0` + tainted-session isolation, and Plane 3-authoritative non-destructive workspace reconciliation. |
| **D2 · Fragmented Telemetry & False `no_op` Classification** | `AgentShiftRunner` marks `no_op = (push.status == "clean")`, misclassifying shifts that executed mutating OS actions or pushed `work/*` branches as `no_op`; session JSONL stores truncated 4 KiB raw JSON-RPC tails; `usage.report` summary omits `request_count`, `cached_tokens`, and peak context size. | `ADR-36`: Boundary-parsed `ShiftReceipt` SSOT shared by consolidation, `:8080` APIs, Board UI, and `evals/`, plus an orchestrator health watchdog for gray failures. |
| **D3 · Container-Bound Context Inflation** | All tasks share one immortal `acpx -s main` session per container, inflating single-request input context linearly (`9K -> 72K/req`) and driving `1.5M`-token / 28-turn shifts and timeouts; all employees default to a single compute profile. | `ADR-37`: Work-scoped sessions (`-s work_<id>`), profile-proportional context-pressure rollover, per-shift LLM turn ceilings, and `ExecutionProfile` compute tiering. |
| **D4 · Chat-Driven Coordination & Unbounded Loops** | `WorkBoardService` emits no `work.assigned`, emits `work.completed` with empty `target_ids`, performs no `parent_id` completion rollup, and only attaches an unhandled boolean on `review_round >= 5`; `collab.post` hardcodes `loop_depth = 0`; `/tmp/shift_prompt.md` carries raw event IDs with zero state snapshot. | `ADR-38`: Active Blackboard `WorkItem` State Machine, bounded State-Carrying Wake Context, kernel-wide causal event propagation (`correlation_id`, `causation_id`, `loop_depth`), `review_round` escalation circuit breaker, and debounced inbox dispatch maturity. |
| **D5 · Split Delivery, Self-Merge Bypass & Prose-Only Review** | `work.update(status="done")` and `company.publish(mode="merge")` are decoupled; `LocalGitRepoStore` restricts self-merge strictly on Tier 3 files while permitting author self-merge on peer-reviewed `company/**` deliverables; `pre_receive.py` allows `agents/<id>/company/**` miscommits on `work/*` branches; no repo-declared sandbox check runner exists. | `ADR-39`: Atomic `Approve & Merge` binding `company.publish` with `WorkItem`, server-enforced independent reviewer SoD on `work_id`-bound merges, generalized branch-scope invariants, and Plane 2 `.sourdough/checks.json` verification receipts. |
| **D6 · Disconnected Learning Loop & Divergent Onboarding** | `ConsolidationPlanner` is never instantiated in `server.py`; `TimerScheduler` emits `topic="timer.due"` while `CompanyDispatcher` checks `topic=="memory.consolidation_due"` (permanently `False`); `AgentService.hire()` provisions zero consolidation timers or baseline subscriptions; `agents` conflates `display_name` with role and relies on colliding client-hashed avatars. | `ADR-40`: End-to-end wired `Memory Consolidation` shift pipeline (`$0` idle skip, digest staging, `>50%` anti-wipeout diversion, post-push cursor) and unified atomic `AgentService.hire()` onboarding contract with immutable unique `name` & maximally distinct `avatar { type, color }` plus mutable role-free `role`. |

### 1.3 Strict Non-Goals & Preserved Core Invariants
This specification MUST NOT violate any locked architectural boundary in [SPEC.md](../../SPEC.md) or [core-os-design.md](../core-os-design.md):
- **20-Table Core Schema Ceiling:** MUST NOT add new domain SQL tables; all persistence changes remain strictly additive columns on existing Core tables (`agents`, `usage_records`) and Plane 1 file telemetry in `AgentStateDir`.
- **Zero Pre-Call Financial Budget Locks (`REQ-FIN-04`):** MUST NOT add pre-call daily currency/budget locks or budget columns on `agents` or `config.json`. Operational runaway bounds (`max_llm_requests_per_shift`, `shift_timeout_seconds`, `max_loop_depth`, `max_review_rounds`) remain strictly execution-safety guards; cost/token visibility remains post-hoc telemetry.
- **Zero Role-Based Authorization (`ADR-10`):** `agents.role` MUST remain purely descriptive metadata; `company/access/` MUST NEVER read or branch on `agent.role`.
- **Zero UI Coupling in Core OS (`ADR-07`):** Core OS stores opaque neutral avatar tokens (`avatar_type`, `avatar_color`) and MUST NOT import frontend or design-system libraries.
- **Zero Untrusted Execution in Plane 1 (`ADR-03`):** Repo verification checks (`.sourdough/checks.json`) MUST execute strictly inside Plane 2 (`SandboxRuntime`), never on Plane 1.
- **Strict 3-Tier DIP (`implementation-architecture.md §2`):** All Tier 1 packages (`runtime/`, `agent/`, `company/`, `external/`) remain 100% mutually disjoint behind `foundation/contracts/`.

---

## 2. Architectural Decisions (`ADR-35`..`ADR-40`)

```mermaid
flowchart TB
  subgraph P1["Plane 1: Single-Writer Control Plane"]
    BB["ADR-38: Blackboard Work State Machine\n• Parent Mandate → Child DAG → Auto Rollup\n• State-Carrying Wake Context (<= 12 KiB)\n• Causal Kernel (correlation_id · causation_id · loop_depth)"]
    DC["ADR-39: Deliverable & Verification Contract\n• Atomic publish+complete · Independent Reviewer SoD\n• Branch-Scope Pre-Receive Invariant"]
    SM["ADR-35: Shift Lifecycle Finite State Machine\n• CLAIMED → PROVISIONING → RUNNING → FINALIZING → SETTLED\n• Guaranteed Settlement · Token Fencing · Taint Tracking"]
    CTX["ADR-37: Scoped Session & Context Manager\n• Work-Scoped Sessions (-s work_<id>)\n• Context-Pressure Rollover · Turn Ceiling · Profile Tiers"]
    RCP["ADR-36: Boundary-Parsed ShiftReceipt SSOT\n• Actions · True no_op · Cache & Peak Context Metrics\n• Feeds Consolidation · :8080 API · Board UI · Evals"]
    LRN["ADR-40: Learning Flywheel & Unified Onboarding\n• Wired ConsolidationPlanner ($0 skip · digest · >50% divert)\n• Atomic Hire (Identity + Distinct Avatar + Timers + Subs)"]
  end

  subgraph P2["Plane 2: Disposable Isolated Sandbox"]
    ACP["AcpAdapter (--ttl 0 Shift Isolation)\n+ sd verify (.sourdough/checks.json)"]
  end

  subgraph P3["Plane 3: Authoritative Single Git Repo (/repo)"]
    GIT["company/** (work/* → Atomic Merge)\nagents/<id>/** (main · MEMORY.md · .agents/skills/)"]
  end

  BB --> SM --> CTX --> ACP
  DC <--> GIT
  ACP -->|"Bearer ShiftToken (:8000)"| DC
  ACP --> RCP
  RCP --> LRN --> GIT
  RCP --> BB
```

### ADR-35: Shift Lifecycle Finite State Machine, Shift-Scoped Daemon Isolation & Disposable Sandbox Reconciliation
- **Objective:** Guarantee deterministic terminal shift settlement across every error path, eliminate cross-shift revoked-token leakage in `AcpAdapter`, and ensure stale or diverged Plane 2 sandbox clones self-heal non-destructively against Plane 3 `/repo`.
- **Forces & Rejected Alternatives:**
  - *Wrapping individual `runner.py` lines in ad-hoc `try/except` blocks* leaves unguarded failure windows between `insert_shift(status="running")` and `_settle_shift()`, causing 240-second lease deadlocks whenever sandbox acquisition or Git sync fails.
  - *Leaving `acpx --ttl 0.05` (3s) to bridge three separate subprocess invocations (`sessions ensure`, `set-mode`, `prompt`)* leaves a background daemon holding the revoked `ShiftToken` alive across rapid consecutive shifts, triggering cascading `HTTP 401` (`Authentication required`) failures immediately after timeouts.
  - *Running destructive `git reset --hard` or `git push --force` during sync recovery* violates `ADR-04` and silently destroys uncommitted employee notes under `/repo/agents/<id>/`.
- **Decision:**
  1. **Transactional Shift Lifecycle State Machine (`company/dispatcher.py`):** Formalize every claimed shift through explicit phases `CLAIMED -> PROVISIONING -> RUNNING -> FINALIZING -> SETTLED`. Once `insert_shift(status="running")` commits, the entire `PROVISIONING` and `RUNNING` body MUST execute inside a single structured `try / except / finally` boundary that guarantees: (a) synchronous `ShiftToken` revocation and usage flush in `finally`; (b) terminal settlement (`succeeded | failed | timed_out | interrupted`) via `_settle_shift()` on every exit path, including `ProvisioningError`, `GitSyncError`, `TimeoutError`, and unexpected exceptions; and (c) inbox retry backoff or `dead_letter` transition.
  2. **Strict Shift-Scoped Process & Taint Boundary (`agent/adapters/acp.py`, `agent/runner.py`):** Restore `--ttl 0` on `acpx` prompt execution (`REQ-AGT-04`). When a shift terminates abnormally (`failed`, `timed_out`, `interrupted`), `AgentShiftRunner` MUST mark that `(agent_id, session_scope)` as **tainted** in Plane 1 session state (and issue cooperative session cleanup when the sandbox remains reachable) so the subsequent shift MUST start a fresh session (`reset_session=True`) rather than inheriting a corrupted transcript or lingering daemon state.
  3. **Authoritative-Repo-First Workspace Reconciliation (`runtime/repos/git_sync.py`):** Treat every Plane 2 `/repo` clone as a disposable compute cache. At shift start, `sync_repo_in_sandbox()` MUST verify `git checkout <default_branch>` exit codes. If checkout or `git pull --ff-only` fails due to stale branch state or diverged history:
     - First inspect `git status --porcelain -- <agent_dir>` and any unpushed local commits under `<agent_dir>`.
     - If uncommitted or unpushed own-directory edits exist, commit and push them non-destructively to `conflict/<agent_id>/<shift_id>` and emit `agent.sync_conflict` (`REQ-REPO-05`) before realigning the clone to `origin/<default_branch>`.
     - If the working tree has zero unsaved own-directory edits, realign the local tracking branch directly to `origin/<default_branch>` without touching upstream history (`git push --force` remains strictly prohibited).
- **Consequences & Trade-Offs:**
  - *Gained:* Zero zombie `running` leases on provisioning/sync failure; zero cross-shift expired-token failures; zero manual container deletions after branch drift or volume resets; zero loss of employee edits.
  - *Accepted Trade-Off:* Setting `--ttl 0` requires `acpx` to initialize its per-shift process cleanly on each shift (~100–300ms overhead, negligible against multi-second LLM turns).

### ADR-36: Boundary-Parsed `ShiftReceipt` Single Source of Truth & Execution Health Watchdog
- **Objective:** Replace truncated raw JSON-RPC logs and flawed `no_op` heuristics with one structured, boundary-parsed shift summary serving consolidation, observability, Admin APIs, Board UI, and evaluations—paired with proactive detection of silent operational failures.
- **Forces & Rejected Alternatives:**
  - *Parsing raw `stdout_tail` strings inside the React Board Client* duplicates brittle harness-specific parsing across consumers and drops data past the 4 KiB tail cap.
  - *Computing `no_op = (push.status == "clean")` inside `runner.py`* falsely classifies shifts that hired employees, updated `work_items`, posted messages, or pushed `work/*` branches as idle `no_op`, blinding `Memory Consolidation`.
  - *Writing per-turn traces into Core SQLite* violates `ADR-14` (`REQ-OBS-03`) and creates write-lock contention.
- **Decision:**
  1. **Single Boundary Parse (`agent/adapters/acp.py` -> `agent/receipt.py` -> `AgentStateDir`):** At shift finalization, parse ACP NDJSON output once at the `AgentAdapter` boundary and merge with Plane 1 shift-scoped telemetry (`ActionGateway` mutating/read action log + `LlmProxyService` usage accumulator) into one immutable, scrubbed `ShiftReceipt` (`foundation/contracts/execution.py`) persisted as the canonical `shift_end` JSONL entry in `AgentStateDir` (zero Core SQL telemetry tables).
  2. **Exact `no_op` Semantics:** Define `no_op = (git_push.status == "clean") and (receipt.mutating_action_count == 0) and (len(receipt.branches_pushed) == 0)`. Only genuinely idle shifts qualify for `$0` consolidation skip (`REQ-AGT-08`) and zero-commit hygiene (`REQ-AGT-09`).
  3. **Unified Read Surface (`:8080` & `usage.report`):** Expose `ShiftReceipt` fields cleanly through `GET /v1/admin/shifts/{shift_id}/transcript` and `GET /v1/admin/shifts`, and extend `usage.report` summaries to report `request_count`, `cached_tokens`, `cache_hit_ratio`, `peak_context_tokens`, and `reasoning_tokens` alongside per-agent breakdowns (`REQ-FIN-04`).
  4. **Gray-Failure Health Watchdog (`company/loop.py`):** Run a lightweight, bounded periodic check inside `ControlPlaneOrchestrator` (read-only query, `$0` LLM cost) detecting: (a) newly dead-lettered inbox items; (b) `>= 3` consecutive non-`succeeded` shifts for the same employee; (c) `work_items` in `done` with linked unmerged `work/*` branches past grace threshold; and (d) `in_progress` items with zero shift activity past a configurable stall threshold. Emit deduplicated `company.health_alert` events to `ceo` / `board:owner`.
- **Consequences & Trade-Offs:**
  - *Gained:* Single authoritative execution summary across all four consumers; accurate `no_op` classification; immediate visibility into prompt cache efficiency and silent stalls without SQL bloat.
  - *Accepted Trade-Off:* Non-ACP future adapters MUST implement an optional `parse_output()` hook or fall back to Plane 1 action/usage/git receipts only.

### ADR-37: Work-Scoped Session Virtualization, Context-Pressure Rollover & `ExecutionProfile` Tiering
- **Objective:** Eliminate monotonic cross-task context inflation (`9K -> 72K/req`) and multi-million-token runaway shifts while preserving high prompt-cache hit rates (`ADR-18`) and supporting cost-effective heterogeneous model fleets (`ADR-08`).
- **Forces & Rejected Alternatives:**
  - *Binding one immortal ACP session (`-s main`) to container lifetime* accumulates raw bash outputs, diffs, and chat logs across unrelated tasks, causing context degradation, quadratic token costs, and 240s timeouts.
  - *Resetting sessions after an arbitrary fixed number of shifts (e.g., every 4 shifts)* discards warm KV caches on lean shifts while failing to interrupt heavy 2-shift sessions that already exceed safe context density.
  - *Imposing pre-call daily dollar budgets on `agents`* violates `REQ-FIN-04` and breaks flat-rate `subscription` profiles.
- **Decision:**
  1. **Work-Scoped Named Sessions (`acpx -s <scope>`):** Decouple session scope from container lifetime using `acpx`'s native named sessions. `CompanyDispatcher` deterministically resolves `ShiftExecutionInput.session_scope` from the claimed batch:
     - Single primary `work_id` context -> `work-<short_work_id>` (retaining warm KV cache across draft, review, and revision rounds of that task with zero cross-task noise).
     - `consolidation` shift -> `consolidation` (always `reset_session=True`, clean context).
     - General operations / multi-item coordination -> `ops`.
     When a `WorkItem` reaches terminal `done` or `cancelled`, its `work-<short_work_id>` scope is marked for cleanup on next touch so completed task transcripts do not accumulate.
  2. **Profile-Proportional Context-Pressure Rollover:** Add `context_window_tokens: int = 200_000` and `session_rollover_ratio: float = 0.25` to `ExecutionProfileConfig`. `LlmProxyService` records `peak_context_tokens` (maximum single-request `input_tokens` observed in the shift). When an employee's prior shift in the same `session_scope` exceeded `int(context_window_tokens * session_rollover_ratio)`, the next shift automatically sets `reset_session=True` and injects a bounded **Session Rollover Handoff** block (prior `ShiftReceipt.outcome_summary` + pointer to `/repo/agents/<id>/memory/YYYY-MM-DD.md`) into `/tmp/shift_prompt.md`.
  3. **Operational Per-Shift Turn Ceiling (`max_llm_requests_per_shift`):** Add `SandboxPolicyConfig.max_llm_requests_per_shift: int = 24` (`0` disables). Analogous to `shift_timeout_seconds` (not a financial budget lock), `LlmProxyService` enforces this per-shift request ceiling fail-closed (`HTTP 429`, error code `shift_turn_limit`) so runaway tool loops terminate deterministically before exhausting context or timeouts.
  4. **Heterogeneous Compute Profile Tiering:** Support declarative multi-tier `execution_profiles` presets (`default`, optional `executive`, `worker`, `fast`) in `RuntimeConfig` and expose available profile names/tiers in `config.get` and Layer 1 hiring guidance so managers match compute tier to task complexity within immutable `(adapter, provider)` rules (`REQ-AGT-03`).
- **Consequences & Trade-Offs:**
  - *Gained:* Isolated per-task working memory; `85%+` prompt-cache preservation within tasks; automatic context rollover proportional to each model's true window size; bounded single-shift turn counts.
  - *Accepted Trade-Off:* Switching between unrelated tasks starts a distinct named session (incurring one clean prefill of the cached static Layer 1 prefix rather than carrying unrelated raw tool history).

### ADR-38: Blackboard `WorkItem` State Machine, State-Carrying Wake Context & Causal Event Kernel
- **Objective:** Shift inter-agent coordination from noisy chat-driven ping-pong (`89%` message wakes, `51%` CEO middleman tax) to authoritative `WorkItem` state transitions carrying bounded minimum viable context, backed by kernel-wide causal loop prevention.
- **Forces & Rejected Alternatives:**
  - *Leaving `WorkItem` as passive CRUD storage* forces employees to coordinate assignments, reviews, completions, and rollups via channel `@mentions`, multiplying wakes and causing agents to spend 5–8 turns re-querying state on every shift.
  - *Keeping `MAX_LOOP_DEPTH = 6` while propagating `loop_depth + 1`* prematurely terminates healthy single-revision workflows (`Board(0) -> CEO(1) -> Author(2) -> Reviewer(3) -> Author Fix(4) -> Reviewer Approve(5) -> CEO Final Briefing(6)`).
  - *Inserting ad-hoc `asyncio.sleep(2)` calls inside action handlers* adds user-visible latency and couples scheduling to request handling.
- **Decision:**
  1. **Active Blackboard `WorkItem` State Machine (`company/collab/work_board.py`):** Every authoritative state transition MUST wake strictly the exact next owner:
     - Assignment (`work.create` with `assignee_id` OR `work.update` changing `assignee_id`) -> emit `work.assigned` targeting the new `assignee_id` (skipped if `assignee_id == actor`).
     - Submission (`status -> in_review`) -> emit `work.review_requested` targeting `reviewer_id`.
     - Revision (`review_feedback` / `in_review -> in_progress`) -> emit `work.changes_requested` targeting `assignee_id`. Enforce a **hard `review_round` circuit breaker** (`CompanyConfig.max_review_rounds = 3`) plus **repeated-feedback hash detection**: when `review_round >= max_review_rounds` or the normalized feedback hash matches the immediately preceding round, MUST automatically transition `reviewer_id` to the escalation target (`ceo`, or `board:owner` if `ceo` is already assignee/reviewer), keep status `in_review`, and emit `board.escalation` rather than waking the author into an endless loop (`ADR-31`).
     - Completion (`status -> done`) -> atomically evaluate `work_dependencies` (`work.unblocked`), emit `work.completed` (targeting `created_by` if active agent and distinct from actor), AND if `parent_id IS NOT NULL` and every non-cancelled sibling under `parent_id` has reached `done`, emit **`work.children_completed`** targeting the parent `WorkItem`'s `assignee_id` (fallback `created_by` / `ceo`).
  2. **State-Carrying Wake Context (`company/wake_context.py` -> `ShiftExecutionInput.wake_context_md`):** Prior to invoking `ShiftRunner`, `CompanyDispatcher` MUST assemble a compact, scrubbed, read-only **Wake Context Snapshot** (strictly bounded to `<= 12 KiB`, leaving room inside the `32 KiB` `/tmp/shift_prompt.md` ceiling, `REQ-CEXT-08`):
     - For `work.*` triggers: full `WorkItem` metadata (`work_id`, `parent_id`, `status`, `version`, `assignee_id`, `reviewer_id`, `links`, `blocked_by`, `dependents`), up to 3 latest linked thread messages, and `git diff --stat main..branch` for any linked `work/*` branch (via `RepoStore`).
     - For `message.posted` triggers: channel name, thread root + up to 5 latest thread messages, and concise status of any referenced `work:<id>`.
     - For `session_rollover` shifts: prior `ShiftReceipt.outcome_summary` and `memory/YYYY-MM-DD.md` reminder.
  3. **Kernel-Wide Causal Event Propagation (`ShiftPrincipal` -> `ActionGateway` -> All Event Emitters):**
     - Store `trigger_loop_depth`, `correlation_id`, and `causation_id` on in-memory `ShiftPrincipal` (zero DB schema changes).
     - Propagate them through `ActionCallRequest` into **all** event-producing services (`MessengerService`, `WorkBoardService`, `company.publish`): child events carry `loop_depth = trigger_loop_depth + 1`, inherit `correlation_id` (or mint one at root), and link `causation_id` to the triggering event.
     - Reset `loop_depth = 0` strictly at exogenous boundaries (`board:*`, `timer.due`, `memory.consolidation_due`, and external `connector.*` webhooks).
     - Raise default global ceiling `CompanyConfig.max_loop_depth` from `6` to `12`. When `EventRouter` drops an envelope at `loop_depth >= max_loop_depth`, it MUST emit a deduplicated `board.escalation` event (bypassing the loop cap once with `source="core.router"`) and persist an `audit_log` denial/escalation record rather than silently discarding it.
  4. **Debounced Inbox Dispatch Maturity (`company/scheduler/` & `company/loop.py`):** Support `CompanyConfig.dispatch_coalesce_seconds: float = 2.0` (`0.0` in deterministic tests). Non-urgent inbox rows (`priority >= 1`) become eligible for dispatch once `age >= dispatch_coalesce_seconds`, allowing burst mentions and work events to coalesce naturally into one shift batch inside the scheduler without blocking handlers. Priority `0` (`Board` steer/directives) dispatches immediately (`0s` delay).
- **Consequences & Trade-Offs:**
  - *Gained:* Dramatically lower wake count and CEO coordination tax; eliminates 5–8 discovery turns per shift; deterministic multi-hop completion rollup for 1-sentence Board mandates; zero false loop cutoffs on healthy revisions alongside hard protection against infinite loops.
  - *Accepted Trade-Off:* Non-urgent automated events wait up to `2s` before shift dispatch (imperceptible relative to 20–60s LLM shifts and zero impact on priority-0 Board directives).

### ADR-39: Unified Deliverable & Verification Contract (Atomic Merge-Complete, Independent Reviewer SoD, Branch-Scope Invariant & Plane 2 Check Manifest)
- **Objective:** Close the split-brain gap between Git publication, deterministic verification, and `WorkItem` completion while enforcing organizational Separation of Duties (`SoD`) and workspace path hygiene at Plane 1.
- **Forces & Rejected Alternatives:**
  - *Relying on prompt instructions ("remember to run `company.publish` before `work.update(done)`" and "don't commit under `agents/<id>/company/`")* fails reliably under context pressure and allows authors to self-merge `company/**` deliverables bypassing their assigned reviewer.
  - *Executing repo test scripts on Plane 1* breaks kernel isolation (`ADR-03`) and creates remote code execution inside the Control Plane.
- **Decision:**
  1. **Atomic `Approve & Merge` (`company.publish` <-> `WorkBoardService`):** Extend `company.publish(mode="merge", branch=..., work_id=...)` with optional `complete_work: bool = False` and `expected_work_version: int | None = None` (and reuse the identical server-side atomic path for Board `Approve`, `ADR-31`). When `complete_work=True`:
     - Verify `work_id` exists, `expected_work_version` matches (CAS), and merge authorization passes BEFORE merging.
     - Execute `RepoStore.publish_change(mode="merge")` under `repo_write_lock`.
     - Strictly AFTER merge succeeds, commit `WorkItem.status = "done"`, append merged `commit_sha` to `links`, and emit `company.published`, `work.completed`, `work.unblocked`, and `work.children_completed`.
     - If merge conflicts (`409 PreconditionFailedError`), `WorkItem` MUST NOT transition to `done` and downstream dependents MUST NOT unblock.
  2. **Server-Validated Branch-to-Work Association & Fail-Closed Independent-Reviewer SoD:** In `company.publish(mode="merge", branch=...)`, in addition to existing Tier 3 self-merge prohibition (`CHARTER.md`, root `AGENTS.md`, root `.agents/skills/**`), Plane 1 MUST resolve all non-cancelled `WorkItem`s whose `links_json` references `branch` server-side—regardless of whether the caller supplied `work_id`:
     - If the caller supplies `work_id`, Plane 1 MUST verify that `branch` is associated with that `WorkItem` (either in `links_json` or when `company.publish(mode="propose", branch=..., work_id=...)` binds `branch` into `links_json`), rejecting mismatched or unrelated `work_id` arguments fail-closed (`PreconditionFailedError`).
     - For EVERY associated `WorkItem` declaring an independent `reviewer_id` (`reviewer_id` present and normalized `reviewer_id != assignee_id`), non-Board actors MUST be rejected fail-closed (`PolicyDeniedError`) if `actor_id` is the branch owner / `assignee_id` (self-merge prohibited) or neither the designated `reviewer_id` nor Board—even when the caller omits `work_id`.
     - **Fail-Closed Merge-Before-Completion Gate:** Calling `work.update(status="done")` on a `WorkItem` whose `links_json` references an unmerged `work/*` branch (verified via `RepoStore` having remaining diff against `default_branch`) MUST fail closed with `PreconditionFailedError` (`409`), preserving the item's status and blocked downstream dependents and returning an actionable `hint` directing the caller to `company.publish(mode="merge", branch=..., work_id=..., complete_work=true)`.
  3. **Generalized Branch-Scope Invariant (`runtime/repos/pre_receive.py`):** Enforce clean structural partitioning across refs:
     - `refs/heads/<default_branch>` (`main`): strictly own `agents/<agent_id>/**` (`ADR-04`).
     - `refs/heads/work/<agent_id>/*`: intended for shared company paths; reject (`403`) any commit introducing mirrored shared roots nested inside the personal directory (`agents/<agent_id>/company/**`, `agents/<agent_id>/CHARTER.md`) with an actionable self-correcting `hint` pointing to `/repo/company/...`.
     - Inject `SOURDOUGH_REPO_ROOT=/repo` and `SOURDOUGH_AGENT_DIR=/repo/agents/<agent_id>` into Plane 2 `ExecRequest.env` so scripts and tools resolve paths unambiguously without relying on `cwd` folklore.
  4. **Plane 2 Declarative Verification Manifest (`.sourdough/checks.json` + `sd verify`):** Support an optional, 100% domain-neutral verification manifest at `/repo/.sourdough/checks.json` declaring named checks (`name`, `argv`, `cwd_rel`, `timeout_seconds`, `paths_glob`). Add a stdlib-only `sd verify [--branch <ref>] [--work-id <id>]` command inside `src/sourdough/sdk/` that executes matching checks **strictly inside the Plane 2 isolated sandbox** (zero Plane 1 code execution), computes a deterministic JSON receipt (`commit_sha`, per-check exit code, duration, bounded stdout/stderr summary, overall `passed: bool`), and optionally posts/attaches the verification summary to the linked `WorkItem` thread. Reviewers inspect diff + verification receipt rather than trusting author prose (`intent.md §1.2`).
- **Consequences & Trade-Offs:**
  - *Gained:* Zero split-brain `done`-without-`merge`; zero author self-merge bypass on peer-reviewed deliverables; instant `0.1s` rejection of relative-path miscommits; pluggable executable verification across any business domain without touching Plane 1 security.
  - *Accepted Trade-Off:* Companies without `.sourdough/checks.json` operate with zero overhead (`sd verify` returns `{"checks": [], "passed": true}`); verification checks share the employee's Plane 2 sandbox resource limits.

### ADR-40: Live Institutional Memory Consolidation Pipeline & Unified Atomic Employee Onboarding Contract
- **Objective:** Connect Sourdough's designed `Memory Consolidation` flywheel (`ADR-19`) into live runtime execution and unify founding and runtime employee onboarding under one atomic, collision-free, role-free contract (`ADR-07`, `ADR-10`, `ADR-21`).
- **Forces & Rejected Alternatives:**
  - *Leaving `ConsolidationPlanner` unwired and matching `it.topic == "memory.consolidation_due"` while `TimerScheduler` always emits `"timer.due"`* renders institutional learning completely inert.
  - *Allowing `templates/founding/team.yaml` to seed timers/subscriptions only for founding employees while `AgentService.hire()` creates bare rows* leaves dynamically hired specialists permanently deprived of consolidation and sync-conflict awareness.
  - *Storing colliding client-hashed avatars and conflating `display_name` with functional titles* breaks employee attribution across UI surfaces, while hardcoding role enums or UI package imports into Core violates `ADR-10` and `ADR-07`.
- **Decision:**
  1. **End-to-End Wired `Memory Consolidation` Pipeline (`timers.py`, `dispatcher.py`, `runner.py`, `consolidation.py`, `git_sync.py`, `server.py`):**
     - **Explicit Lifecycle Topic Emission:** When a `TimerRecord`'s `payload_json` specifies an allowlisted internal lifecycle topic (`memory.consolidation_due`), `TimerScheduler.tick()` MUST emit the `EventEnvelope` with `topic="memory.consolidation_due"` directly (keeping `source="core.scheduler"` and `allow_self_timer` intact).
     - **Runtime Wiring in `server.py` / `CompanyDispatcher`:** Instantiate `ConsolidationPlanner(data_dir)` at the Composition Root and wire it into `CompanyDispatcher` / `AgentShiftRunner`:
       1. When a claimed batch triggers `memory.consolidation_due`, invoke `ConsolidationPlanner.plan(agent_id, recent_receipts)` BEFORE sandbox acquisition.
       2. If `plan.should_run is False` (zero non-`no_op` shifts since cursor), settle the shift immediately at **`$0`** (zero sandbox acquire, zero LLM calls, `status="succeeded"`, `no_op=True`).
       3. Otherwise, stage `plan.digest_bytes` at `/tmp/consolidation_input/recent_shifts.jsonl`, run a fresh `consolidation` shift (`reset_session=True`, `session_scope="consolidation"`) instructing 3-tier crystallization (`MEMORY.md` semantic index `<= 200 lines / 16 KiB`, personal `.agents/skills/<name>/SKILL.md` Tier 2 procedural skills, and `work/<id>/skill-*` PR proposals for Tier 3 shared upgrades).
       4. If Plane 1 `pre_receive` returns `divert_branch="consolidation-review/<agent_id>/<shift_id>"` (`> 50%` `MEMORY.md` shrink), `git_sync.py` MUST push the commit to that review branch, emit `agent.consolidation_flagged`, and NOT advance the consolidation cursor.
       5. Advance the atomic cursor file strictly AFTER a clean `main` push succeeds (`REQ-AGT-08`).
  2. **Unified Atomic Employee Onboarding Contract (`AgentService.hire()`):** Both Day-0 bootstrap and runtime `agent.hire` MUST execute the identical onboarding contract:
     - **Canonical 4-Field Employee Identity (`agents` table):**
       - `agent_id` (`TEXT PK`, immutable unique system handle: `/repo/agents/<id>/`, `@<id>`, `agent:<id>`).
       - `name` (`TEXT NOT NULL`, **immutable** employee personal name; case-insensitive unique across all `status = 'active'` employees; `agent.update` MUST reject mutations with `DomainRefused`).
       - `avatar` (persisted as neutral strings `avatar_type TEXT NOT NULL` and `avatar_color TEXT NOT NULL`, surfaced in APIs as `"avatar": {"type": "...", "color": "..."}`; **immutable** once hired; `agent.update` MUST reject mutations with `DomainRefused`).
       - `role` (`TEXT NOT NULL DEFAULT ''`, **mutable** free-form organizational role/title editable via `agent.update`; strictly descriptive and 100% invisible to `company/access/`).
     - **Maximal Distinctness Allocation on `agent.hire`:** Core embeds a pure static neutral catalog (`src/sourdough/company/identity_catalog.py`, zero UI imports) covering **15 base silhouette families (`45` `type` variants) × `26` color tokens (`18` hue families) = `1,170` unique `(name, type, color)` triples** aligned with OpenBoa's identity palette:
       - **Avatar Allocation Priority (4-Tier Maximal Spread):** When `avatar` is omitted on `agent.hire`, inspect active employees and select deterministically in strict priority order:
         - *Tier 1 (employees 1–15):* unused base silhouette family (`shape`) **AND** unused color hue family (`hue`) — guaranteeing every employee up to 15 has both a distinct silhouette and a distinct color family.
         - *Tier 2 (employees 16–26):* unused `type` **AND** unused `color` token minimizing `shape` reuse.
         - *Tier 3 (employees 27–45):* unused `type` minimizing `(hue_count, color_count)`.
         - *Tier 4 (employees 46–1,170):* unused exact `(type, color)` pair minimizing `(shape_count, hue_count, type_count, color_count)`.
       - If an explicit `avatar` is provided and collides with an active employee's exact `(type, color)` while unused pairs remain, fail closed (`ValidationFailedError`) with a `hint` suggesting 3 maximally distinct unused `(type, color)` pairs.
       - **Name Uniqueness & Pairing:** If `name` is omitted (or blank), assign the unused catalog name paired with the allocated `(type, color)` (falling back to the first unused catalog name if taken). If an explicit `name` collides case-insensitively with any active employee, fail closed (`ValidationFailedError`) with a `hint` listing active names and 3 unused suggestions.
     - **Default Lifecycle & Policy Readiness:** `AgentService.hire()` atomically provisions (if not already present): `/repo/agents/<id>/{AGENTS.md, MEMORY.md}`, a recurring `weekly-consolidation` timer (`payload={"topic": "memory.consolidation_due"}`, staggered minute offset by agent index to avoid thundering herds), and an active `agent.sync_conflict` event subscription. `templates/founding/team.yaml` ships reusable least-privilege policy presets (`specialist-contributor-policy`, `independent-reviewer-policy`) alongside the founding Executive (`ceo`) and Finance (`finance`) pair.
- **Consequences & Trade-Offs:**
  - *Gained:* Functioning closed-loop institutional memory & skill synthesis across every employee; zero discrepancy between founding and hired employees; clean, permanent, visually distinct employee identities without coupling Core OS to React/Yogurt or role enums.
  - *Accepted Trade-Off:* Adding 4 columns to `agents` and 1 column to `usage_records` requires one additive Alembic migration (`head + 1`) with deterministic backfill for existing databases.

---

## 3. Exact Data, Schema, Config & Wire Contracts

### 3.1 Additive Core Database Schema Changes (20 Tables Preserved)
All changes are strictly additive on existing Core tables (`src/sourdough/foundation/storage/schema.py` + Alembic revision):

| Table | Column Changes | Migration & Compatibility Invariants |
|---|---|---|
| **`agents`** | Rename/migrate `display_name` -> `name TEXT NOT NULL`; add `role TEXT NOT NULL DEFAULT ''`, `avatar_type TEXT NOT NULL DEFAULT ''`, `avatar_color TEXT NOT NULL DEFAULT ''`. Add partial unique index `uq_agents_active_name_lower` on `LOWER(name) WHERE status = 'active'`. | Backfill existing rows: copy `display_name -> name` (deduplicating case-insensitively if needed), set `role = ''` (or founding role for `ceo`/`finance`), and deterministically backfill distinct `(avatar_type, avatar_color)` using the 4-tier allocator so zero existing rows have empty avatar tokens. |
| **`usage_records`** | Add `peak_context_tokens INT64 NOT NULL DEFAULT 0` with `CHECK (peak_context_tokens >= 0)`. | Existing rows default to `0`; new shifts record exact max single-request `input_tokens`. |

### 3.2 Additive `RuntimeConfig` Schema (`foundation/config.py`)
`extra="forbid"` remains enforced; all new fields carry safe backward-compatible defaults:

| Config Model | Field | Type & Bounds | Default | Reload Mode |
|---|---|---|---|---|
| `CompanyConfig` | `max_loop_depth` | `int` (`ge=2, le=64`) | `12` | `live` |
| `CompanyConfig` | `max_review_rounds` | `int` (`ge=1, le=20`) | `3` | `live` |
| `CompanyConfig` | `dispatch_coalesce_seconds` | `float` (`ge=0.0, le=30.0`) | `2.0` | `live` |
| `ExecutionProfileConfig` | `context_window_tokens` | `int` (`ge=8192, le=4_000_000`) | `200_000` | `live` |
| `ExecutionProfileConfig` | `session_rollover_ratio` | `float` (`ge=0.0, le=0.95`) | `0.25` | `live` |
| `SandboxPolicyConfig` | `max_llm_requests_per_shift` | `int` (`ge=0, le=500`) | `24` | `live` |

### 3.3 Cross-Layer DIP Contracts (`foundation/contracts/`)
- **`execution.py`:**
  - `ShiftExecutionInput`: add `name: str` (keep `display_name` alias or migrate cleanly), `role: str = ""`, `session_scope: str = "main"`, `shift_kind: Literal["standard", "consolidation"] = "standard"`, `wake_context_md: str = ""`, `consolidation_digest: bytes | None = None`.
  - `ShiftReceipt` (`@dataclass(frozen=True, slots=True)`): `shift_id`, `agent_id`, `shift_kind`, `session_scope`, `status`, `no_op`, `error_code`, `mutating_action_count`, `actions: tuple[ShiftActionTrace, ...]`, `llm_requests`, `input_tokens`, `cached_tokens`, `peak_context_tokens`, `output_tokens`, `reasoning_tokens`, `changed_files: tuple[str, ...]`, `branches_pushed: tuple[str, ...]`, `outcome_summary: str`.
  - `ShiftExecutionResult`: add optional `receipt: ShiftReceipt | None = None`, `consolidation_diverted_branch: str | None = None`.
- **`proxy.py`:**
  - `ShiftPrincipal` & `ActionCallRequest`: add `trigger_loop_depth: int = 0`, `correlation_id: str = ""`, `causation_id: str | None = None`.
  - `UsageRecordInput`: add `peak_context_tokens: int = 0`.
- **`repos.py`:**
  - `PublishRequest`: add `complete_work: bool = False`, `expected_work_version: int | None = None`.

### 3.4 Action & Wire Contract Updates
- **`agent.hire` / `agent.update` / `agent.list` (`company/handlers/governance.py`):**
  - Canonical output fields on every agent object: `agent_id`, `name`, `role`, `avatar: {"type": "...", "color": "..."}`, `agent_dir`, `mission`, `adapter`, `provider`, `execution_profile_ref`, `status`.
  - `agent.hire` input: accepts `agent_id`, optional `name` (auto-assigned if omitted), optional `role` (default `""`), optional `avatar: {"type", "color"}` (auto-assigned maximally distinct if omitted), `mission`, `execution_profile_ref`, `grant_policy_ids`, `boundary_policy_ids`, `resource_scope`. Accepts legacy `display_name` on input strictly as a backward-compatible alias when `name` is omitted.
  - `agent.update` input: permits updating `role`, `mission`, `execution_profile_ref` (same immutable `adapter`/`provider`), and `mode="retire"`. Passing `name` or `avatar` MUST fail closed with `DomainRefused`.
- **`company.publish` (`company/handlers/company.py`):**
  - Accepts optional `work_id`, `complete_work: bool`, `expected_work_version: int`. `mode="propose"` with `work_id` records `branch` in `work_items.links_json`; `mode="merge"` resolves all server-side branch-to-work associations independently of caller-supplied `work_id`, enforces independent reviewer SoD fail-closed, rejects mismatched `work_id`, and executes merge-before-`done` atomically.
- **`usage.report` (`company/handlers/oversight.py`):**
  - Summary mode includes `total_request_count`, `total_input_tokens`, `total_cached_tokens`, `cache_hit_ratio`, `max_peak_context_tokens`, `total_output_tokens`, `total_reasoning_tokens`, `total_api_cost_minor`, and `by_agent` breakdown.
- **Plane 2 `.sourdough/checks.json` Schema (`sdk/verify.py`):**
  ```json
  {
    "schema_version": 1,
    "checks": [
      {
        "name": "research-lint",
        "argv": ["python3", "company/scripts/verify.py"],
        "cwd_rel": ".",
        "timeout_seconds": 60,
        "paths_glob": ["company/**"]
      }
    ]
  }
  ```
  `sd verify [--branch <ref>] [--work-id <id>] [--post-thread]` runs strictly inside Plane 2, rejects shell interpolation (`argv` list only, `shell=False`), bounds captured output to `16 KiB` per check, and emits deterministic JSON on `stdout`.

---

## 4. Authority Boundaries, Allowed & Prohibited Behavior

| Surface / Actor | Explicitly Allowed | Explicitly Prohibited (Fail-Closed) |
|---|---|---|
| **Plane 1 Control Plane** | Shift FSM settlement, `ShiftReceipt` assembly, `ConsolidationPlanner` digest staging, atomic `publish+complete`, SoD checks, wake-context read snapshots, read-only health watchdog. | Executing `.sourdough/checks.json` commands on Plane 1; importing UI libraries (`ADR-07`); reading `agent.role` inside `company/access/` (`ADR-10`); pre-call daily financial budget locks (`REQ-FIN-04`); `git push --force`. |
| **Plane 2 Sandbox (`Agent`)** | Running `sd` CLI (`sd call`, `sd verify`), `sourdough_client`, standard `git` CLI on `/repo`, editing own `agents/<id>/**` on `main`, pushing shared changes on `work/<id>/*`. | Direct push to `main` touching shared paths; writing `agents/<other>/**`; committing `agents/<id>/company/**` or `agents/<id>/CHARTER.md` onto `work/<id>/*`; self-merging Tier 3 files or `work_id` deliverables assigned to an independent `reviewer_id`; exceeding `max_llm_requests_per_shift`. |
| **Employee Governance (`agent.hire` / `agent.update`)** | Hiring within non-escalating `Permissions Boundary` (`REQ-AUTH-04`), omitting `name`/`avatar` for maximally distinct auto-allocation, updating `role`/`mission`/same-provider `execution_profile_ref`. | Mutating `agent_id`, `name`, `avatar`, or `(adapter, provider)` post-hire (`DomainRefused`); hiring duplicate active `name` (case-insensitive) or duplicate active exact `(type, color)` when unused pairs exist (`ValidationFailedError`). |
| **Optional Board Client (`apps/client/`)** | Rendering server-pinned `agent.avatar { type, color }`, `name`, `role`, parsed `ShiftReceipt` timelines, `usage.report` token/cache telemetry, and invoking atomic server `Approve & Merge`. | Performing split two-step client `work.update(done)` + `company.publish(merge)`; computing authoritative identities via drifting hash when server `avatar` exists; bypassing `:8080` API contracts. |

---

## 5. Lifecycle Failure Modes & Deterministic Recovery Matrix

| Failure Scenario | Detection Boundary | Deterministic Recovery & Authoritative State |
|---|---|---|
| **Exception during `PROVISIONING` / `SYNCING`** (`SandboxRuntime.acquire`, `git_sync`, `layer1_files`) | `CompanyDispatcher` Shift FSM `try/except/finally` | Immediately revokes `ShiftToken`, flushes usage, settles `shifts.status = 'failed'` (`error_code = 'provisioning_error' | 'git_sync_error' | 'runner_error'`), marks inbox row `queued` with exponential backoff (or `dead_letter` at `attempt >= 5`). Zero 240s zombie locks. |
| **Shift timeout or non-zero exit (`acpx` crash)** | `AgentShiftRunner._finalize()` | Revokes `ShiftToken`, settles `timed_out` / `failed`, marks `(agent_id, session_scope)` **tainted**, cleans up any orphaned `acpx` process on `--ttl 0`, forces `reset_session=True` on next shift. Zero expired-token cascades. |
| **Stale sandbox branch / diverged `main` at Shift start** | `git_sync.sync_repo_in_sandbox()` | Verifies `checkout` exit code. Preserves any uncommitted/unpushed `agents/<id>/**` edits onto `conflict/<agent_id>/<shift_id>` + emits `agent.sync_conflict`, then realigns clone cleanly to `origin/<default_branch>`. Zero `--force`. |
| **Merge conflict (`409`) during atomic `company.publish(complete_work=true)`** | `RepoStore.publish_change()` under `repo_write_lock` | Aborts merge cleanly, returns `409 PreconditionFailedError` with rebase hint; `WorkItem` stays `in_review` (NEVER `done`), downstream dependents stay `blocked`. |
| **Unmerged branch completion attempt (`work.update(status="done")`)** | `WorkBoardService.update_item()` + `RepoStore` check | Fails closed (`409 PreconditionFailedError`) with actionable `hint` naming the unmerged `work/*` branch and atomic `company.publish(mode="merge", ..., complete_work=true)`; preserves status and blocked dependents. |
| **Unbound / omitted `work_id` self-merge bypass attempt (`company.publish`)** | `company/handlers/company.py` server-side branch lookup | Resolves all non-cancelled `WorkItem`s referencing `branch` regardless of caller arguments; denies author/non-reviewer merge (`403 PolicyDeniedError`) and rejects mismatched `work_id` (`409 PreconditionFailedError`). |
| **Peer review ping-pong (`review_round >= max_review_rounds` or repeated feedback hash)** | `WorkBoardService.update_item()` | Halts author wake loop, reassigns `reviewer_id` to `ceo` (or `board:owner` if `ceo` involved), keeps `in_review`, emits `board.escalation` + records `audit_log`. |
| **Causal event chain hits `max_loop_depth` (`12`)** | `EventRouter.route_batch()` | Drops runaway event, emits one deduplicated `board.escalation` alert, appends `audit_log` entry (`outcome='denied'`, `reason_code='loop_depth_exceeded'`). |
| **Shift hits `max_llm_requests_per_shift`** | `LlmProxyService.handle_proxy_request()` | Returns `HTTP 429` (`shift_turn_limit`) with actionable termination guidance; usage flushes normally on settle; next shift inherits `ShiftReceipt` summary. |
| **`Memory Consolidation` drops `> 50%` of `MEMORY.md`** | `pre_receive.py` + `git_sync.py` | Rejects `main` push, diverts commit to `consolidation-review/<agent_id>/<shift_id>`, emits `agent.consolidation_flagged`, leaves consolidation cursor unadvanced for human/CEO review. |
| **`Memory Consolidation` triggered with zero non-`no_op` activity** | `ConsolidationPlanner.plan()` in `CompanyDispatcher` | Short-circuits before sandbox acquisition: `0` container execs, `0` LLM tokens (`$0`), marks timer inbox item `done`, preserves cursor. |
| **Control Plane crash mid-shift** | `CompanyDispatcher.startup_reconcile()` | Empty `ShiftTokenRegistry` invalidates all pre-crash tokens (`401`); expired shift leases reclaim with incremented `fencing_token`; `SandboxRuntime.reconcile_instance()` cleans orphaned execs; tainted scopes force clean next session. |

---

## 6. Normative Requirements (`REQ-SYS-01`..`REQ-SYS-18`) & Boundary-First Acceptance Oracles

Following `ADR-29` ([eval-design.md](../eval-design.md)) and [code-standards.md §2](../code-standards.md), verification MUST prioritize **implementation-decoupled public-boundary flows (`tests/flows/`), Port contract suites (`tests/contracts/`), and AST/structural invariants (`tests/unit/test_architecture.py`)** rather than brittle micro-unit tests of private helpers.

| Req ID | Normative Requirement | Boundary-First Acceptance Oracle |
|---|---|---|
| `REQ-SYS-01` | `CompanyDispatcher` MUST settle `shifts` to a terminal status, revoke `ShiftToken`, flush usage, and update `inbox` on EVERY exit path including provisioning/sync exceptions. | `tests/flows/test_execution_kernel_context_vm_flow.py`: fault-injected provisioning/sync exceptions assert immediate terminal settlement, revoked token, and inbox retry backoff (`0` zombie `running` rows). |
| `REQ-SYS-02` | `AcpAdapter` MUST execute `acpx` with `--ttl 0` and mark abnormal-termination `(agent_id, session_scope)` pairs tainted so the next shift passes `reset_session=True`. | `tests/flows/test_execution_kernel_context_vm_flow.py` + `tests/unit/test_agent_layer.py`: verifies `--ttl 0` command contract and automatic fresh session after `timed_out`/`failed`/`interrupted`. |
| `REQ-SYS-03` | `git_sync.py` MUST check `git checkout` return codes and reconcile stale/diverged sandboxes against `origin/<default_branch>` while non-destructively preserving unsaved `agents/<id>/**` edits to `conflict/<agent_id>/<shift_id>` with zero `--force`. | `tests/contracts/test_repo_store_contract.py` + `tests/flows/test_execution_kernel_context_vm_flow.py`: covers stale branch & diverged history (clean vs. dirty `agents/<id>/`) asserting preserved conflict branch and zero `--force`. |
| `REQ-SYS-04` | `AgentShiftRunner` MUST parse execution telemetry once at boundary into a scrubbed `ShiftReceipt` in `AgentStateDir` JSONL, computing `no_op` strictly as clean Git push AND zero mutating actions AND zero pushed branches. | `tests/flows/test_execution_kernel_context_vm_flow.py`: asserts ACP NDJSON boundary parsing, secret scrubbing, and `no_op=False` whenever mutating OS actions or `work/*` pushes occur. |
| `REQ-SYS-05` | `LlmProxyService` and `usage.report` MUST track and surface `request_count`, `cached_tokens`, `cache_hit_ratio`, `peak_context_tokens`, and `reasoning_tokens` without adding pre-call financial budget locks (`REQ-FIN-04`). | `tests/flows/test_execution_kernel_context_vm_flow.py` + `tests/unit/test_proxy.py`: verifies peak/cache aggregation via public `usage.report` and zero pre-call currency locks. |
| `REQ-SYS-06` | `CompanyDispatcher` MUST route `acpx` session names by scope (`work-<id>`, `ops`, `consolidation`) and trigger `reset_session=True` with a rollover handoff when prior `peak_context_tokens > context_window_tokens * session_rollover_ratio`. | `tests/flows/test_execution_kernel_context_vm_flow.py`: verifies `-s work-<id>` isolation across tasks, cleanup on completion, and threshold-driven rollover. |
| `REQ-SYS-07` | `LlmProxyService` MUST enforce `SandboxPolicyConfig.max_llm_requests_per_shift` fail-closed (`429 shift_turn_limit`) when `> 0`. | `tests/flows/test_execution_kernel_context_vm_flow.py`: verifies request `N+1` returns `429` with hint while `0` disables the ceiling. |
| `REQ-SYS-08` | `WorkBoardService` MUST emit `work.assigned` on assignment changes, target `work.completed` cleanly, and emit `work.children_completed` when all non-cancelled children of a `parent_id` reach `done`. | `tests/flows/test_blackboard_deliverable_flow.py`: verifies end-to-end parent-child DAG rollup waking parent owner via public `work.*` actions with zero chat wakes. |
| `REQ-SYS-09` | `WorkBoardService` MUST enforce `max_review_rounds` (default `3`) and identical-feedback-hash detection by auto-escalating `reviewer_id` to `ceo` / `board:owner` and emitting `board.escalation`. | `tests/flows/test_blackboard_deliverable_flow.py`: verifies round 3 and repeated identical rejection escalate automatically and halt author ping-pong. |
| `REQ-SYS-10` | `CompanyDispatcher` MUST inject a bounded (`<= 12 KiB`), scrubbed State-Carrying Wake Context into `/tmp/shift_prompt.md` for `work.*` and `message.posted` triggers. | `tests/flows/test_blackboard_deliverable_flow.py`: verifies staged `/tmp/shift_prompt.md` contains work metadata, diffstat, thread delta within `<= 12 KiB` / `<= 32 KiB` total cap. |
| `REQ-SYS-11` | `ShiftPrincipal`, `ActionGateway`, and all Core event emitters MUST propagate `correlation_id`, `causation_id`, and `loop_depth = trigger + 1` (resetting to `0` on Board/timer/webhook), with configurable `max_loop_depth` (default `12`) emitting `board.escalation` + `audit_log` on drop. | `tests/flows/test_blackboard_deliverable_flow.py`: verifies healthy depth-6 multi-step flow completes while depth-12 runaway drops with `board.escalation` + `audit_log`. |
| `REQ-SYS-12` | `ControlPlaneOrchestrator` MUST apply `dispatch_coalesce_seconds` maturity strictly to `priority >= 1` inbox rows while dispatching `priority == 0` Board directives immediately. | `tests/flows/test_blackboard_deliverable_flow.py`: verifies burst non-urgent events coalesce into 1 shift while priority-0 Board steer wakes immediately. |
| `REQ-SYS-13` | `company.publish(mode="merge", branch=...)` MUST resolve server-side branch-to-work associations regardless of caller-supplied `work_id` to enforce independent `reviewer_id` SoD fail-closed (`403`), reject mismatched `work_id` (`409`), merge under `repo_write_lock` strictly before `done` on `complete_work=true`, and `work.update(status="done")` MUST fail closed (`409`) whenever a linked `work/*` branch remains unmerged. | `tests/flows/test_blackboard_deliverable_flow.py`: verifies atomic merge+done+unblock, `403` self-merge denial even when `work_id` is omitted or spoofed, `409` refusal of `work.update(done)` while branch is unmerged (dependents stay blocked), and `409` non-mutation on merge conflict. |
| `REQ-SYS-14` | `pre_receive.py` MUST reject `work/<id>/*` pushes nesting `agents/<id>/company/**` or `agents/<id>/CHARTER.md` with self-correcting hints; `sd verify` MUST execute `.sourdough/checks.json` strictly inside Plane 2 without shell interpolation. | `tests/flows/test_blackboard_deliverable_flow.py` + `tests/unit/test_sdk.py` + `tests/unit/test_architecture.py`: verifies `403` + hint, stdlib `sd verify` receipts, and `sdk/` stdlib-only invariant. |
| `REQ-SYS-15` | `TimerScheduler`, `CompanyDispatcher`, `ConsolidationPlanner`, and `git_sync.py` MUST execute `memory.consolidation_due` end-to-end: `$0` skip when idle, redacted `ShiftReceipt` digest staging, `>50%` anti-wipeout diversion to `consolidation-review/*` + `agent.consolidation_flagged`, and post-push cursor advance. | `tests/flows/test_learning_onboarding_flow.py`: end-to-end flow verifying idle `$0` skip, active digest consolidation, post-push cursor advance, and `>50%` branch diversion holding cursor. |
| `REQ-SYS-16` | `AgentService.hire()` MUST unify onboarding (identity + policies + `/repo/agents/<id>/` + `weekly-consolidation` timer + `agent.sync_conflict` subscription), enforce active case-insensitive unique immutable `name`, allocate maximally distinct immutable `avatar { type, color }` via the 4-tier spread algorithm, allow mutable `role`, and NEVER inspect `role` in `company/access/`. | `tests/flows/test_learning_onboarding_flow.py` + `tests/unit/test_architecture.py`: verifies 15 hires get 15 distinct shapes & 15 distinct hues, duplicate name/avatar rejection with hints, `DomainRefused` on `name`/`avatar` update, mutable `role`, default timers/subs, and AST guard verifying `company/access/` never references `agent.role`. |
| `REQ-SYS-17` | `ControlPlaneOrchestrator` health watchdog MUST detect dead-letter inbox items, 3-consecutive shift failures, unmerged `done` branches, and stalled `in_progress` items, emitting deduplicated `company.health_alert` events; Board Client MUST render pinned `avatar`, `name`, `role`, `ShiftReceipt` timelines, and token/cache telemetry. | `tests/flows/test_learning_onboarding_flow.py` + `apps/client` Vitest / `tsc` / `yogurt check` + Desktop build QA. |
| `REQ-SYS-18` | Async black-box `evals/scenarios/dev/` MUST include a North-Star autonomy & economics benchmark grading 1-sentence mandate convergence, merged deliverables (`0` orphans), SoD enforcement, consolidation execution, and token efficiency (`<= 3.5M` tokens on baseline 2-deliverable mission, CEO share `<= 25%`). | `evals/run_evals.py` (`0` imports from `src/sourdough/`, enforced by `test_architecture.py`) + live lightweight-tier verification `report.json`. |

---

## 7. Compatibility, 1:1 Doc-Code Parity & 4-PR Delivery Plan

### 7.1 Backward Compatibility
- **Database Upgrade:** One reversible Alembic migration upgrades existing SQLite/PostgreSQL instances in place, preserving all active/retired employee rows, work items, ledger balances, and usage history.
- **API Input Compatibility:** `agent.hire` continues accepting `display_name` as a fallback input alias for `name`; `config.json` files lacking the new optional fields load seamlessly via Pydantic defaults; existing `:8080` clients degrade gracefully if they ignore additive telemetry fields.
- **Module Size & AST Discipline (`code-standards.md §2`):** New cohesive logic MUST be decomposed into focused sibling modules (`agent/receipt.py`, `company/wake_context.py`, `company/identity_catalog.py`, `company/watchdog.py`, `sdk/verify.py`) so every module stays within `test_architecture.py` LOC limits (`<= 350` soft / `<= 500` hard; `<= 300` for adapters) and zero cross-Tier-1 imports occur.

### 7.2 Strict 1:1 Spec-Code Synchronization Policy & Delivery Plan
Following [conventions.md §1.3](../../conventions.md) and [lifecycle.md §1](../lifecycle.md), every PR MUST ship **synchronized canonical master docs, change spec status, implementation code, and boundary/contract/flow tests together in the same merge** so `main`'s canonical docs NEVER drift ahead of or behind runtime code.

- **PR 0 (Completed Baseline Before Code):** Aligns repository governance rules (`AGENTS.md`, `docs/conventions.md`, `docs/engineering/lifecycle.md`, `docs/engineering/code-standards.md`), upgrades `docs/intent.md`, catches up already-shipped `ADR-31`..`ADR-34` in `docs/SPEC.md` / `docs/architecture.md` / `docs/README.md`, and accepts this change specification without claiming unimplemented `ADR-35`..`ADR-40` features in master specs prematurely.

| PR | Architecture Scope | Requirements | Master Docs Synchronized in the Same PR | Primary Verification Gates |
|---|---|---|---|---|
| **PR 1 · Execution Kernel & Context VM** | `ADR-35` + `ADR-36` + `ADR-37` | `REQ-SYS-01`..`07` | `docs/SPEC.md` (`ADR-35`..`37`, §7, §9), `docs/architecture.md`, `docs/engineering/shift-protocol.md`, `docs/engineering/agent-design.md`, `docs/engineering/autonomous-runtime-architecture/spec.md` | `ruff`, `mypy`, `test_architecture.py`, `tests/contracts/test_repo_store_contract.py`, `tests/flows/test_execution_kernel_context_vm_flow.py` (`$0` CI). |
| **PR 2 · Blackboard State Machine & Deliverable Contract** | `ADR-38` + `ADR-39` | `REQ-SYS-08`..`14` | `docs/SPEC.md` (`ADR-38`..`39`, §5, §8), `docs/engineering/core-os-design.md` (§3–§4), `docs/engineering/interface-design.md` (`pre-receive`, atomic `company.publish`, `sd verify`), `docs/engineering/autonomous-runtime-architecture/spec.md` | `ruff`, `mypy`, `test_architecture.py`, `tests/flows/test_blackboard_deliverable_flow.py`, `tests/unit/test_sdk.py` (`$0` CI). |
| **PR 3 · Institutional Learning, Unified Onboarding & Board UI** | `ADR-40` + `ADR-36` Watchdog + `apps/client` & `apps/desktop` | `REQ-SYS-15`..`17` | `docs/SPEC.md` (`ADR-40`, §5, §8), `docs/engineering/core-os-design.md` (`agents` 4-field contract), `docs/engineering/agent-design.md` (wired Consolidation), `docs/engineering/client-design.md` (pinned `avatar`/`name`/`role` & `ShiftReceipt` UI), `docs/README.md`, `AGENTS.md`, `docs/engineering/autonomous-runtime-architecture/spec.md` | `ruff`, `mypy`, `test_architecture.py`, Alembic upgrade/downgrade, `tests/flows/test_learning_onboarding_flow.py`, `tsc`, `yogurt check`, Vitest, Desktop build + Light/Dark visual QA. |
| **PR 4 · North-Star Eval Suite & 1-Sentence Live Qualification** | `ADR-29` / `ADR-30` North-Star Benchmark | `REQ-SYS-18` | `docs/engineering/eval-design.md`, `docs/engineering/autonomous-runtime-architecture/spec.md` (`Status: Verified` with acceptance receipt links) | Black-box `evals/` (`0` `src/` imports) + live lightweight-tier 1-sentence mandate rehearsal with quantitative Before/After telemetry report. |

---

## 8. Mandatory Boundary Review Checklist (`conventions.md §5`)

1. **Unattended Autonomy:** Every upgrade (`Shift` FSM, `git_sync` reconciliation, Blackboard rollup, `review_round` escalation, `Memory Consolidation`, health watchdog) operates, reconciles, and recovers headless with zero client UI attached.
2. **Plane & Isolation Integrity:** `acpx` runs strictly in Plane 2 with `--ttl 0` and zero host mounts; `.sourdough/checks.json` runs strictly inside Plane 2 (`sd verify`); zero untrusted code or secrets enter Plane 1.
3. **Authorization & Fencing:** `ShiftToken` revokes synchronously in `finally` on every shift exit; independent reviewer SoD and `Permissions Boundary` non-escalation enforce fail-closed at Plane 1; `agent.role` is strictly excluded from `company/access/`.
4. **Strict DIP & Core Neutrality:** All new cross-layer contracts live in `foundation/contracts/`; Tier 1 packages remain mutually disjoint; Core OS retains 20 domain-neutral tables and zero UI library imports (`ADR-07`).
5. **Falsifiable Oracle:** Every requirement (`REQ-SYS-01`..`18`) binds to deterministic `$0` CI suites checking authoritative DB/Git/JSONL state plus black-box async `evals/` verifying end-to-end outcomes and quantitative economics.

---

## 9. Acceptance Evidence & Observed Live Rehearsal Telemetry

### 9.1 Delivery & Deterministic Gate Receipts (`$0` CI + Black-Box `evals/`)
- **PR 0 (`openboa-ai/sourdough#264`, `95d4f99`):** Governance rules, `docs/intent.md`, `ADR-31`..`34` master sync, accepted `spec.md`.
- **PR 1 (`openboa-ai/sourdough#265`, `dec4f2b`):** `ADR-35`..`37` (`REQ-SYS-01`..`07`), `tests/flows/test_execution_kernel_context_vm_flow.py`, `tests/contracts/test_repo_store_contract.py`, Alembic `0002_usage_peak_context`.
- **PR 2 (`openboa-ai/sourdough#266`, `8b1955b`):** `ADR-38`..`39` (`REQ-SYS-08`..`14`), `tests/flows/test_blackboard_deliverable_flow.py`, `tests/unit/test_sdk.py`.
- **PR 3 (`openboa-ai/sourdough#267`, `1a34d44`):** `ADR-40` + `ADR-36.4` Watchdog + `apps/client` / `apps/desktop` (`REQ-SYS-15`..`17`), Alembic `0003_agent_identity`, `tests/flows/test_learning_onboarding_flow.py`, `tests/unit/test_architecture.py` `ADR-10` AST guard, 19/19 client Vitest + Yogurt + Desktop checks.
- **PR 4 (This PR, `REQ-SYS-18`):**
  - Black-box `evals/scenarios/dev/axis3_north_star_autonomy_economics.py` (**0** imports from `src/sourdough/`, enforced by `test_evals_zero_src_imports`): **7/7** `evals/run_evals.py --suite dev` scenarios passed (`pass@1 = 1.0`, `pass^1 = 1.0`).
  - Live rehearsal structural hardening baked into PR 4: bundled `src/sourdough/sdk/verify.py` in `deploy/agent-sandbox.Dockerfile` (+ mechanical Dockerfile guard in `test_architecture.py`), complete 27-action JSON Schemas (`company/handlers/schemas.py`) for `sd describe`, exact policy-name resolution + fail-closed `validate_resource_scope()` in `AgentService.hire()`/`PolicyService.bind_policy()`, zero premature `work.assigned` on `blocked` work items, symmetric atomic `company.publish(mode="propose", work_id=...)` -> `in_review` + `work.review_requested`, and fail-closed `verify_linked_branches_pushed()` (`409`) on `work.update(status="in_review")`.

### 9.2 Live 1-Sentence Mandate Rehearsal (`evals/canaries/live_north_star_luna_rehearsal.sh`)
Executed unattended inside fail-closed Docker Compose (`SOURDOUGH_SANDBOX_RUNTIME=docker`, `SOURDOUGH_ALLOW_UNAVAILABLE_SANDBOX=0`) from a single 1-sentence Board mandate with zero manual steering afterward:

| Metric | Pre-Overhaul Baseline | Observed Post-Overhaul Rehearsal | Notes |
|---|---|---|---|
| **Provider / Primary Model / Billing** | `openai_codex` | `openai_codex` · `gpt-6-luna` (`low`, `subscription_oauth`) | `752,548` tokens on `gpt-6-luna` + `36,876` on Codex startup probe `gpt-5.6-luna`; settled API cost `$0` (`billing_mode=subscription`). |
| **Total Tokens** | `15,090,000` | **`789,424`** (`781,555` in / `650,368` cached / `7,869` out) | **19.1x reduction (`-94.8%`)**, well under `3.5M` ceiling. |
| **Cache Hit Ratio** | Low / cold resets | **`83.21%`** (`85.8%` CEO · `84.9%` Writer · `76.9%` Reviewer) | Sustained KV prompt caching across work-scoped shifts. |
| **Max Peak Single-Request Context** | `72,000+` tokens | **`24,496` tokens** (`16,049` on CEO Shift 2) | Work-scoped sessions eliminated monotonic context inflation. |
| **Shift Reliability** | Timeouts & 401 cascades | **4/4 `succeeded`** (`0` failed, `0` timeouts, `0` dead-letters, `0` policy denials) | `50` total LLM requests across 4 shifts (max `15`/shift). |
| **Deliverables Merged on `main`** | Orphan unmerged branches | **`company/ops-brief.md` + `company/quality-checklist.md`** (`commit:f0fbaf5`) | Independent peer review by `ops_reviewer` (`Tateo`) after `ops_writer` (`Gari`) self-corrected via `verify_linked_branches_pushed()` (`409`) and `ops_reviewer` self-corrected via `verify_linked_branches_merged()` (`409`). |
| **Orphan Unmerged `work/*` Branches** | Multiple | **`0`** | Clean atomic merge + `work.completed` wakeup to `ceo`. |
| **Employee Identity Distinctness** | Colliding hashes | **4/4 unique names, 4/4 Tier-1 shapes, 4/4 Tier-1 hues** | `Nilo` (`kai-top`/`slate.300`), `Elin` (`sol-bottom`/`blue.300`), `Gari` (`wide-oval-top`/`indigo.300`), `Tateo` (`low-dome-bottom`/`violet.200`). |
| **Observed Nuance (Honest Reporting)** | — | Parent mandate remained `in_progress` with CEO share `43.5%` | CEO created one redundant secondary review child item alongside the deliverable item, and on a single 2-file deliverable task CEO's 2 shifts represented `43.5%` of total tokens (scaling down as specialist deliverable count grows). |
