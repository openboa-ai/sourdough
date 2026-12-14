# AI-Native Company Operating Model

This document defines Sourdough's unique **0→1 Company OS layer** (`company/`)—stripped to the irreducible atomic elements that turn human purpose into compounding real-world value without copying human-office theater or slicing agents into rigid cogs (`WHITEPAPER.md` §1–§2, `TASTE.md` §II).

Sourdough models strictly **five organizational concepts**—nothing more:
1. **`Company` & `Charter` (`COMPANY.md`)** — Durable institutional purpose, strategy, and standing checks (`.sourdough/**`).
2. **`Members` (`owner | operator | viewer`)** — Sovereign human purpose, values, hard risk boundaries, and asynchronous taste-anchor calibration.
3. **`Agents`** — Persistent living AI owners carrying execution, verification, operational taste, and self-improvement through isolated child `Sessions` and single-owner child `Tasks`.
4. **`Tasks` & `Artifacts`** — Hierarchical, single-owner work producing verifiable outputs (`artifact_refs: [{ path | blob_id, title, kind }]` declared on `task_complete` and persisted inside `tasks.merge_receipt_json`—covering founder work, delegated work, peer reviews, and trigger-spawned recurring/learning runs).
5. **Boundaries, Merge Gate & OS Monitoring** — Hard `Policy` & `Budget`, deterministic server `Merge Gate`, deterministic `$0`-LLM OS monitoring, 4-stop `Proposals`, and reality `Findings` ([`orchestration.md`](orchestration.md)).

---

## 1. `Company`, `Charter` (`COMPANY.md`) & Standing Checks (`.sourdough/**`)

Every `Company` is a physically isolated Sovereign Node ([`platform/sovereignty.md`](../platform/sovereignty.md)) anchored by concise Markdown and deterministic checks at the root of its Git `Workspace`:

- **What Belongs in `COMPANY.md` (`Charter`):**
  1. **Purpose & Thesis:** Why this company exists and what asymmetric outcome it pursues.
  2. **Current Strategic Priorities:** What matters now and what explicit non-goals must be rejected.
  3. **Risk Posture & Standing Constraints:** High-level judgment principles complementing hard server-side `Policy` ceilings.
  4. **Objective Definition of Truth:** How this company measures real-world progress.
  5. **Operational Taste & Quality Bar:** Concrete decision heuristics, aesthetic/product trade-off preferences, and quality standards anchoring autonomous agent judgment across 99% human absence.
- **Standing Merge Gate Checks (`.sourdough/checks.json` & `.sourdough/**`):** Declares the company's domain-independent deterministic verification commands (`name`, explicit `argv: list[str]`, `cwd`, `timeout_seconds`, optional `path_globs`) and optional check helper scripts—always read and executed strictly from **pinned `main`** during `Merge Gate` ([`orchestration.md`](orchestration.md#3-deterministic-merge-gate-organic-verification--1-click-undo)).
- **Ownership Law:** Only human `owners` may edit `COMPANY.md` and `.sourdough/**` directly via `PUT`/`DELETE /workspace/file` (`expected_head_sha` CAS + signed step-up + `Audit`). `Agents` read `COMPANY.md` from pinned `main` on every `standard`/`read_only` `Session`, may challenge assumptions via **`Findings`**, and may propose edits strictly through an **`owner` `Proposal` (`authority_expansion`, `gated_merge`)**.

---

## 2. Human `Members` & Orthogonal Roles

Humans own final purpose, values, irreversible risk boundaries, and accountability—never serving as manual ticket dispatchers or reading-tax bottlenecks:

