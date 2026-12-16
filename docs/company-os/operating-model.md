# Company Operating Model, Merge Gate, Autonomy & Human Experience

Sourdough treats the **organization—not a single chat or task—as the unit of autonomy**, built for **99% human absence**.

---

## 1. Charter (`COMPANY.md`), `.sourdough/**` & Persistent Agents

- **`COMPANY.md` (`Charter`):** Lives at the root of `main` in `workspace.git`. Declares purpose, strategy, taste priorities, risk posture, and non-goals. Injected into worker briefs as authoritative direction; protected from unilateral agent edits (`authority_expansion` Human Stop).
- **`.sourdough/checks.json`:** Lives on `main` (protected path, editable by founder via `PUT /api/v1/workspace/protected-file`) declaring deterministic standing-check commands (`name`, `command: list[str]`, `timeout_seconds`) executed at `$0` LLM cost by `Merge Gate`. Malformed or invalid `.sourdough/checks.json` **fails closed** (never treated as zero passing checks).
- **Persistent Living `Agents`:** Registered in SQLite `agents` with a stable `slug`, ownership summary, harness/model binding, `writable_path_globs`, and `daily_budget_micros`. Agents are never boxed into rigid job-role enums. Paused agents hold queued work until resumed; retiring an agent disables its triggers and cancels unstarted queued work cleanly.

---

## 2. Single-Owner `Tasks`, Context Freshness & Parallel Composition

Every deliverable runs as a single-owner `Task` (`depth` `0..3`, `priority` `1..3`) with one of three structural modes:

1. **`standard`** — Full write access inside an untrusted standalone clone of the task branch; clears deliverables exclusively through `sourdough_submit` (`Merge Gate`).
2. **`review`** — Clean-room verification on a read-only standalone clone at `tasks.target_sha` with zero write privileges, **zero `sourdough_external_call` access**, and **zero `sourdough_request_decision` access**; completes strictly by emitting an evidence-backed `Finding` (`reviewed_sha`, `outcome: approved | changes_requested`, and symmetric verbatim `evidence.observations`).
3. **`blind_research`** — Executes inside an empty directory with zero company repository files; may query allowlisted external research connectors without risking private-workspace exfiltration; completes strictly by emitting an evidence-backed `Finding`.

### Claim Deduplication & Exclusive Path Leases (`claim_key` + `owned_paths`)
- **Active Claim Deduplication (`tasks.claim_key`):** Any task (root or spawned child) may declare a case-insensitive ASCII `claim_key` (1–128 chars). A SQLite partial `UNIQUE` index (`idx_tasks_active_claim_key`) guarantees at most one active (`queued | running | waiting_children | blocked_proposal`) task holds a given `claim_key` (`409 claim_key_active` otherwise) and auto-releases it on any terminal status (`done | failed | cancelled`).
- **Exclusive Write Leases (`tasks.owned_paths_json`):** Any `standard` task may declare concrete repo-relative path prefixes (`owned_paths`, no wildcards, recursively covered by the target agent's `writable_path_globs`). Inside `BEGIN IMMEDIATE`, Sourdough enforces exact segment-boundary prefix disjointness across all active non-ancestor tasks (allowing a parent to delegate sub-paths to children while rejecting sibling or unrelated overlaps with `409 owned_paths_conflict`). `Merge Gate` rejects any submission modifying files outside its own `owned_paths` (`owned_paths`) or colliding with any other active non-ancestor task's lease (`owned_paths_conflict`)—both pre-check (including approved `gated_merge` fulfillment) and again inside `BEGIN IMMEDIATE` before merge or proposal/review gating.

### Zero-Lost-Update Context Freshness (`updates_json` + `expected_update_seq`)
When new facts, founder steering, proposal outcomes, or child-task completions arrive while a task is queued or active:
- Sourdough appends `{seq, received_at, source, text}` to `tasks.updates_json` and increments `tasks.latest_update_seq`.
- Worker prompts present original instructions and numbered chronological updates clearly separated so newer facts visibly supersede stale assumptions.
- `sourdough_company_state` is strictly **read-only** (never silently advancing any server ack cursor). Instead, `sourdough_submit` requires an explicit `expected_update_seq: int` argument proving which update sequence the worker actually incorporated.
- `Merge Gate` checks `expected_update_seq == task.latest_update_seq` **both** before running standing checks **and** again under `workspace_git_lock` + `BEGIN IMMEDIATE` right before updating `main`. Any mismatch rejects deterministically with `{status: "stale_context", latest_update_seq, missed_updates}` so zero mid-task corrections are ever silently dropped.

---

## 3. Deterministic `$0`-LLM `Merge Gate` & 1-Click `[Undo]` (`company/merge_gate.py`)

When a `standard` worker calls `sourdough_submit(summary, expected_update_seq)`:

```text
Worker calls sourdough_submit
         │
    Guard: task.status == 'running', submit_attempts < cap, zero non-terminal children,
           expected_update_seq == task.latest_update_seq
         │
    Host-Staged Snapshot (NEVER runs host git inside worker clone!):
      walk clone excluding .git/ with O_NOFOLLOW -> reject symlinks/FIFOs/.gitmodules
      copy regular files -> host staging clone @ base_sha -> commit -> push checked_sha
         │
    Tree & Policy Checks on immutable checked_sha:
      - Secret leak detection -> REJECT (never silently rewrite diffs!)
      - Case-normalized writable_path_globs & protected paths
      - agentskills.io SKILL.md frontmatter validation
         │
    Checkout (main + checked_sha) in a FRESH air-gapped (--network=none) check clone PER CHECK
    Run pinned main .sourdough/checks.json (fail-closed if malformed)
         ├─ FAIL -> return {status: "rejected", checked_sha, failed_checks}
         │          directly to LIVE worker (fixes & resubmits in same session!)
         └─ PASS -> Protected path touched?
                     ├─ YES -> open Proposal(authority_expansion, gated_merge, checked_sha, payload_sha256)
                     │         task -> blocked_proposal, close session cleanly
                     └─ NO  -> Peer-review path touched & no distinct active peer approval for checked_sha?
                                ├─ Distinct active peer exists -> spawn clean-room review child task
                                │                                 task -> waiting_children, close session
                                └─ No distinct active peer     -> fallback Proposal(authority_expansion, gated_merge)
                                                                  task -> blocked_proposal, close session
                     └─ CLEAR -> Under workspace_git_lock (3 separately committed phases):
                                 Phase A (BEGIN IMMEDIATE): re-verify active & expected_update_seq;
                                          commit tasks.pending_merge_id = merge_id, head_sha = checked_sha
                                 Phase B (Git): host worktree merge --no-ff + CAS update-ref main
                                 Phase C (BEGIN IMMEDIATE): commit tasks.status = 'done',
                                          rollback_sha = <new>, pending_merge_id = NULL, close session
```

- **Autonomous Clean-Room Peer Review (Bounded & Symmetric):** When `policy.require_non_author_review_paths` matches a non-protected changed path, `Merge Gate` checks for a persisted `Finding` from a distinct active `Agent` (`finding.agent_id != task.agent_id`) matching `reviewed_sha == checked_sha` and `outcome == 'approved'` (every review verdict—both `approved` and `changes_requested`—requires symmetric non-empty verbatim `evidence.observations: [{source, excerpt}]`, and recording a superseding review or landing the parent auto-dismisses prior open `changes_requested` findings). Reviewers are selected deterministically preferring (1) a distinct `model` from the author, (2) least-privilege dedicated auditors (`allowed_connectors = []`), and (3) earliest registration. Review loops are bounded by `policy.max_review_rounds_per_task` (default `2`, escalating cleanly to 1 `gated_merge` `Proposal` when reached) and `policy.review_budget_cap_bps` (default `2500` = 25% of `daily_budget_micros` tracked in `review_daily`: hitting the cap pauses new `review` sessions with 1 deduplicated `warning` `Finding` without silently bypassing peer review or interrupting `standard` tasks). Active in-progress peer-review `changes_requested` findings do not falsely elevate `Briefing` presence to `waiting_on_you` while the parent task remains active.
- **Idempotent 1-Click `[Undo]` (`POST /api/v1/tasks/{id}/undo`):** Runs `git revert -m 1 --no-edit <merge_sha>` in a host-owned temp worktree + CAS `update-ref` under `workspace_git_lock`, persisting `tasks.reverted_sha` and `undone_at` (returning idempotently if already undone, or `409 revert_conflict` on conflict).

---

## 4. `$0`-Idle Autonomy & `start == recover` (`company/scheduler.py`)

- **Priority Dispatch (`1 > 2 > 3`):** Control actions (`Company Pause`, `Proposal` resolution) preempt background work. Queued tasks for `active` agents dispatch up to `policy.max_concurrent_sessions` in priority order (`1` urgent -> `2` operational -> `3` recurring/learning).
- **`$0`-Idle `Triggers`:** `cron` and one-shot `timer` triggers evaluate in-process at `$0` LLM cost. Firing skips automatically if an open task from `trigger_id` already exists (preventing pile-ups). Optional `precheck_cmd_json` (`list[str]`, `shell=False`) runs air-gapped; non-zero exit skips task creation at `$0` LLM cost. Consecutive failures trip a circuit breaker and emit a deduplicated `Finding`.
- **Honest Exit Semantics (All 3 Modes):**
  - `standard` exit `0` without `sourdough_submit`: if `open_children_count > 0`, transitions to `waiting_children` (waking automatically when the last child reaches `done | failed | cancelled`); if a `Proposal` was opened, stays `blocked_proposal`; otherwise increments `failure_retries` (retrying up to `policy.max_failure_retries`, default `1`, with explicit diagnostic feedback) or marks `failed` honestly—never faking `done`.
  - `review` / `blind_research` exit `0`: transitions to `done` **only** if the session persisted at least one `Finding` (with `reviewed_sha == task.target_sha` for `review`); otherwise retries once or marks `failed`.
- **Crash Convergence (`start == recover`):** On every startup:
  1. Reap orphaned containers and `clones/` / `staging/` directories.
  2. Scan `workspace.git` `main` for any persisted `tasks.pending_merge_id` on non-`done` tasks or `proposals.fulfillment_status = 'pending'` `gated_merge` rows -> converge idempotently (`head_sha = rollback_sha = <merge_sha>`, `tasks.status = 'done'`, `fulfillment_status = 'completed'`, clearing `pending_merge_id`).
  3. Resume or settle remaining `proposals.fulfillment_status = 'pending'` rows safely.
  4. Mark interrupted `sessions.status = 'running'` rows `interrupted` (`unknown_killed` if usage unrecorded) and requeue their `running` tasks to `queued` (or `waiting_children` if open children exist).
  5. Transition any `external_actions.status = 'executing'` rows to `unknown` and atomically upsert a pending `unresolvable_deadlock` `Proposal` (`action_kind = 'external_action'`) for each unreconciled `unknown` action.
  6. Resume normal priority scheduling when `company.status == 'active'`.

---

## 5. Calm 99%-Absence Human Experience (`Briefing` & `Presence`)

Sourdough stays silent during healthy autonomous operation and surfaces one calm, `$0`-LLM **`Briefing`** (`GET /api/v1/briefing`) when the founder checks in:

- **Three Honest `Presence` States (Strict Priority Order):**
  1. **`waiting_on_you`** — One or more `pending` `Proposals` (including any unreconciled `unknown` external action) require founder judgment.
  2. **`working`** — No pending proposals; at least one task is `running`, `queued`, or `waiting_children`, or a proposal fulfillment is `pending`.
  3. **`quiet`** — Healthy idle company; zero pending proposals and zero active/queued work.
- **Time-Compressed `Briefing` Contents:** Current `Presence`, company status (`active | paused`), pending `Proposals` (with `payload_sha256` and pinned diff/amount context for 5-second `Approve · Steer · Reject · Reconcile`), recent merged deliverables with 1-click `[Undo]` IDs, open reality-backed `Findings`, and exact integer operating/financial spend against budget windows.