| `Member` Role | Authority Scope | Explicit Boundary |
|---|---|---|
| **`owner`** | Full institutional accountability: edit `COMPANY.md`, `.sourdough/**`, `skills/**`, `Policy` & `Budget`, `Connectors`, `Secrets`, `Members`, `Devices`, `Relay`, and `Agents`; rotate offline Owner Recovery Key; resolve all 4 Human Stops (`Proposals`, including `financial_threshold`, `authority_expansion`, `strategic_choice`, and `owner`-scoped deadlocks); reconcile `unknown` `financial` actions; revert any commit via `[Undo]` or `POST /workspace/restore`; activate or resume `Company Pause`; export/import and delete `Company`. | At least one active `owner` with an unrevoked `Device` MUST remain on every non-deleted `Company` (`409 Conflict` inside `BEGIN IMMEDIATE`). All privilege-elevating `owner` control-plane mutations defined canonically in [`security/identity-and-secrets.md`](../security/identity-and-secrets.md#1-sovereign-ed25519-device-authentication-host-bootstrap--signed-step-up) require a fresh signed interactive step-up challenge. |
| **`operator`** | Operational partner: create, prioritize, steer, cancel, or `[Undo]` non-governance `Tasks` (including autonomous `Agent` learning `Tasks` modifying memory & domain `skills/**`); manage and manually fire operational `Triggers` (cannot weaken `owner` `learning_bounds` or delete built-in learning triggers); review/promote `Findings`; reconcile `unknown` non-financial `External Actions`; activate `Company Pause`; resolve `operator`-scoped `Proposals` (`proposals.required_role = 'operator'`); manage own personal `Devices` & self-device pairing invites. | Cannot modify `Charter` (`COMPANY.md`), `.sourdough/**`, `Policy` & `Budget`, `Connectors`, `Secrets`, `Members`, `Relay`, or `Agents`; cannot `[Undo]` commits that touched governance paths (`COMPANY.md`, `.sourdough/**` -> `403 Forbidden`) or call `POST /workspace/restore`; cannot resolve `owner`-required `Proposals` or reconcile `financial` `unknown` actions; cannot resume `Company Pause`. |
| **`viewer`** | Complete read-only visibility across `Charter`, `Briefing`, `Tasks`, `Sessions`, `Artifacts`, `Findings`, `Proposals`, `Audit`, and honest spend/outcome metrics—plus self-only watermark & personal device lifecycle (`POST /briefing/ack`, `POST /pairing-invites` strictly for own `member_id`, `DELETE /pairing-invites/{own}`, and `DELETE /devices/{own}`). | Zero company-state write, approval, team-invite, or `/secrets` metadata read authority anywhere. |

---

## 3. Minimal-Topology Persistent `Agents` (Organisms, Not Human-Org-Chart Cogs)

Sourdough rejects both fake corporate roleplay (virtual office avatars, agent chatrooms) AND rigid multi-agent relay chains that split one sequential problem across multiple job-role cogs (degrading reasoning quality through handoff distortion and coordination noise). An `Agent` is a **persistent living unit of institutional ownership** refined through its `Memory`, `Skills`, `Policy`, and verified outcomes:

The agent chooses how to investigate, divide and integrate work within its authority. An isolated child session can contribute a second view under the same task. Work that needs its own branch, completion and recovery can be a separate task, even with the same agent as owner. An independent approval still requires a distinct authorized reviewer.

- **Default-Minimal Topology (Add Agents Strictly for Structural Need):** A single strong `Agent` owns a cohesive sequential workflow end-to-end, using isolated parallel child `Sessions` (`read_only` / `workspace_blind`) for parallel research, file production and verification. Add distinct persistent `Agents` strictly for **three structural reasons**:
  1. **Privilege & Blast-Radius Separation (`WHITEPAPER.md` Law #2):** Isolating high-impact write or financial `Connectors` from untrusted inbound/research workloads,
  2. **Adversarial Independence (`Generator != Verifier`, `WHITEPAPER.md` Law #1):** Enabling distinct non-author peer review (`workspace_attest`) and independent challenge,
  3. **Bounded Ownership & Quota Isolation:** Separating working context (`agents/<slug>/memory.md`), `model_preference`/`sandbox_image`, explicit workspace path ownership (`writable_path_globs`), and individual resource quotas so multi-agent fleets never starve or trample one another.
- **Zero Shadow Agents:** Only a human `owner` may create, pause, or retire persistent `Agents` (preventing uncontrolled agent proliferation); agents delegate via `Tasks`/`Sessions` and may recommend roster additions or retirements via evidence-backed `Findings`.
- **Durable Identity, Quotas & Default Learning `Trigger`:** Immutable `agent_id` (`agt_<uuidv7>`), **immutable `slug`** (guarantees stable `agents/<slug>/memory.md` ownership), editable display `name`, `role_summary`, `model_preference`, optional pinned `sandbox_image`, and least-privilege `policy_json` (optionally narrowing `daily_operating_budget_micros`, `max_concurrent_sessions`, `connector_rate_limits`, financial caps, and `writable_path_globs` to prevent shared-resource exhaustion and cross-agent write collisions). Creating an `Agent` atomically provisions its default P3 learning `Trigger` (executing shared `skills/learning/SKILL.md` as a normal P3 `Task` only when `$0` pre-check finds new outcomes or a `model_preference` change), whose cadence the `Agent` itself may tune via `trigger_update` within `company.policy_json.learning_bounds` ([`agent-runtime/learning.md`](../agent-runtime/learning.md)).
- **Stateful Knowledge, Stateless Compute:** Continuity lives in Git workspace memory (`agents/<slug>/memory.md` + `memory/<topic>.md`) and SQLite (`state.db`)—NOT inside a pinned live container or one endless chat window.
- **Two Clean Evidence-Grounded Collaboration Primitives (Zero Agent Chatrooms):**
  - **Isolated Child `Sessions` (`session_spawn_child` & `session_message`):** Spawn parallel `isolation_scope = 'read_only'` (optionally `fresh_context = true` + `model_override` for a fresh review via `skills/verification/SKILL.md`) or `isolation_scope = 'workspace_blind'` (open-web research & extraction) child sessions. A child can produce a draft in its own sandbox. The same Agent owns the Task, chooses which results to adopt and verifies the combined outcome. Use `session_message` to follow up in context.
  - **Single-Owner `Tasks` (`task_create` & `task_cancel`):** Discover peers via `agent_list`, delegate dependent child `Tasks` (`parent_task_id = self`, optional `review_branch` for peer review) OR launch independent follow-up/spinoff `Tasks` (`parent_task_id = NULL`, grounded in hard evidence and verifiable `acceptance_criteria`, lineage-bounded by `origin_task_id`, `max_spinoff_depth` [default `3`], `max_spinoff_tasks_per_session` [default `4`], and `max_agent_spinoffs_per_day` [default `20`]), wait at `$0` idle via `session_wait`, and prune weak delegated tasks early via `task_cancel`.
- **Lifecycle (`active | paused | retired`):**
  - Pausing an `Agent` atomically parks its active `Sessions` (`running -> queued`, `lease_epoch + 1`, destroying `Sandboxes` post-commit at `$0` idle) AND clears active fulfillment leases while incrementing `fulfillment_lease_epoch + 1` on that agent's pending `gated_merge` `Proposals` (preventing paused-agent merges from landing), while preserving all `Memory` and `Task` history. Resuming an `Agent` advances its past-due `cron` triggers cleanly to `next_occurrence_strictly_after(now())` (no backlog storm).
  - **Atomic Retirement:** Requires **zero non-terminal `Tasks`** AND **zero active/paused non-learning operational `Triggers`** owned by that `agent_id` (`409 Conflict` otherwise), atomically cancels ALL remaining triggers (including built-in learning triggers) and non-terminal `Sessions`, clears `company.policy_json.default_agent_id = NULL` if it matches the retiring `agent_id`, sets `status = 'retired'`, and renders `agents/<slug>/memory.md` read-only (editable/removable strictly by `owner`). Retired agents reject `POST /agents/{id}/resume` and `PATCH /agents/{id}` with `409 agent_retired`.

---

## 4. Autonomous `Tasks`, Frictionless Handoff & Output-First Vital Signs

Work is modeled as a lightweight **acyclic hierarchical tree of `Tasks`** (`parent_task_id` nullable & immutable, `depth <= 5`), covering founder tasks, dependent delegated child tasks, peer review tasks, trigger-spawned recurring/learning tasks, and **agent-initiated independent follow-up tasks** (`parent_task_id = NULL`) so the company converts in-bounds discoveries into verified output 24/7 rather than sitting idle waiting for human ticket promotion:

```mermaid
stateDiagram-v2
    [*] --> open
    open --> running : Session claimed
    open --> blocked : initial queued Session cancelled (wakeable via /steer)
    running --> waiting_human : 4-stop Proposal / gated-merge Proposal / failed Session deadlock
    waiting_human --> running : Proposal resolved (Approve / Steer / non-terminal Reject / Reconcile) or proposal_stale_base rebase
    waiting_human --> done : gated-merge Proposal approved & P1 merge completed
    waiting_human --> blocked : Proposal expired or top-level Session cancelled (wakeable via /steer)
    running --> blocked : top-level Session cancelled (wakeable via /steer)
    blocked --> running : human /steer enqueues fresh P1 Session
    running --> done : Merge Gate passed (+ Git CAS merge with rollback_ref OR zero-diff completion with rollback_ref = NULL)
    open --> cancelled
    running --> cancelled
    blocked --> cancelled
    waiting_human --> cancelled : terminal Reject / task cancel / parent cancel / company delete
```

*(Note: While a top-level `Session` sleeps in `waiting_async` via `session_wait`, `tasks.status` remains `running` so `blocked` unambiguously denotes genuinely stalled tasks requiring human steering!)*

### Five Load-Bearing `Task` Invariants
1. **Single-Owner Write Authority & One-Step Atomic Handoff (`PRINCIPLES.md` #3):** Every `Task` has **one `owner_agent_id`**, enforced by `uq_active_task_session` (at most one active top-level `Session` per `Task`). Creating a `Task` atomically enqueues its initial `Session` so work starts immediately. Reassigning `owner_agent_id` via `PATCH /tasks/{id}` fails closed `409 task_terminal` on `done | cancelled`, verifies the target agent is `active`, fails closed (`409 Conflict`) while any `pending` `Proposal`, `pending` gated-merge fulfillment, or `executing | unknown` `External Action` exists, and **before cancelling the old owner**, inspects any existing `tasks.git_branch` diff (`GitProvider.diff(main, tasks.git_branch)`) against the target agent's own-memory and `writable_path_globs` rules—failing closed **`409 handoff_branch_ownership_conflict`** (with `conflicting_paths`) if the old owner already committed paths the new owner cannot legally merge! Otherwise executes a **one-step atomic handoff**: on `blocked` tasks, updates `tasks.owner_agent_id` strictly without waking execution (keeping `blocked` until `/steer`); on `open | running` tasks, cancels the old owner's non-terminal `Session` (`lease_epoch + 1`, cascading its child sessions and post-commit `Sandbox` teardown), updates `tasks.owner_agent_id`, and enqueues a fresh `queued` continuation `Session` for the new owner on the **same `tasks.git_branch`** (during `Company Pause`, workers skip `queued` sessions until resume—guaranteeing zero execution while paused and zero stranded tasks upon resumption!).
2. **Merge-Gate-Cleared Completion Only:** An `Agent` cannot mark a `Task` `done` via prose alone—`task_complete` MUST pass the deterministic server **`Merge Gate`** (`orchestration.md` §3), recording honest `merge_receipt_json` and `tasks.rollback_ref` (`NULL` for zero-diff pure research / `BlobStore` / external-receipt tasks).
3. **Hard-Evidence Delegation & Bounded Fan-Out (`PRINCIPLES.md` #5):** Agent-created `Tasks` (`task_create`) require verifiable `acceptance_criteria` plus concrete evidence pointers (commit SHA, `finding_id`, `blob_id`, or parent context pointer — never ungrounded peer opinion, preventing cross-agent misinformation cascades), preserve root-objective continuity, and obey explicit hard bounds: **`max_child_tasks_per_task`** (default `8`), **`max_spinoff_tasks_per_session`** (default `4`, `parent_task_id = NULL`, `priority_lane = max(2, parent.priority_lane)`), **`max_spinoff_depth`** (default `3` via `tasks.origin_task_id` / `spinoff_depth`—resetting strictly on new human, `cron`, or `event` origin), **`max_agent_spinoffs_per_day`** (default `20`), and **`max_active_tasks_per_company`** (default `64`). Dependent child `Tasks` (`parent_task_id = self`) inherit `parent.priority_lane`.
4. **Parent-Child Tree Integrity & Clean Child-Session Cascade:** Creating a dependent child fails closed (`409`) if `parent.status IN ('done', 'cancelled')`, and a parent cannot `task_complete` while any dependent **descendant `Task`** is non-terminal (independent deliverables must finish or be pruned via `task_cancel`); remaining active **`child Sessions`** (e.g., `session_wait(mode = 'any')` race losers) atomically cascade-cancel on parent completion ([`agent-runtime/sessions.md` §1](../agent-runtime/sessions.md#1-canonical-session-lifecycle-state-machine)). Completing, blocking, or cancelling a child evaluates parent `session_wait` barriers atomically; cancelling a parent cascades top-down to all active descendants, sessions, pending proposals, pending gated-merge fulfillments (`fulfillment_lease_epoch + 1`), and held external actions.
5. **Kill Weak Work Early & Measure Verified Autonomy (`WHITEPAPER.md` §4 & Law #3):** Cancelling weak, falsified, or superseded `Tasks` (`status = 'cancelled'` via human `POST /tasks/{id}/cancel` or agent `task_cancel` on delegated descendants) is a first-class healthy outcome. Routine operational taste, quality, and reversible trade-offs are decided and shipped autonomously by `Agents` (reversible via 1-click `[Undo]`) rather than escalated to humans. Activity (turns, messages, raw commits) is cost—company operating health is measured strictly from authoritative SQLite records (`$0` extra tables, using `tasks.human_interventions_count` and breaking out **check-verified merges `checks_executed > 0`** separately from unchecked workspace merges and zero-diff completions so busywork never inflates output!) across four vital signs: **autonomous completion rate** (tasks cleared with `human_interventions_count == 0`), **human-interrupt rate** (`Proposals` per verified outcome—guarding 99% human absence), **stability rate** (`[Undo]` revert & `deadlock_retry` rate), and **verified output per operating dollar (`cost_micros`)**.

---

## 5. Strict Domain Neutrality & Vertical Composition

Core contains **zero** industry-specific schemas, roles, calculators, or navigation tabs (`WHITEPAPER.md` Law #4 & §6). Any domain—software engineering, scientific research, financial operations, or operational services—runs strictly on top of Core through five neutral extension points:

1. **`COMPANY.md` & `.sourdough/**`** — Purpose, strategy, risk rules, and standing deterministic `Merge Gate` checks.
2. **`Agents`** — Persistent living owners (immutable `agent_id` and `slug`, optional pinned domain `sandbox_image`).
3. **`Connectors` & `Secrets`** — Real-world external systems attached through `Gateway`.
4. **`Triggers`** — Recurring cadences and external event feeds into `$0`-idle autonomous execution.
5. **`agentskills.io` `Skills` & `Memory`** — Living domain, learning (`skills/learning/SKILL.md`), and verification (`skills/verification/SKILL.md`) craft.
